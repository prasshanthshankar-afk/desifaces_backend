"""Feature-gated inspection of saved translation batches.

No client-controlled creation: only Director-verified orchestration may seed a
batch. No endpoint can approve content, generate TTS or mutate Billing.
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Response

from app.api.deps import get_current_claims
from app.db import get_pool
from app.services.dev_provider_translation import (
    DevTranslationRejected, resolve_approved_translation_route,
)
from app.services.unified_translation_policy import (
    unified_engine_enabled, selected_for_unified_translation,
)
from app.services.unified_translation_director import parse_director_snapshot
from app.services.unified_translation_engine import TranslationRejected
from app.services.unified_translation_store import BatchIdentity, PostgresTurnStore

router = APIRouter(prefix="/api/audio/dev101/translation-batches", tags=["dev101-translation"])

user_bearer = HTTPBearer(auto_error=True)


class BatchStartRequest(BaseModel):
    thread_id: UUID
    speaker_genders: dict[str, str] = Field(min_length=1, max_length=12)


def _authenticated_owner(claims: dict) -> UUID:
    if claims.get("is_service") or claims.get("token_type") == "service":
        raise HTTPException(403, "user_access_token_required")
    try:
        return UUID(str(claims["sub"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(401, "invalid_user_identity")


def _check_feature_and_identity(claims: dict) -> UUID:
    if not unified_engine_enabled():
        raise HTTPException(404, "not_found")
    owner = _authenticated_owner(claims)
    try:
        if not selected_for_unified_translation(str(owner)):
            raise HTTPException(403, "dev_translation_cohort_required")
    except DevTranslationRejected:
        raise HTTPException(403, "dev_translation_cohort_required")
    return owner


@router.get("/capability", include_in_schema=False)
async def translation_capability(
    response: Response,
    claims: dict = Depends(get_current_claims),
):
    """Authenticated, read-only cohort discovery for the web client.

    Non-pilot users get a normal negative capability, not an authorization
    error. The batch operations still independently enforce the cohort.
    No database or provider access, identity disclosure, or legacy routing
    decision is made here.
    """
    owner = _authenticated_owner(claims)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization"
    try:
        eligible = selected_for_unified_translation(str(owner))
    except DevTranslationRejected:
        eligible = False
    return {"unified_translation_enabled": bool(eligible)}


def _director_origin() -> str:
    # Server-controlled, exact allowlisted in-network host. A caller cannot
    # influence URL/host/port; never forward a user's JWT to arbitrary URLs.
    base = os.getenv("DF_UNIFIED_TRANSLATION_DIRECTOR_BASE", "").strip().rstrip("/")
    parsed = urlsplit(base)
    if (parsed.scheme != "http" or parsed.hostname != "df-svc-director"
        or not parsed.port or parsed.username or parsed.password
        or parsed.path or parsed.query or parsed.fragment):
        raise HTTPException(503, "director_link_not_configured")
    return base


async def _verified_director_snapshot(
    *, thread_id: str, access_token: str, genders: dict[str, str],
):
    base = _director_origin()
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=False) as client:
            resp = await client.get(
                f"{base}/api/director/runs/{thread_id}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code != 200 or len(resp.content) > 250000:
            raise HTTPException(409, "director_checkpoint_unavailable")
        snapshot = parse_director_snapshot(
            requested_thread_id=thread_id,
            payload=resp.json(), speaker_genders=genders,
        )
        return snapshot
    except TranslationRejected as exc:
        raise HTTPException(409, exc.code) from exc
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, "director_checkpoint_unavailable")


@router.post("", include_in_schema=False, status_code=202)
async def start_translation_batch(
    body: BatchStartRequest,
    creds: HTTPAuthorizationCredentials = Depends(user_bearer),
    claims: dict = Depends(get_current_claims),
    pool: asyncpg.Pool = Depends(get_pool),
):
    owner = _check_feature_and_identity(claims)
    snapshot = await _verified_director_snapshot(
        thread_id=str(body.thread_id), access_token=creds.credentials,
        genders=body.speaker_genders,
    )
    identity = BatchIdentity(
        owner_id=owner, thread_id=snapshot.thread_id,
        fingerprint=snapshot.fingerprint,
        source_locale=snapshot.source_locale,
        target_locale=snapshot.target_locale,
        policy_version="unified-v1",
    )
    try:
        # Fail closed if the configured language direction is not approved.
        approved = await resolve_approved_translation_route(
            pool, source_locale=snapshot.source_locale,
            target_locale=snapshot.target_locale,
        )
        provider_code = str(approved["provider_code"])
        model_code = str(approved["model_code"])
        store = PostgresTurnStore(pool, identity)
        async with store.exclusive_run():
            await store.initialize(snapshot.turns, scene_context=snapshot.scene_context)
            await store.bind_provider_route(provider_code + ":" + model_code)
    except (TranslationRejected, DevTranslationRejected) as exc:
        raise HTTPException(409, str(exc)) from exc

    # Idempotent callers may resume an existing partially completed batch.
    # Report the actual state instead of falsely claiming a new batch.
    async with pool.acquire() as conn:
        actual_state = await conn.fetchval(
            """SELECT state FROM public.dev101_translation_batches
               WHERE batch_key=$1 AND owner_user_id=$2""",
            identity.key, owner,
        )
    if actual_state is None:
        raise HTTPException(409, "batch_state_unavailable")
    return {
        "batch_key": identity.key,
        "thread_id": snapshot.thread_id,
        "source_fingerprint": snapshot.fingerprint,
        "source_locale": snapshot.source_locale,
        "target_locale": snapshot.target_locale,
        "state": actual_state,
        "approved": False,
        "turn_count": len(snapshot.turns),
        "processing_started": actual_state != "created",
    }





async def _authorized_batch_turn(
    *, batch_key: str, turn_id: str, access_token: str,
    claims: dict, pool: asyncpg.Pool,
):
    """Re-check Director identity before user-scoped edits/retries."""
    owner = _check_feature_and_identity(claims)
    if not re.fullmatch(r"[0-9a-f]{64}", batch_key):
        raise HTTPException(404, "not_found")
    async with pool.acquire() as conn:
        batch = await conn.fetchrow(
            """SELECT director_thread_id,source_fingerprint,
                      source_locale,target_locale,policy_version
               FROM public.dev101_translation_batches
               WHERE batch_key=$1 AND owner_user_id=$2""",
            batch_key, owner,
        )
        if batch is None:
            raise HTTPException(404, "not_found")
        current_turns = await conn.fetch(
            """SELECT speaker,speaker_gender FROM public.dev101_translation_turns
               WHERE batch_key=$1 ORDER BY turn_order""",
            batch_key,
        )
    genders = {row["speaker"]: row["speaker_gender"] for row in current_turns}
    snapshot = await _verified_director_snapshot(
        thread_id=batch["director_thread_id"],
        access_token=access_token, genders=genders,
    )
    if (snapshot.fingerprint != batch["source_fingerprint"]
        or snapshot.source_locale != batch["source_locale"]
        or snapshot.target_locale != batch["target_locale"]):
        raise HTTPException(409, "stale_director_snapshot")
    matching = [turn for turn in snapshot.turns if turn.turn_id == turn_id]
    if len(matching) != 1:
        raise HTTPException(409, "stale_or_missing_turn")
    identity = BatchIdentity(
        owner_id=owner, thread_id=snapshot.thread_id,
        fingerprint=snapshot.fingerprint,
        source_locale=snapshot.source_locale,
        target_locale=snapshot.target_locale,
        policy_version=batch["policy_version"],
    )
    if identity.key != batch_key:
        raise HTTPException(409, "stale_batch_identity")
    store = PostgresTurnStore(pool, identity)
    return store, snapshot, matching[0]


@router.post("/{batch_key}/turns/{turn_id}/retry", include_in_schema=False, status_code=202)
async def retry_failed_translation_turn(
    batch_key: str, turn_id: str,
    creds: HTTPAuthorizationCredentials = Depends(user_bearer),
    claims: dict = Depends(get_current_claims),
    pool: asyncpg.Pool = Depends(get_pool),
):
    store, snapshot, source_turn = await _authorized_batch_turn(
        batch_key=batch_key, turn_id=turn_id,
        access_token=creds.credentials, claims=claims, pool=pool,
    )
    try:
        async with store.exclusive_run():
            await store.initialize(
                snapshot.turns, scene_context=snapshot.scene_context,
            )
            count = await store.requeue_rejected_turn(
                turn_id, source_turn.source_hash,
            )
    except TranslationRejected as exc:
        raise HTTPException(409, exc.code) from exc

    return {
        "batch_key": batch_key, "turn_id": turn_id,
        "state": "queued", "manual_retries_used": count,
        "manual_retries_remaining": 2-count, "approved": False,
    }



class HumanTranslationEdit(BaseModel):
    text: str = Field(min_length=1, max_length=2500)


@router.put("/{batch_key}/turns/{turn_id}/edit", include_in_schema=False)
async def edit_translation_turn(
    batch_key: str, turn_id: str, body: HumanTranslationEdit,
    creds: HTTPAuthorizationCredentials = Depends(user_bearer),
    claims: dict = Depends(get_current_claims),
    pool: asyncpg.Pool = Depends(get_pool),
):
    store, snapshot, source_turn = await _authorized_batch_turn(
        batch_key=batch_key, turn_id=turn_id,
        access_token=creds.credentials, claims=claims, pool=pool,
    )
    try:
        async with store.exclusive_run():
            await store.initialize(
                snapshot.turns, scene_context=snapshot.scene_context,
            )
            revision = await store.save_human_edit(
                turn_id, source_turn.source_hash, body.text,
            )
    except (TranslationRejected, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc

    # This is a human-authored, *unapproved* draft. The Director must still
    # verify the exact source fingerprint and explicit user HITL approval
    # before any TTS or canonical persistence. This route cannot authorize
    # any generated media.
    return {
        "batch_key": batch_key, "turn_id": turn_id,
        "state": "edited_pending_approval", "revision": revision,
        "human_review_required": True, "approved": False,
    }


@router.get("/{batch_key}", include_in_schema=False)
async def read_translation_batch(
    batch_key: str,
    claims: dict = Depends(get_current_claims),
    pool: asyncpg.Pool = Depends(get_pool),
):
    owner = _check_feature_and_identity(claims)
    if not re.fullmatch(r"[0-9a-f]{64}", batch_key):
        raise HTTPException(404, "not_found")

    async with pool.acquire() as conn:
        batch = await conn.fetchrow(
            """SELECT batch_key,director_thread_id,source_fingerprint,
                      source_locale,target_locale,policy_version,state
               FROM public.dev101_translation_batches
               WHERE batch_key=$1 AND owner_user_id=$2""", batch_key, owner,
        )
        if batch is None:
            raise HTTPException(404, "not_found")
        rows = await conn.fetch(
            """SELECT t.turn_id,t.turn_order,t.speaker,t.source_text,
                      t.translated_text,t.state,t.quality_code,t.revision
               FROM public.dev101_translation_turns t
               JOIN public.dev101_translation_batches b ON b.batch_key=t.batch_key
               WHERE t.batch_key=$1 AND b.owner_user_id=$2
               ORDER BY t.turn_order""", batch_key, owner,
        )
    return {
        "batch_key": batch["batch_key"],
        "thread_id": batch["director_thread_id"],
        "source_fingerprint": batch["source_fingerprint"],
        "source_locale": batch["source_locale"],
        "target_locale": batch["target_locale"],
        "engine_policy_version": batch["policy_version"],
        "state": batch["state"],
        "approved": False,  # Only Director can approve
        "turns": [
            {"turn_id": x["turn_id"], "speaker": x["speaker"],
             "source_text": x["source_text"],
             "text": x["translated_text"] if x["state"] in ("validated","edited_pending_approval") else "",
             "state": x["state"], "quality_code": x["quality_code"],
             "revision": x["revision"]}
            for x in rows
        ],
    }

