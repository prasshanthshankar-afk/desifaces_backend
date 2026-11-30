"""Real PostgreSQL certification for V3 coordinator resume eligibility.

Uses the exact SQL embedded in the coordinator, executed only against
DF_CERT_POSTGRES_DSN pointing to the disposable GitHub Actions database.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest


@pytest.mark.asyncio
async def test_post_commit_resume_and_expired_hold_quarantine():
    dsn = os.environ.get("DF_CERT_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("disposable test DB not configured")
    assert dsn.endswith("/df_reliability_test"), "Refusing non-certification database"
    assert "localhost" in dsn or "127.0.0.1" in dsn, "Refusing remote database"

    source = (
        Path(__file__).resolve().parents[1]
        / "services/svc-fusion-extension/app/app/workers/v3_scene_coordinator.py"
    ).read_text(encoding="utf-8")
    func = source.split("async def _candidate_rows(", 1)[1]
    select = func.split("rows = await conn.fetch(", 1)[1].split('"""', 2)[1]
    assert "stitched_media_id" in select
    assert "PRICING_INVALID_RESERVATION_STATUS:released" in select

    conn = await asyncpg.connect(dsn)
    cases = []
    try:
        await conn.execute("""
            create table if not exists public.v3_studio_workflows (
                workflow_id uuid primary key,
                account_id uuid not null,
                owner_user_id uuid not null,
                project_id uuid not null
            );
            create table if not exists public.v3_studio_stage_runs (
                stage_run_id uuid primary key,
                workflow_id uuid not null,
                scene_id uuid not null,
                state text not null,
                stage_type text not null,
                scope_type text not null,
                metadata_json jsonb not null default '{}'::jsonb,
                updated_at timestamptz not null default now()
            );
            create table if not exists public.v3_studio_stage_attempts (
                attempt_id uuid primary key,
                stage_run_id uuid not null,
                attempt_no integer not null,
                state text not null,
                created_at timestamptz not null default now(),
                metadata_json jsonb not null default '{}'::jsonb
            );
        """)

        states = (
            ("committed", "", True, True),
            ("committed", "", False, False),
            ("commit_pending", "PRICING_INVALID_RESERVATION_STATUS:released", True, False),
            ("reserved", "", False, True),
            ("commit_pending", "some transient error", True, True),
            ("commit_pending", "PRICING_INVALID_RESERVATION_STATUS:expired", True, False),
        )
        for pricing_state, error, has_media, expected in states:
            workflow_id, stage_id, attempt_id = uuid4(), uuid4(), uuid4()
            await conn.execute(
                """insert into public.v3_studio_workflows
                   (workflow_id, account_id, owner_user_id, project_id)
                   values($1,$2,$3,$4)""",
                workflow_id, uuid4(), uuid4(), uuid4()
            )
            await conn.execute(
                """insert into public.v3_studio_stage_runs
                   (stage_run_id, workflow_id, scene_id, state, stage_type,
                    scope_type, metadata_json) values
                   ($1,$2,$3,'generating','fusion','scene',$4::jsonb)""",
                stage_id, workflow_id, uuid4(),
                json.dumps({"fusion_parent_pricing":{"state":pricing_state}}),
            )
            await conn.execute(
                """insert into public.v3_studio_stage_attempts
                   (attempt_id,stage_run_id,attempt_no,state,metadata_json)
                   values($1,$2,1,'running',$3::jsonb)""",
                attempt_id, stage_id, json.dumps({
                    "parent_pricing_commit_error":error,
                    "stitched_media_id":str(uuid4()) if has_media else None,
                }),
            )
            cases.append((stage_id, expected))
        selected = await conn.fetch(select, 50)
        selected_ids = {row["stage_run_id"] for row in selected}
        for stage_id, expected in cases:
            assert (stage_id in selected_ids) is expected, (
                f"coordinator candidate mismatch stage={stage_id} expected={expected}"
            )
    finally:
        for stage_id, _ in cases:
            await conn.execute(
                "delete from public.v3_studio_stage_attempts where stage_run_id=$1",
                stage_id,
            )
            workflow_id = await conn.fetchval(
                "delete from public.v3_studio_stage_runs where stage_run_id=$1 returning workflow_id",
                stage_id,
            )
            if workflow_id:
                await conn.execute(
                    "delete from public.v3_studio_workflows where workflow_id=$1",
                    workflow_id,
                )
        await conn.close()
