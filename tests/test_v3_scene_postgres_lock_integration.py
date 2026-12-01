"""Real PostgreSQL concurrency tests, isolated database only.

Never run against DEV/PROD. This test requires a dedicated disposable DB with
database name 'df_reliability_test' and explicit DF_CERT_POSTGRES_DSN.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

from app.services.reservations.reservation_service import (
    renew_reservation, release,
)


@pytest.fixture(scope="module")
def postgres_dsn():
    dsn = os.environ.get("DF_CERT_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("DF_CERT_POSTGRES_DSN absent")
    assert dsn.endswith("/df_reliability_test"), "Refusing non-isolated database"
    return dsn


@pytest.mark.asyncio
async def test_renewal_wins_stale_expirer_race(postgres_dsn):
    pool = await asyncpg.create_pool(postgres_dsn, min_size=2, max_size=3)
    rid, user_id = uuid4(), uuid4()
    try:
        async with pool.acquire() as conn:
            await conn.execute("""
                create table if not exists public.pricing_credit_reservations (
                    id uuid primary key, user_id uuid not null,
                    job_ref text, status text not null,
                    expires_at timestamptz not null,
                    reserved_credits integer not null,
                    currency text, estimated_money numeric,
                    quote_json jsonb, allocations_json jsonb,\n                    updated_at timestamptz not null default now()
                )
            """)
            await conn.execute("""
                insert into public.pricing_credit_reservations
                (id,user_id,job_ref,status,expires_at,reserved_credits,
                 currency,estimated_money,quote_json,allocations_json)
                values ($1,$2,'stage-one','reserved',now() + interval '1 second',
                        918,'USD',9.18,'{}'::jsonb,'{}'::jsonb)
            """, rid, user_id)

        # Mimic expirer selection just before renewal. The canonical release
        # must lock and recheck; merely selecting a row is not permission to
        # free its purchased lots.
        async with pool.acquire() as conn:
            selected = await conn.fetchrow(
                "select id from public.pricing_credit_reservations where id=$1", rid
            )
            assert selected

        with patch(
            "app.services.reservations.reservation_service.settings"
        ) as settings, patch(
            "app.services.reservations.reservation_service._ensure_account_row",
            new_callable=AsyncMock,
        ), patch(
            "app.services.reservations.reservation_service._backfill_legacy_lots_if_needed",
            new_callable=AsyncMock,
        ):
            settings.MAX_RESERVATION_TTL_S = 3600
            async with pool.acquire() as renew_conn:
                expires = await renew_reservation(
                    renew_conn, user_id=user_id, reservation_id=rid,
                    job_ref="stage-one", extend_seconds=900
                )
                assert expires > datetime.now(timezone.utc) + timedelta(minutes=10)
            async with pool.acquire() as release_conn:
                with pytest.raises(
                    ValueError, match="PRICING_RESERVATION_RENEWED_NOT_EXPIRED"
                ):
                    await release(
                        release_conn, user_id=user_id,
                        reservation_id=rid, idempotency_key=None,
                        channel="worker", country_code="", reason="expired",
                    )

        async with pool.acquire() as conn:
            result = await conn.fetchrow(
                "select status, reserved_credits, expires_at "
                "from public.pricing_credit_reservations where id=$1", rid
            )
            assert result["status"] == "reserved"
            assert result["reserved_credits"] == 918
            assert result["expires_at"] == expires
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "delete from public.pricing_credit_reservations where id=$1", rid
            )
        await pool.close()


@pytest.mark.asyncio
async def test_concurrent_renewals_keep_single_row_and_hold(postgres_dsn):
    pool = await asyncpg.create_pool(postgres_dsn, min_size=2, max_size=3)
    rid, user_id = uuid4(), uuid4()
    try:
        async with pool.acquire() as conn:
            await conn.execute("""
                insert into public.pricing_credit_reservations
                (id,user_id,job_ref,status,expires_at,reserved_credits,
                 currency,estimated_money,quote_json,allocations_json)
                values ($1,$2,'stage-two','reserved',now()+interval '60 seconds',
                        918,'USD',9.18,'{}'::jsonb,'{}'::jsonb)
            """, rid, user_id)
        async def renew_once():
            async with pool.acquire() as conn:
                return await renew_reservation(
                    conn, user_id=user_id, reservation_id=rid,
                    job_ref="stage-two", extend_seconds=900
                )
        with patch("app.services.reservations.reservation_service.settings") as settings:
            settings.MAX_RESERVATION_TTL_S = 3600
            first, second = await asyncio.gather(renew_once(), renew_once())
        assert first == second
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "select status,reserved_credits from public.pricing_credit_reservations where id=$1", rid
            )
            assert row["status"] == "reserved"
            assert row["reserved_credits"] == 918
    finally:
        async with pool.acquire() as conn:
            await conn.execute("delete from public.pricing_credit_reservations where id=$1", rid)
        await pool.close()
