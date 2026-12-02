"""DEV-only read-only inspection of saved translation batches.

No client-controlled creation: only Director-verified orchestration may seed a
batch. No endpoint can approve content, generate TTS or mutate Billing.
"""
from __future__ import annotations

import os
import re
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import get_current_claims
from app.db import get_pool
from app.services.dev_provider_translation import DevTranslationRejected, selected_for_dev

router = APIRouter(prefix="/api/audio/dev101/translation-batches", tags=["dev101-translation"])


@router.get("/{batch_key}", include_in_schema=False)
async def read_translation_batch(
    batch_key: str,
    claims: dict = Depends(get_current_claims),
    pool: asyncpg.Pool = Depends(get_pool),
):
    if os.getenv("DF_RUNTIME_ENV", "").strip().lower() not in ("dev", "development"):
        raise HTTPException(404, "not_found")
    if os.getenv("DF_UNIFIED_TRANSLATION_ENGINE_ENABLED", "").strip().lower() != "true":
        raise HTTPException(404, "not_found")
    if claims.get("is_service") or claims.get("token_type") == "service":
        raise HTTPException(403, "user_access_token_required")
    try:
        owner = UUID(str(claims["sub"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(401, "invalid_user_identity")
    if not re.fullmatch(r"[0-9a-f]{64}", batch_key):
        raise HTTPException(404, "not_found")
    try:
        if not selected_for_dev(str(owner)):
            raise HTTPException(403, "dev_translation_cohort_required")
    except DevTranslationRejected:
        raise HTTPException(403, "dev_translation_cohort_required")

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
             "text": x["translated_text"] if x["state"] == "validated" else "",
             "state": x["state"], "quality_code": x["quality_code"],
             "revision": x["revision"]}
            for x in rows
        ],
    }
