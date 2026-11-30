"""Behavioral route tests loaded from the real recovery function AST.

This tests the orchestration control flow with isolated fake persistence and
Pricing clients. No live DB, external provider, Azure credentials or customer
credits are involved. The real function body is used without importing the
container's heavyweight Azure/provider modules.
"""
from __future__ import annotations

import ast
import asyncio
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException


def _load_recovery_route(namespace):
    source = (
        Path(__file__).resolve().parents[1]
        / "services/svc-fusion-extension/app/app/api/routes/v3_scene_pricing.py"
    ).read_text(encoding="utf-8")
    module = ast.parse(source)
    original = next(
        node for node in module.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "recover_expired_stitched_scene"
    )
    # Keep the exact implemented function body; remove only FastAPI
    # decorators/type annotations/default injections for isolated invocation.
    method = ast.AsyncFunctionDef(
        name=original.name,
        args=ast.arguments(
            posonlyargs=[],
            args=[ast.arg(arg="body"), ast.arg(arg="user_id"), ast.arg(arg="pool")],
            kwonlyargs=[], kw_defaults=[], defaults=[],
        ),
        body=original.body,
        decorator_list=[],
        returns=None,
        type_comment=None,
    )
    isolated = ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[]))
    exec(compile(isolated, "v3_scene_pricing.py", "exec"), namespace)
    return namespace[original.name]


class FakeContext:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return FakeContext(self.conn)


@pytest.fixture
def route_case(monkeypatch):
    stage, original, replacement, media, attempt = [uuid4() for _ in range(5)]
    owner, account, project, workflow, scene_id = [uuid4() for _ in range(5)]
    lineage = "unchanged-approval-lineage"
    commit_key = f"consume:svc-fusion-extension:v3-scene:{stage}:commit:{replacement}"
    stored = {
        "state": "commit_pending",
        "reservation_id": str(original),
        "turn_count": 7,
        "estimated_units": "51",
        "audio_lineage_hash": lineage,
        "pricing": {"reservation_id": str(original), "state": "reserved"},
    }
    scene = {
        "owner_user_id": owner,
        "current_stage": "fusion",
        "state": "generating",
        "scene_id": scene_id,
        "metadata_json": {"fusion_parent_pricing": stored},
    }
    children = [
        {"dialogue_turn_id": str(uuid4()), "status": "succeeded",
         "video_url": f"https://example.invalid/{i}.mp4"}
        for i in range(7)
    ]
    attempt_row = {
        "attempt_id": attempt,
        "state": "running",
        "metadata_json": {"children": children, "stitched_media_id": str(media)},
    }
    original_hold = {
        "id": original, "user_id": owner, "status": "released",
        "job_ref": str(stage), "reserved_credits": 918,
        "service_action": "fusion.group_photo_conversation.premium_second",
        "sku_code": "GROUP_TALKING_VIDEO_PREMIUM_SECOND",
        "currency": "USD",
        "funding_summary_json": {"released_reason": "expired"},
    }
    outcome = {"debits": [], "settled": False, "review": False, "allow_lock": True}

    class FakeConn:
        def __init__(self):
            self.execute_calls = []

        async def fetchval(self, query, *args):
            return outcome["allow_lock"] if "pg_try_advisory_lock" in query else True

        async def fetchrow(self, query, *args):
            if "from public.v3_studio_stage_attempts" in query:
                return attempt_row
            if "from public.pricing_credit_reservations" in query:
                return original_hold
            if "select s.state as stage_state" in query:
                return {
                    "stage_state": "awaiting_review" if outcome["review"] else "generating",
                    "pricing_state": "committed" if outcome["settled"] else "reserved",
                    "attempt_state": "succeeded" if outcome["review"] else "running",
                    "output_media_id": str(media) if outcome["review"] else None,
                    "attempt_media_id": str(media) if outcome["review"] else None,
                }
            raise AssertionError("Unexpected SQL fetchrow")

        async def fetch(self, query, *args):
            return [{"idempotency_key": key} for key in outcome["debits"]]

        async def execute(self, query, *args):
            self.execute_calls.append(query)
            return "UPDATE 1"

    conn = FakeConn()
    pool = FakePool(conn)
    pricing = SimpleNamespace(
        preview=AsyncMock(return_value=SimpleNamespace(
            quote_breakdown={"total_credits": "918"},
            quote_id="recovery-preview", preview_fingerprint="same-quote",
            currency="USD",
        )),
        reserve=AsyncMock(return_value=SimpleNamespace(
            status="reserved", reservation_id=str(replacement),
            reserved_units="918",
        )),
    )
    async def persist(*args, **kwargs):
        scene["metadata_json"]["fusion_parent_pricing"] = kwargs["record"]

    async def commit(*args, **kwargs):
        outcome["debits"] = [commit_key]
        outcome["settled"] = True
        return SimpleNamespace(pricing={"state": "committed"})

    finalizer = AsyncMock()

    def contract(*args, **kwargs):
        return {
            "units": 51, "service_name": "svc-fusion-extension",
            "service_action": original_hold["service_action"],
            "variant_code": original_hold["sku_code"],
            "unit_type": "second", "provider": "omnihuman",
        }

    namespace = {
        "UUID": UUID, "HTTPException": HTTPException,
        "_clean": lambda value: str(value or "").strip(),
        "_as_dict": lambda value: dict(value or {}),
        "_resolve_account_or_401": AsyncMock(return_value=SimpleNamespace(account_id=account)),
        "_scene_measurement": AsyncMock(return_value=(scene, children, 50.511, 1, lineage)),
        "_scene_pricing_contract": contract,
        "_stored_parent_pricing": lambda scene: scene["metadata_json"]["fusion_parent_pricing"],
        "finished_children_match": lambda items, count: (
            len(items) == count and all(
                child.get("status") == "succeeded" and child.get("video_url")
                for child in items
            )
        ),
        "scene_debit_replay_allowed": lambda keys, recovery_started, expected_key: (
            not keys or (recovery_started and keys == [expected_key])
        ),
        "_pricing_meta": lambda **kwargs: {},
        "_pricing_client": lambda: pricing,
        "build_preview_request": lambda req: req,
        "build_reserve_request": lambda req: req,
        "PricingPreviewSpec": lambda **kwargs: SimpleNamespace(**kwargs),
        "PricingReserveSpec": lambda **kwargs: SimpleNamespace(**kwargs),
        "ScenePricingKey": lambda **kwargs: SimpleNamespace(**kwargs),
        "commit_scene_pricing": AsyncMock(side_effect=commit),
        "_persist_parent_pricing_for_reservation": AsyncMock(side_effect=persist),
        "confirmed_review_checkpoint": lambda completed, media_id: bool(
            completed and completed["stage_state"] == "awaiting_review"
            and completed["pricing_state"] == "committed"
            and completed["attempt_state"] == "succeeded"
            and completed["output_media_id"] == media_id
            and completed["attempt_media_id"] == media_id
        ),
        "_out": lambda **kwargs: SimpleNamespace(pricing=kwargs["pricing"]),
    }
    # The endpoint imports this module only after Pricing is committed.
    fake_module = types.ModuleType("app.workers.v3_scene_coordinator")
    fake_module._finalize_scene = finalizer
    for name in ("app", "app.workers"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "app.workers.v3_scene_coordinator", fake_module)
    route = _load_recovery_route(namespace)
    body = SimpleNamespace(
        project_id=project, workflow_id=workflow, stage_run_id=stage,
        original_reservation_id=original, stitched_media_id=media,
    )
    return SimpleNamespace(route=route, body=body, pool=pool, owner=owner,
                           pricing=pricing, finalizer=finalizer,
                           outcome=outcome, scene=scene,
                           replacement=replacement, commit_key=commit_key,
                           namespace=namespace)


