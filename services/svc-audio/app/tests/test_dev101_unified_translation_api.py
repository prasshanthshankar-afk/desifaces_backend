"""Default-off and owner-scoped HTTP contract tests (no live provider)."""
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4
from fastapi import HTTPException

from app.api.routes.dev101_unified_translation import read_translation_batch


class FakeConnection:
    def __init__(self, owner, exists):
        self.owner = owner
        self.exists = exists

    async def fetchrow(self, sql, key, user_id):
        if not self.exists or user_id != self.owner:
            return None
        return {
            "batch_key": key, "director_thread_id": "director-thread",
            "source_fingerprint": "a" * 64,
            "source_locale": "en-US", "target_locale": "hi-IN",
            "policy_version": "v1", "state": "awaiting_user_review",
        }

    async def fetch(self, sql, key, user_id):
        if user_id != self.owner:
            return []
        return [{
            "turn_id": "1:1", "turn_order": 0, "speaker": "Asha",
            "source_text": "We should try.", "translated_text": "हमें प्रयास करना चाहिए।",
            "state": "validated", "quality_code": "", "revision": 1,
        }, {
            "turn_id": "1:2", "turn_order": 1, "speaker": "Arjun",
            "source_text": "We can fail.", "translated_text": "",
            "state": "needs_review", "quality_code": "meaning_preserved_failed",
            "revision": 1,
        }]


class FakePool:
    def __init__(self, owner, exists=True):
        self.conn = FakeConnection(owner, exists)

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


class ReadBatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = uuid4()
        self.other = uuid4()
        self.batch_key = "a" * 64
        self.pool = FakePool(self.owner)

    async def read(self, user=None, claims=None):
        return await read_translation_batch(
            self.batch_key,
            claims=claims or {"sub": str(user or self.owner)},
            pool=self.pool,
        )

    async def test_default_off_and_no_production_route(self):
        with patch.dict("os.environ", {
            "DF_RUNTIME_ENV": "dev",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED": "false",
        }):
            with self.assertRaises(HTTPException) as captured:
                await self.read()
            self.assertEqual(captured.exception.status_code, 404)
        with patch.dict("os.environ", {
            "DF_RUNTIME_ENV": "prod",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED": "true",
        }):
            with self.assertRaises(HTTPException) as captured:
                await self.read()
            self.assertEqual(captured.exception.status_code, 404)

    async def test_owner_only_and_successfully_preserved_partial_results(self):
        with patch.dict("os.environ", {
            "DF_RUNTIME_ENV": "dev",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED": "true",
        }), patch("app.api.routes.dev101_unified_translation.selected_for_dev",
                  return_value=True):
            with self.assertRaises(HTTPException) as captured:
                await self.read(self.other)
            self.assertEqual(captured.exception.status_code, 404)
            data = await self.read()
            self.assertIs(data["approved"], False)
            self.assertEqual([x["state"] for x in data["turns"]],
                             ["validated", "needs_review"])
            self.assertEqual(data["turns"][1]["text"], "")
            self.assertEqual(data["turns"][0]["speaker"], "Asha")

    async def test_service_bearer_forbidden_even_with_owner_sub(self):
        with patch.dict("os.environ", {
            "DF_RUNTIME_ENV": "dev",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED": "true",
        }):
            with self.assertRaises(HTTPException) as captured:
                await self.read(claims={
                    "sub": str(self.owner), "token_type": "service",
                })
            self.assertEqual(captured.exception.status_code, 403)

    async def test_unselected_cohort_forbidden(self):
        with patch.dict("os.environ", {
            "DF_RUNTIME_ENV": "dev",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED": "true",
        }), patch("app.api.routes.dev101_unified_translation.selected_for_dev",
                  return_value=False):
            with self.assertRaises(HTTPException) as captured:
                await self.read()
            self.assertEqual(captured.exception.status_code, 403)



class MutationTests(unittest.IsolatedAsyncioTestCase):
    async def test_edit_and_retry_use_real_shared_authorization(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        from app.api.routes import dev101_unified_translation as api
        owner = uuid4()
        key = "a" * 64
        turn = SimpleNamespace(turn_id="1:1", source_hash="source-hash")
        snapshot = SimpleNamespace(thread_id="director-thread",
            fingerprint="b" * 64, source_locale="en-US",
            target_locale="hi-IN", turns=[turn], scene_context="scene")
        conn = MagicMock()
        conn.fetchrow = AsyncMock(return_value={
            "director_thread_id": snapshot.thread_id,
            "source_fingerprint": snapshot.fingerprint,
            "source_locale": snapshot.source_locale,
            "target_locale": snapshot.target_locale,
            "policy_version": "unified-v1",
        })
        conn.fetch = AsyncMock(return_value=[
            {"speaker": "Asha", "speaker_gender": "female"}])
        pool = MagicMock()
        @asynccontextmanager
        async def acquire():
            yield conn
        pool.acquire = acquire
        store = MagicMock()
        @asynccontextmanager
        async def exclusive():
            yield
        store.exclusive_run = exclusive
        store.initialize = AsyncMock()
        store.requeue_rejected_turn = AsyncMock(return_value=1)
        store.save_human_edit = AsyncMock(return_value=2)
        claims = {"sub": str(owner)}
        creds = SimpleNamespace(credentials="user-token")
        with patch.dict("os.environ", {
            "DF_RUNTIME_ENV": "dev",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED": "true",
        }), patch.object(api, "selected_for_dev", return_value=True), \
             patch.object(api, "_verified_director_snapshot", new=AsyncMock(return_value=snapshot)) as verify, \
             patch.object(api, "BatchIdentity", return_value=SimpleNamespace(key=key)), \
             patch.object(api, "PostgresTurnStore", return_value=store):
            edited = await api.edit_translation_turn(key, "1:1",
                api.HumanTranslationEdit(text="corrected"), creds, claims, pool)
            retried = await api.retry_failed_translation_turn(key, "1:1", creds, claims, pool)
            self.assertFalse(edited["approved"])
            self.assertFalse(retried["approved"])
            store.save_human_edit.assert_awaited_once_with("1:1", "source-hash", "corrected")
            store.requeue_rejected_turn.assert_awaited_once_with("1:1", "source-hash")
            self.assertEqual(verify.await_count, 2)
            self.assertEqual(verify.call_args.kwargs["access_token"], "user-token")
            conn.fetchrow.return_value = None
            with self.assertRaises(HTTPException) as denied:
                await api.retry_failed_translation_turn(key, "1:1", creds, claims, pool)
            self.assertEqual(denied.exception.status_code, 404)
            self.assertEqual(store.requeue_rejected_turn.await_count, 1)


if __name__ == "__main__":
    unittest.main()
