"""PostgreSQL persistence adapter for nonapproved translation drafts.

Not registered as a route. Callers must first validate authenticated owner
and Director checkpoint, and must hold an exclusive per-batch lease before
provider calls. These are intentionally hard integration prerequisites.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from hashlib import sha256
from dataclasses import dataclass
from typing import Sequence
from uuid import UUID

from app.services.unified_translation_engine import (
    SourceTurn, TurnResult, TranslationRejected, batch_fingerprint,
)


@dataclass(frozen=True)
class BatchIdentity:
    owner_id: UUID
    thread_id: str
    fingerprint: str
    source_locale: str
    target_locale: str
    policy_version: str

    @property
    def key(self) -> str:
        return batch_fingerprint(
            owner_id=str(self.owner_id), thread_id=self.thread_id,
            source_fingerprint=self.fingerprint,
            source_locale=self.source_locale, target_locale=self.target_locale,
            policy_version=self.policy_version,
        )


class PostgresTurnStore:
    """Writes are scoped to one already-authorized batch and owner.

    Every operation verifies owner in SQL. No UI/client control of approval
    state, and no cross-owner source/result reuse.
    """

    def __init__(self, pool, identity: BatchIdentity):
        self.pool = pool
        self.identity = identity

    @asynccontextmanager
    async def exclusive_run(self):
        """Hold a PostgreSQL advisory lock for the full translation batch.

        A second worker receives a conflict before any provider call. The
        session-scoped lock is released on crash/connection loss, unlike a
        stale DB 'processing' marker. Do not yield this lock across tasks.
        """
        async with self.pool.acquire() as conn:
            acquired = await conn.fetchval(
                "SELECT pg_try_advisory_lock(hashtext($1), hashtext($2))",
                "dev101_translation_batch", self.identity.key,
            )
            if not acquired:
                raise TranslationRejected("translation_batch_in_progress")
            try:
                yield
            finally:
                # A failed unlock is fatal: releasing a connection with a
                # session advisory lock risks leaking the lock to the pool.
                unlocked = await conn.fetchval(
                    "SELECT pg_advisory_unlock(hashtext($1), hashtext($2))",
                    "dev101_translation_batch", self.identity.key,
                )
                if not unlocked:
                    raise RuntimeError("translation_batch_advisory_unlock_failed")

    async def initialize(self, turns: Sequence[SourceTurn], *, scene_context: str = "") -> str:
        if not turns or len(turns) > 12 or len(set(t.turn_id for t in turns)) != len(turns):
            raise ValueError("invalid_turns")
        if not isinstance(scene_context, str) or len(scene_context) > 4000:
            raise ValueError("invalid_scene_context")
        if not self.identity.fingerprint or len(self.identity.fingerprint) != 64:
            raise ValueError("invalid_source_fingerprint")
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO public.dev101_translation_batches (
                      batch_key,owner_user_id,director_thread_id,
                      source_fingerprint,source_locale,target_locale,policy_version,
                      scene_context)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                    ON CONFLICT (batch_key) DO NOTHING
                    """,
                    self.identity.key, self.identity.owner_id,
                    self.identity.thread_id, self.identity.fingerprint,
                    self.identity.source_locale, self.identity.target_locale,
                    self.identity.policy_version, scene_context,
                )
                # Prevent simultaneous batch reconfiguration and seed races.
                row = await conn.fetchrow(
                    """SELECT owner_user_id,state,scene_context FROM
                       public.dev101_translation_batches
                       WHERE batch_key=$1 FOR UPDATE""", self.identity.key,
                )
                if not row or row["owner_user_id"] != self.identity.owner_id:
                    raise PermissionError("translation_batch_owner_mismatch")
                if row["scene_context"] != scene_context:
                    raise TranslationRejected("stale_batch_context")
                if row["state"] in ("cancelled", "blocked"):
                    raise TranslationRejected("translation_batch_terminal")
                for order, turn in enumerate(turns):
                    if not turn.turn_id or not turn.speaker or not turn.text.strip():
                        raise ValueError("invalid_source_turn")
                    await conn.execute(
                        """
                        INSERT INTO public.dev101_translation_turns (
                          batch_key,turn_id,turn_order,speaker,speaker_gender,
                          source_hash,source_text)
                        VALUES($1,$2,$3,$4,$5,$6,$7)
                        ON CONFLICT (batch_key,turn_id) DO NOTHING
                        """,
                        self.identity.key, turn.turn_id, order, turn.speaker,
                        turn.gender, turn.source_hash, turn.text,
                    )
                actual = await conn.fetch(
                    """SELECT turn_id,turn_order,source_hash,speaker,speaker_gender,source_text
                       FROM public.dev101_translation_turns
                       WHERE batch_key=$1 ORDER BY turn_order FOR UPDATE""",
                    self.identity.key,
                )
                expected = [
                    (turn.turn_id, i, turn.source_hash, turn.speaker, turn.gender, turn.text)
                    for i,turn in enumerate(turns)
                ]
                observed = [
                    (x["turn_id"], x["turn_order"], x["source_hash"],
                     x["speaker"], x["speaker_gender"], x["source_text"])
                    for x in actual
                ]
                if observed != expected:
                    raise TranslationRejected("stale_batch_snapshot")
                await conn.execute(
                    """UPDATE public.dev101_translation_batches
                       SET updated_at=now() WHERE batch_key=$1
                         AND owner_user_id=$2""",
                    self.identity.key, self.identity.owner_id,
                )
        return self.identity.key

    async def bind_provider_route(self, route_id: str) -> None:
        """Pin provider/model metadata once; do not switch silently."""
        if not route_id or len(route_id) > 180:
            raise ValueError("invalid_provider_route")
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """SELECT provider_route_id FROM public.dev101_translation_batches
                       WHERE batch_key=$1 AND owner_user_id=$2 FOR UPDATE""",
                    self.identity.key, self.identity.owner_id,
                )
                if row is None:
                    raise PermissionError("translation_batch_not_owned")
                prior = row["provider_route_id"]
                if prior is not None and prior != route_id:
                    raise TranslationRejected("translation_route_changed")
                await conn.execute(
                    """UPDATE public.dev101_translation_batches
                       SET provider_route_id=$3,updated_at=now()
                       WHERE batch_key=$1 AND owner_user_id=$2
                         AND (provider_route_id IS NULL OR provider_route_id=$3)""",
                    self.identity.key, self.identity.owner_id, route_id,
                )

    async def requeue_rejected_turn(self, turn_id: str, source_hash: str) -> int:
        """User-authorized retry of one failed turn. At most two per snapshot.

        Caller MUST hold exclusive_run and verify the live Director
        fingerprint and all source hashes against this stored batch before
        invoking this method. This method does not confer approval.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                batch = await conn.fetchrow(
                    """SELECT state FROM public.dev101_translation_batches
                       WHERE batch_key=$1 AND owner_user_id=$2 FOR UPDATE""",
                    self.identity.key, self.identity.owner_id,
                )
                if batch is None:
                    raise PermissionError("translation_batch_not_owned")
                if batch["state"] != "awaiting_user_review":
                    raise TranslationRejected("translation_batch_not_reviewable")
                row = await conn.fetchrow(
                    """SELECT source_hash,state,manual_retries
                       FROM public.dev101_translation_turns
                       WHERE batch_key=$1 AND turn_id=$2 FOR UPDATE""",
                    self.identity.key, turn_id,
                )
                if row is None or row["source_hash"] != source_hash:
                    raise TranslationRejected("stale_or_missing_turn")
                if row["state"] != "needs_review":
                    raise TranslationRejected("only_rejected_turn_can_retry")
                if row["manual_retries"] >= 2:
                    raise TranslationRejected("manual_retry_limit_reached")
                updated = await conn.fetchval(
                    """UPDATE public.dev101_translation_turns
                       SET state='queued',translated_text='',quality_code='',
                           attempts=0,manual_retries=manual_retries+1,
                           revision=revision+1,updated_at=now()
                       WHERE batch_key=$1 AND turn_id=$2
                         AND source_hash=$3
                         AND state='needs_review' AND manual_retries<2
                       RETURNING manual_retries""",
                    self.identity.key, turn_id, source_hash,
                )
                if updated is None:
                    raise TranslationRejected("manual_retry_conflict")
                return int(updated)

    async def save_human_edit(
        self, turn_id: str, source_hash: str, text: str,
    ) -> int:
        """Store one owner-authored correction pending explicit Director HITL.

        Caller MUST verify the current authenticated Director checkpoint and
        hold exclusive_run. This is not a quality-pass or an approval action.
        """
        if not isinstance(text, str) or not text.strip() or len(text) > 2500:
            raise ValueError("invalid_human_translation")
        edited = text.strip()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                batch = await conn.fetchrow(
                    """SELECT state FROM public.dev101_translation_batches
                       WHERE batch_key=$1 AND owner_user_id=$2 FOR UPDATE""",
                    self.identity.key, self.identity.owner_id,
                )
                if batch is None:
                    raise PermissionError("translation_batch_not_owned")
                if batch["state"] != "awaiting_user_review":
                    raise TranslationRejected("translation_batch_not_reviewable")
                row = await conn.fetchrow(
                    """SELECT state,source_hash,translated_text,revision
                       FROM public.dev101_translation_turns
                       WHERE batch_key=$1 AND turn_id=$2 FOR UPDATE""",
                    self.identity.key, turn_id,
                )
                if row is None or row["source_hash"] != source_hash:
                    raise TranslationRejected("stale_or_missing_turn")
                if row["state"] not in (
                    "needs_review", "validated", "edited_pending_approval"
                ):
                    raise TranslationRejected("turn_not_editable")
                if (row["state"] == "edited_pending_approval"
                    and row["translated_text"] == edited):
                    return int(row["revision"])
                revision = int(row["revision"]) + 1
                await conn.execute(
                    """UPDATE public.dev101_translation_turns
                       SET state='edited_pending_approval',
                           translated_text=$3,quality_code='human_edited',
                           revision=$4,updated_at=now()
                       WHERE batch_key=$1 AND turn_id=$2""",
                    self.identity.key, turn_id, edited, revision,
                )
                await conn.execute(
                    """INSERT INTO public.dev101_translation_human_edits (
                         batch_key,turn_id,turn_revision,actor_user_id,
                         previous_text_sha256,edited_text_sha256)
                       VALUES ($1,$2,$3,$4,$5,$6)""",
                    self.identity.key, turn_id, revision, self.identity.owner_id,
                    sha256(str(row["translated_text"]).encode()).hexdigest(),
                    sha256(edited.encode()).hexdigest(),
                )
                return revision

    async def load(self, batch_key: str, turn_id: str) -> TurnResult | None:
        if batch_key != self.identity.key:
            raise PermissionError("translation_batch_key_mismatch")
        async with self.pool.acquire() as conn:
            r = await conn.fetchrow(
                """SELECT t.turn_id,t.source_hash,t.state,t.translated_text,
                          t.quality_code,t.attempts
                   FROM public.dev101_translation_turns t
                   JOIN public.dev101_translation_batches b
                     ON b.batch_key=t.batch_key
                   WHERE t.batch_key=$1 AND t.turn_id=$2
                     AND b.owner_user_id=$3""",
                batch_key, turn_id, self.identity.owner_id,
            )
        if r is None:
            return None
        return TurnResult(
            turn_id=r["turn_id"], source_hash=r["source_hash"],
            state=r["state"], translation=r["translated_text"],
            code=r["quality_code"], attempts=r["attempts"],
        )

    async def save(self, batch_key: str, result: TurnResult) -> None:
        if batch_key != self.identity.key:
            raise PermissionError("translation_batch_key_mismatch")
        if result.state not in ("validated", "needs_review"):
            raise ValueError("unapproved_turn_state_only")
        if result.attempts < 1 or result.attempts > 3:
            raise ValueError("invalid_attempt_count")
        if result.state == "validated" and not result.translation.strip():
            raise ValueError("validated_translation_empty")
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """SELECT t.state,t.source_hash,t.revision,b.provider_route_id
                       FROM public.dev101_translation_turns t
                       JOIN public.dev101_translation_batches b
                         ON b.batch_key=t.batch_key
                       WHERE t.batch_key=$1 AND t.turn_id=$2
                         AND b.owner_user_id=$3
                       FOR UPDATE OF t""",
                    batch_key, result.turn_id, self.identity.owner_id,
                )
                if row is None:
                    raise PermissionError("translation_turn_not_owned")
                if row["source_hash"] != result.source_hash:
                    raise TranslationRejected("stale_source_turn")
                if row["state"] == "validated":
                    # Never downgrade already-validated content.
                    return
                changed = await conn.execute(
                    """UPDATE public.dev101_translation_turns
                       SET state=$4,translated_text=$5,quality_code=$6,
                           attempts=$7,revision=revision+1,updated_at=now()
                       WHERE batch_key=$1 AND turn_id=$2
                         AND source_hash=$3""",
                    batch_key, result.turn_id, result.source_hash,
                    result.state,
                    result.translation if result.state == "validated" else "",
                    result.code, result.attempts,
                )
                if changed != "UPDATE 1":
                    raise TranslationRejected("stale_source_turn")
                # Append an outcome record bound to the persisted revision.
                # This is an engine-level attempt result; subcalls made inside
                # the approved provider's quality audit remain internal.
                await conn.execute(
                    """INSERT INTO public.dev101_translation_attempts (
                         batch_key,turn_id,turn_revision,attempt_number,
                         provider_route_id,result_code)
                       VALUES ($1,$2,$3,$4,$5,$6)
                       ON CONFLICT DO NOTHING""",
                    batch_key, result.turn_id, int(row["revision"])+1,
                    result.attempts, row["provider_route_id"],
                    "validated" if result.state == "validated"
                    else (result.code or "translation_rejected")[:120],
                )
                await conn.execute(
                    """UPDATE public.dev101_translation_batches
                       SET state='awaiting_user_review',updated_at=now()
                       WHERE batch_key=$1 AND owner_user_id=$2""",
                    batch_key, self.identity.owner_id,
                )