@pytest.mark.asyncio
async def test_recovery_is_disabled_by_default(route_case, monkeypatch):
    monkeypatch.delenv("DF_V3_EXPIRED_SCENE_RECOVERY_ENABLED", raising=False)
    with pytest.raises(HTTPException) as e:
        await route_case.route(route_case.body, str(route_case.owner), route_case.pool)
    assert e.value.status_code == 503
    route_case.pricing.reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_rejects_nonallowlisted_stage(route_case, monkeypatch):
    monkeypatch.setenv("DF_V3_EXPIRED_SCENE_RECOVERY_ENABLED", "1")
    monkeypatch.setenv("DF_V3_EXPIRED_SCENE_RECOVERY_STAGE_ID", str(uuid4()))
    with pytest.raises(HTTPException) as e:
        await route_case.route(route_case.body, str(route_case.owner), route_case.pool)
    assert e.value.status_code == 403
    route_case.pricing.reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_rejects_when_coordinator_holds_lock(route_case, monkeypatch):
    monkeypatch.setenv("DF_V3_EXPIRED_SCENE_RECOVERY_ENABLED", "1")
    monkeypatch.setenv("DF_V3_EXPIRED_SCENE_RECOVERY_STAGE_ID", str(route_case.body.stage_run_id))
    route_case.outcome["allow_lock"] = False
    with pytest.raises(HTTPException) as e:
        await route_case.route(route_case.body, str(route_case.owner), route_case.pool)
    assert e.value.status_code == 409
    route_case.pricing.reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_crash_after_commit_before_review_replays_without_new_hold(route_case, monkeypatch):
    monkeypatch.setenv("DF_V3_EXPIRED_SCENE_RECOVERY_ENABLED", "1")
    monkeypatch.setenv("DF_V3_EXPIRED_SCENE_RECOVERY_STAGE_ID", str(route_case.body.stage_run_id))

    async def first_finalization(*args, **kwargs):
        raise RuntimeError("simulated crash after settlement")

    route_case.finalizer.side_effect = first_finalization
    with pytest.raises(RuntimeError, match="simulated crash"):
        await route_case.route(route_case.body, str(route_case.owner), route_case.pool)
    assert route_case.outcome["debits"] == [route_case.commit_key]
    assert route_case.pricing.reserve.await_count == 1

    async def second_finalization(*args, **kwargs):
        route_case.outcome["review"] = True

    route_case.finalizer.side_effect = second_finalization
    result = await route_case.route(route_case.body, str(route_case.owner), route_case.pool)
    assert result.pricing["state"] == "committed"
    assert route_case.pricing.reserve.await_count == 1
    assert route_case.finalizer.await_count == 2
    assert route_case.outcome["debits"] == [route_case.commit_key]
