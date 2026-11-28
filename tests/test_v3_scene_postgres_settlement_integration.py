"""Real PostgreSQL settlement race test for canonical Pricing finalize().

Runs only against the disposable CI database df_reliability_test. Replaces
unrelated billing bootstrapping and ledger side-effects with minimal SQL writes
inside the *same real transaction*. Never connects to DEV/PROD.
"""
from __future__ import annotations

import asyncio
import json
import os
from uuid import uuid4
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

from app.services.reservations.reservation_service import finalize


@pytest.fixture(scope="module")
def dsn():
    value = os.environ.get("DF_CERT_POSTGRES_DSN", "")
    if not value:
        pytest.skip("DF_CERT_POSTGRES_DSN missing")
    assert value.endswith("/df_reliability_test"), "Refusing non-test database"
    assert "127.0.0.1" in value or "localhost" in value, "Refusing remote database"
    return value


async def _codec(conn):
    await conn.set_type_codec(
        "jsonb", schema="pg_catalog", encoder=json.dumps,
        decoder=json.loads, format="text",
    )


async def _ledger(conn, **kwargs):
    # Preserve the actual DB transaction boundary and enforce the real debit
    # in this isolated fixture. Other ledger metadata is deliberately omitted.
    await conn.execute(
        """insert into public.pricing_credit_ledger_events
           (user_id,event_type,credits_delta,idempotency_key)
           values($1,$2,$3,$4)
           on conflict(user_id,idempotency_key) do nothing""",
        kwargs["user_id"], kwargs["event_type"],
        kwargs["credits_delta"], kwargs["idempotency_key"],
    )


@pytest.mark.asyncio
async def test_two_reservations_for_one_scene_cannot_double_debit(dsn):
    pool = await asyncpg.create_pool(dsn, min_size=2, max_size=4, init=_codec)
    owner, scene, reservation_a, reservation_b = (
        uuid4(), str(uuid4()), uuid4(), uuid4()
    )
    try:
        async with pool.acquire() as conn:
            # Independent test database; no production tables or credentials.
            await conn.execute("""
                create table if not exists public.pricing_credit_accounts (
                    user_id uuid primary key,
                    balance_credits integer not null,
                    reserved_credits integer not null,
                    updated_at timestamptz default now()
                )
            """)
            await conn.execute("""
                create table if not exists public.pricing_credit_ledger_events (
                    id bigserial primary key,
                    user_id uuid not null,
                    event_type text not null,
                    credits_delta integer not null,
                    idempotency_key text not null,
                    unique(user_id,idempotency_key)
                )
            """)
            await conn.execute("""
                alter table public.pricing_credit_reservations
                add column if not exists billing_account_id uuid;
                alter table public.pricing_credit_reservations
                add column if not exists settlement_mode text;
                alter table public.pricing_credit_reservations
                add column if not exists service_name text;
                alter table public.pricing_credit_reservations
                add column if not exists service_action text;
                alter table public.pricing_credit_reservations
                add column if not exists sku_code text;
                alter table public.pricing_credit_reservations
                add column if not exists funding_summary_json jsonb;
                alter table public.pricing_credit_reservations
                add column if not exists finalized_at timestamptz;
                alter table public.pricing_credit_reservations
                add column if not exists country_code text;
                alter table public.pricing_credit_reservations
                add column if not exists channel text;
            """)
            await conn.execute(
                """insert into public.pricing_credit_accounts
                   (user_id,balance_credits,reserved_credits)
                   values($1,22808,1836)""", owner,
            )
            quote = {
                "billing_mode_snapshot": "bill",
                "settlement_mode": "prepaid",
                "reserved_hold_credits": 918,
                "total_credits": 918,
                "total_money": "9.18",
                "currency": "USD",
                "lines": [],
            }
            for rid in (reservation_a,reservation_b):
                await conn.execute(
                    """insert into public.pricing_credit_reservations
                       (id,user_id,job_ref,status,expires_at,
                        reserved_credits,currency,estimated_money,
                        quote_json,allocations_json,funding_summary_json,
                        settlement_mode,service_name,service_action,sku_code)
                       values($1,$2,$3,'reserved',now()+interval '1 hour',
                              918,'USD',9.18,$4::jsonb,$5::jsonb,$5::jsonb,
                              'prepaid','svc-fusion-extension',
                              'fusion.group_photo_conversation.premium_second',
                              'GROUP_TALKING_VIDEO_PREMIUM_SECOND')""",
                    rid,owner,scene,quote,{"allocations":[]},
                )

        async def once(rid):
            async with pool.acquire() as conn:
                try:
                    receipt = await finalize(
                        conn, user_id=owner, reservation_id=rid,
                        finalize_idempotency_key=(
                            "svc-fusion-extension:v3-scene:" + scene
                            + ":commit:" + str(rid)
                        ),
                        actuals={
                            "external_ref_type":"v3_scene_stage",
                            "external_ref_id":scene,
                            "actual_units":"51",
                        },
                        channel="service", country_code="",
                        billing_mode="bill",
                    )
                    return ("committed",receipt.status)
                except ValueError as exc:
                    return ("blocked",str(exc))

        with patch(
            "app.services.reservations.reservation_service._backfill_legacy_lots_if_needed",
            new_callable=AsyncMock,
        ), patch(
            "app.services.reservations.reservation_service._ledger_event",
            side_effect=_ledger,
        ), patch(
            "app.services.reservations.reservation_service._sync_legacy_credit_account_summary",
            new_callable=AsyncMock,
        ):
            outcome = await asyncio.wait_for(
                asyncio.gather(once(reservation_a),once(reservation_b)),
                timeout=20,
            )
            # Crash after Pricing debit but before scene review attachment:
            # retrying the winning reservation must replay its receipt without
            # consuming a second credit or writing a second debit.
            winning_id = (reservation_a, reservation_b)[
                next(i for i, value in enumerate(outcome) if value[0] == "committed")
            ]
            replay = await once(winning_id)
            assert replay == ("committed", "committed"), replay
        assert [x[0] for x in outcome].count("committed") == 1, outcome
        assert [x[1] for x in outcome if x[0]=="blocked"] == [
            "PRICING_SCENE_ALREADY_SETTLED"
        ], outcome
        async with pool.acquire() as conn:
            debits = await conn.fetchval(
                """select count(*) from public.pricing_credit_ledger_events
                   where user_id=$1 and credits_delta<0""",owner,
            )
            balance = await conn.fetchrow(
                """select balance_credits,reserved_credits
                   from public.pricing_credit_accounts where user_id=$1""",owner,
            )
            assert debits == 1
            assert balance["balance_credits"] == 21890
            assert balance["reserved_credits"] == 918
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "delete from public.pricing_credit_ledger_events where user_id=$1",
                owner,
            )
            await conn.execute(
                "delete from public.pricing_credit_reservations where user_id=$1",
                owner,
            )
            await conn.execute(
                "delete from public.pricing_credit_accounts where user_id=$1",
                owner,
            )
        await pool.close()
