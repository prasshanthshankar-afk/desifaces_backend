"""Explicitly enabled unified translation worker, independent of the Audio TTS worker.

It never launches from an HTTP request. When explicitly deployed after
certification, this worker processes immutable Director-authorized batches,
resuming validated turns and leaving all approvals to Director.
"""
from __future__ import annotations

import asyncio
import logging
import os

from app.db import init_pool
from app.services.unified_translation_engine import TranslationRejected
from app.services.unified_translation_processor import process_translation_batch
from app.services.unified_translation_policy import (
    unified_engine_enabled, production_pilot_owners, runtime_environment,
)

logger = logging.getLogger("dev101.unified_translation_worker")


async def discover_pending_batches(pool, limit: int = 4) -> list[str]:
    if not unified_engine_enabled():
        raise TranslationRejected("unified_engine_disabled")
    owners = production_pilot_owners()
    limit = min(max(int(limit), 1), 8)
    production = runtime_environment() in {"prod", "production"}
    if production and not owners:
        raise TranslationRejected("translation_cohort_required")
    owner_clause = " AND b.owner_user_id = ANY($2::uuid[])" if production else ""
    args = (limit, list(owners)) if production else (limit,)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT b.batch_key
               FROM public.dev101_translation_batches b
               WHERE (b.state='created'
                  OR (b.state='processing'
                      AND b.processing_failures<3
                      AND b.processing_lease_until < now())
                  OR (b.state='awaiting_user_review'
                      AND EXISTS(
                        SELECT 1 FROM public.dev101_translation_turns t
                        WHERE t.batch_key=b.batch_key AND t.state='queued'
                      )))""" + owner_clause +
            " ORDER BY b.created_at ASC LIMIT $1",
            *args,
        )
        return [row["batch_key"] for row in rows]


async def worker_loop() -> None:
    if not unified_engine_enabled():
        raise RuntimeError("unified_translation_worker_flag_required")
    pool = await init_pool()
    poll_seconds = min(max(float(
        os.getenv("DF_UNIFIED_TRANSLATION_POLL_SECONDS", "10")
    ), 3.0), 30.0)
    while True:
        try:
            keys = await discover_pending_batches(pool)
            for key in keys:
                try:
                    result = await process_translation_batch(pool, key)
                    logger.info(
                        "translation_batch_completed batch=%s validated=%d needs_review=%d",
                        key[:16], result["validated_count"],
                        result["needs_review_count"],
                    )
                except TranslationRejected as exc:
                    if exc.code != "translation_batch_in_progress":
                        logger.warning(
                            "translation_batch_blocked batch=%s code=%s",
                            key[:16], exc.code,
                        )
                except Exception:
                    logger.exception(
                        "translation_batch_worker_exception batch=%s", key[:16]
                    )
        except Exception:
            logger.exception("translation_batch_poll_failed")
        await asyncio.sleep(poll_seconds)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(worker_loop())

