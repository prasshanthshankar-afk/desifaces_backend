"""DEV101 single-batch processor; not automatically launched by web requests.

Uses the *existing* audited provider path exactly once per source turn. The
unified orchestrator therefore runs with max_corrections=0 to avoid adding a
second editor/auditor on top of dev101_natural_speech's existing correction
and independent audit. No TTS, Pricing or Director approval writes.
"""
from __future__ import annotations

import asyncio
import os
from uuid import UUID

import httpx

from app.services.dev_provider_translation import (
    DevTranslationRejected, resolve_approved_translation_route,
    selected_for_dev, translate_approved,
)
from app.services.dev_translation_provider_adapters import ProviderTranslationError
from app.services.unified_translation_engine import (
    SourceTurn, TranslationRejected, translate_batch,
)
from app.services.unified_translation_store import (
    BatchIdentity, PostgresTurnStore,
)

MAX_TURN_SECONDS = 150


async def process_translation_batch(pool, batch_key: str) -> dict:
    if os.getenv("DF_RUNTIME_ENV", "").lower() not in ("dev", "development"):
        raise TranslationRejected("dev_environment_required")
    if os.getenv("DF_UNIFIED_TRANSLATION_ENGINE_ENABLED", "").lower() != "true":
        raise TranslationRejected("unified_engine_disabled")
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT batch_key,owner_user_id,director_thread_id,
                      source_fingerprint,source_locale,target_locale,
                      policy_version,provider_route_id,scene_context,state
               FROM public.dev101_translation_batches
               WHERE batch_key=$1""", batch_key,
        )
    if not row:
        raise TranslationRejected("batch_not_found")
    if row["state"] in ("cancelled", "blocked"):
        raise TranslationRejected("batch_terminal")
    owner = UUID(str(row["owner_user_id"]))
    if not selected_for_dev(str(owner)):
        raise TranslationRejected("dev_translation_cohort_required")
    identity = BatchIdentity(
        owner_id=owner, thread_id=row["director_thread_id"],
        fingerprint=row["source_fingerprint"],
        source_locale=row["source_locale"],
        target_locale=row["target_locale"],
        policy_version=row["policy_version"],
    )
    if identity.key != batch_key:
        raise TranslationRejected("batch_identity_mismatch")
    store = PostgresTurnStore(pool, identity)
    async with store.exclusive_run():
        async with pool.acquire() as conn:
            details = await conn.fetch(
                """SELECT turn_id,speaker,speaker_gender,source_text,source_hash
                   FROM public.dev101_translation_turns
                   WHERE batch_key=$1 ORDER BY turn_order""", batch_key,
            )
            batch = await conn.fetchrow(
                """SELECT state,provider_route_id,scene_context
                   FROM public.dev101_translation_batches
                   WHERE batch_key=$1 AND owner_user_id=$2""",
                batch_key, owner,
            )
        if not batch or batch["state"] in ("cancelled","blocked"):
            raise TranslationRejected("batch_not_available")
        if not details or len(details) > 12:
            raise TranslationRejected("batch_turn_count_invalid")
        turns = tuple(SourceTurn(
            item["turn_id"], item["speaker"],
            item["source_text"], item["speaker_gender"],
        ) for item in details)
        if any(turn.source_hash != item["source_hash"]
               for turn,item in zip(turns,details)):
            raise TranslationRejected("stored_source_integrity_failed")

        route = await resolve_approved_translation_route(
            pool, source_locale=identity.source_locale,
            target_locale=identity.target_locale,
        )
        expected_route = str(route["provider_code"]) + ":" + str(route["model_code"])
        if batch["provider_route_id"] != expected_route:
            raise TranslationRejected("translation_route_changed")

        transcript = "\n".join(f"{t.speaker}: {t.text}" for t in turns)
        positions = {t.turn_id: i for i,t in enumerate(turns)}

        async def translate_one(turn: SourceTurn) -> str:
            index = positions[turn.turn_id]
            context = {
                "scene_context": batch["scene_context"],
                "full_audio_script": transcript,
                "previous_turn": turns[index-1].text if index else "",
                "next_turn": turns[index+1].text if index+1 < len(turns) else "",
            }
            # A timed-out network call must never silently bypass the
            # provider's *required* natural speech and independent QA gates.
            try:
                translated, provider, model = await asyncio.wait_for(
                    translate_approved(
                        pool, text=turn.text,
                        source_locale=identity.source_locale,
                        target_locale=identity.target_locale,
                        speaker_gender=turn.gender,
                        original_context=context,
                        require_natural_speech_check=True,
                    ),
                    timeout=MAX_TURN_SECONDS,
                )
            except DevTranslationRejected as exc:
                # Do not return provider output or untrusted audit prose.
                raise TranslationRejected(str(exc)[:120]) from exc
            except (httpx.HTTPError, ProviderTranslationError) as exc:
                raise TranslationRejected("translation_provider_unavailable") from exc
            if str(provider) + ":" + str(model) != expected_route:
                raise TranslationRejected("translation_route_changed")
            return translated

        async def already_audited(turn: SourceTurn, translation: str) -> None:
            # translate_approved(require_natural_speech_check=True)
            # performs independent audit and one bounded correction before
            # returning. No redundant second model audit here.
            return None

        async def impossible_second_editor(turn: SourceTurn, candidate: str, issue: str) -> str:
            raise AssertionError("double_audit_or_repair_not_allowed")

        async with pool.acquire() as conn:
            await conn.execute(
                """UPDATE public.dev101_translation_batches
                   SET state='processing',
                       processing_lease_until=now()+interval '4 minutes',
                       updated_at=now()
                   WHERE batch_key=$1 AND owner_user_id=$2""",
                batch_key, owner,
            )
        try:
            results = await translate_batch(
                batch_key=batch_key, turns=turns, store=store,
                translator=translate_one, auditor=already_audited,
                repairer=impossible_second_editor, max_corrections=0,
            )
        except Exception:
            # Unexpected worker failure is not an author translation error.
            # Back off and permit at most three processing recoveries; do not
            # loop infinitely or mark an unfinished batch as user-reviewable.
            async with pool.acquire() as conn:
                await conn.execute(
                    """UPDATE public.dev101_translation_batches
                       SET processing_failures=least(3,processing_failures+1),
                           state=CASE WHEN processing_failures+1 >= 3
                             THEN 'blocked' ELSE 'processing' END,
                           processing_lease_until=CASE
                             WHEN processing_failures+1 >= 3 THEN null
                             ELSE now()+interval '5 minutes' END,
                           updated_at=now()
                       WHERE batch_key=$1 AND owner_user_id=$2
                         AND state IN ('processing','awaiting_user_review')""",
                    batch_key, owner,
                )
            raise
        else:
            async with pool.acquire() as conn:
                await conn.execute(
                    """UPDATE public.dev101_translation_batches
                       SET state='awaiting_user_review',
                           processing_lease_until=null,
                           processing_failures=0,updated_at=now()
                       WHERE batch_key=$1 AND owner_user_id=$2
                         AND state IN ('processing','awaiting_user_review')""",
                    batch_key, owner,
                )
        return {
            "batch_key": batch_key, "state": "awaiting_user_review",
            "approved": False, "turn_count": len(results),
            "validated_count": sum(x.state == "validated" for x in results),
            "needs_review_count": sum(x.state == "needs_review" for x in results),
        }
