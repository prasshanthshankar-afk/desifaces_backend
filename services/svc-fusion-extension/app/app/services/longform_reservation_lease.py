"""Maintain a parent reservation only while an execution owner is alive."""
from __future__ import annotations

import asyncio
import logging
import json
import os
import threading
from datetime import datetime, timedelta, timezone
import asyncpg
from app.config import settings
from uuid import UUID
from contextlib import asynccontextmanager
from desifaces_shared.pricing.client import PricingRenewRequest, SvcPricingClient

logger = logging.getLogger(__name__)


def _pricing(tags):
    if isinstance(tags, str):
        tags = json.loads(tags)
    return (tags or {}).get("pricing") or {}


async def renew_parent(job_id, pool):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "select user_id, status, tags, created_at from public.longform_jobs where id=$1::uuid",
            UUID(str(job_id)),
        )
    if not row or row["status"] not in {"queued", "running", "stitching", "stitching_running"}:
        return False
    remaining = int((row["created_at"] + timedelta(hours=2) - datetime.now(timezone.utc)).total_seconds())
    if remaining < 60:
        logger.warning("longform_reservation_execution_limit job_id=%s", job_id)
        return False
    pricing = _pricing(row["tags"])
    if not pricing.get("enabled") or pricing.get("state") not in {"reserved", "commit_pending"}:
        return False
    rid = pricing.get("reservation_id")
    if not rid:
        raise RuntimeError("LONGFORM_RESERVATION_MISSING")
    client = SvcPricingClient.from_env(service_name="svc-fusion-extension")
    if not client.enabled:
        raise RuntimeError("LONGFORM_PRICING_CLIENT_DISABLED")
    result = await client.renew(PricingRenewRequest(
        user_id=str(row["user_id"]), reservation_id=str(rid),
        external_ref_type="longform_job", external_ref_id=str(job_id),
        extend_seconds=min(900, remaining),
    ))
    if result.status != "reserved":
        raise RuntimeError("LONGFORM_RESERVATION_RENEWAL_REJECTED")
    return True


async def _heartbeat(ids, pool, stop, interval=30):
    async def one(job_id):
        try:
            await asyncio.wait_for(renew_parent(job_id, pool), timeout=20)
        except Exception:
            logger.exception("longform_reservation_renew_failed job_id=%s", job_id)
    while not stop.is_set():
        await asyncio.gather(*(one(job_id) for job_id in ids))
        for _ in range(interval * 4):
            if stop.is_set():
                return
            await asyncio.sleep(0.25)


async def _independent_heartbeat(ids, stop):
    # Never share asyncpg connections across event loops.
    while not stop.is_set():
        try:
            async with asyncpg.create_pool(
                dsn=settings.DATABASE_URL, min_size=1, max_size=4,
                timeout=10, command_timeout=10,
            ) as pool:
                await _heartbeat(ids, pool, stop)
        except Exception:
            logger.exception("longform_independent_lease_loop_failed")
            for _ in range(20):
                if stop.is_set():
                    return
                await asyncio.sleep(0.25)


@asynccontextmanager
async def maintain_parent_leases(job_ids, pool):
    if os.getenv("DF_LONGFORM_RESERVATION_LEASE_ENABLED", "false").lower() != "true":
        yield
        return
    ids = tuple(dict.fromkeys(str(x) for x in job_ids))
    stop = threading.Event()
    # An independent event loop and DB pool keep the heartbeat alive during
    # synchronous ffmpeg work. Process death stops renewal automatically.
    thread = threading.Thread(
        target=lambda: asyncio.run(_independent_heartbeat(ids, stop)),
        name="longform-reservation-heartbeat", daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        await asyncio.to_thread(thread.join, 40)
        if thread.is_alive():
            logger.error("longform_reservation_heartbeat_shutdown_timeout")
