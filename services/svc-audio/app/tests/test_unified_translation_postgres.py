"""PostgreSQL translation-store integration tests on disposable CI database."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import asyncpg

from app.services.unified_translation_engine import SourceTurn, TurnResult, TranslationRejected
from app.services.unified_translation_store import BatchIdentity, PostgresTurnStore


@unittest.skipUnless(os.getenv("DF_CERT_POSTGRES_DSN"), "requires disposable PostgreSQL")
class StoreIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(os.environ["DF_CERT_POSTGRES_DSN"])
        self.owner = uuid4()
        self.other = uuid4()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO core.users(id) VALUES($1),($2)",
                self.owner, self.other,
            )
        self.identity = BatchIdentity(
            owner_id=self.owner,
            thread_id=str(uuid4()),
            fingerprint="f" * 64,
            source_locale="en-US",
            target_locale="hi-IN",
            policy_version="v1",
        )
        self.store = PostgresTurnStore(self.pool, self.identity)
        self.turns = [
            SourceTurn("1:1", "Asha", "How many dreams do we postpone?", "female"),
            SourceTurn("1:2", "Arjun", "Fear disguises itself as practicality.", "male"),
        ]

    async def asyncTearDown(self):
        async with self.pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM public.dev101_translation_batches WHERE owner_user_id=$1",
                self.owner,
            )
            await conn.execute(
                "DELETE FROM core.users WHERE id = ANY($1::uuid[])",
                [self.owner, self.other],
            )
        await self.pool.close()

    async def test_resume_and_prevent_downgrade_or_stale_replacement(self):
        key = await self.store.initialize(self.turns)
        self.assertEqual(key, await self.store.initialize(self.turns))
        first = self.turns[0]
        await self.store.save(
            key, TurnResult(first.turn_id, first.source_hash, "validated",
                            "हम कितने सपने टालते हैं?", attempts=1)
        )
        await self.store.save(
            key, TurnResult(first.turn_id, first.source_hash, "needs_review",
                            code="meaning_changed", attempts=3)
        )
        record = await self.store.load(key, first.turn_id)
        self.assertEqual(record.state, "validated")
        self.assertEqual(record.translation, "हम कितने सपने टालते हैं?")
        with self.assertRaisesRegex(TranslationRejected, "stale_batch_snapshot"):
            await self.store.initialize(
                [SourceTurn(first.turn_id, first.speaker, "Altered", first.gender),
                 self.turns[1]]
            )

    async def test_processor_retains_successes_after_independent_audit_failure(self):
        from app.services.dev_provider_translation import DevTranslationRejected
        from app.services.unified_translation_processor import process_translation_batch

        key = await self.store.initialize(
            self.turns, scene_context="Two friends planning their future"
        )
        await self.store.bind_provider_route("sarvam:mayura:v1")
        provider_calls = []

        async def fake_translate(pool, **kwargs):
            self.assertTrue(kwargs["require_natural_speech_check"])
            self.assertEqual(
                kwargs["original_context"]["scene_context"],
                "Two friends planning their future",
            )
            provider_calls.append(kwargs["text"])
            if "Fear disguises" in kwargs["text"]:
                raise DevTranslationRejected("natural_speech_check_failed")
            return ("हम कितने सपने टालते हैं?", "sarvam", "mayura:v1")

        async def provider_route(pool, **kwargs):
            return {"provider_code": "sarvam", "model_code": "mayura:v1"}

        with patch.dict(os.environ, {
            "DF_RUNTIME_ENV": "dev",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED": "true",
        }), patch(
            "app.services.unified_translation_processor.selected_for_dev",
            return_value=True,
        ), patch(
            "app.services.unified_translation_processor.resolve_approved_translation_route",
            side_effect=provider_route,
        ), patch(
            "app.services.unified_translation_processor.translate_approved",
            side_effect=fake_translate,
        ):
            result = await process_translation_batch(self.pool, key)
            repeat = await process_translation_batch(self.pool, key)

        self.assertEqual(result["validated_count"], 1)
        self.assertEqual(result["needs_review_count"], 1)
        self.assertEqual(repeat["validated_count"], 1)
        self.assertEqual(len(provider_calls), 2)
        self.assertEqual((await self.store.load(key, "1:1")).state, "validated")
        self.assertEqual((await self.store.load(key, "1:2")).state, "needs_review")
        async with self.pool.acquire() as conn:
            batch = await conn.fetchrow(
                "SELECT state,processing_lease_until FROM public.dev101_translation_batches WHERE batch_key=$1",
                key,
            )
        self.assertEqual(batch["state"], "awaiting_user_review")
        self.assertIsNone(batch["processing_lease_until"])
        async with self.pool.acquire() as conn:
            attempts = await conn.fetchval(
                """SELECT count(*) FROM public.dev101_translation_attempts
                   WHERE batch_key=$1""", key,
            )
        self.assertEqual(attempts, 2)  # One durable outcome per line; no replay

    async def test_worker_discovers_only_unprocessed_batches(self):
        from app.workers.unified_translation_worker import discover_pending_batches
        key = await self.store.initialize(self.turns)
        self.assertIn(key, await discover_pending_batches(self.pool))
        await self.store.save(
            key, TurnResult("1:1", self.turns[0].source_hash, "validated",
                            "हम कितने सपने टालते हैं?", attempts=1)
        )
        # The remaining queued line still requires processing.
        self.assertIn(key, await discover_pending_batches(self.pool))
        await self.store.save(
            key, TurnResult("1:2", self.turns[1].source_hash, "needs_review",
                            code="meaning_changed", attempts=1)
        )
        self.assertNotIn(key, await discover_pending_batches(self.pool))

    async def test_unexpected_processing_failure_is_backed_off_then_blocked(self):
        from app.services.unified_translation_processor import process_translation_batch
        key = await self.store.initialize(self.turns)
        await self.store.bind_provider_route("sarvam:mayura:v1")

        async def broken_translate(pool, **kwargs):
            raise RuntimeError("controlled_test_crash")

        async def provider_route(pool, **kwargs):
            return {"provider_code": "sarvam", "model_code": "mayura:v1"}

        with patch.dict(os.environ, {
            "DF_RUNTIME_ENV": "dev",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED": "true",
        }), patch(
            "app.services.unified_translation_processor.selected_for_dev",
            return_value=True,
        ), patch(
            "app.services.unified_translation_processor.resolve_approved_translation_route",
            side_effect=provider_route,
        ), patch(
            "app.services.unified_translation_processor.translate_approved",
            side_effect=broken_translate,
        ):
            for _ in range(3):
                with self.assertRaisesRegex(RuntimeError, "controlled_test_crash"):
                    await process_translation_batch(self.pool, key)

        async with self.pool.acquire() as conn:
            state = await conn.fetchrow(
                "SELECT state,processing_failures FROM public.dev101_translation_batches WHERE batch_key=$1",
                key,
            )
        self.assertEqual(state["state"], "blocked")
        self.assertEqual(state["processing_failures"], 3)

    async def test_manual_retry_only_failed_turn_and_strict_budget(self):
        key = await self.store.initialize(self.turns)
        await self.store.save(
            key, TurnResult("1:1", self.turns[0].source_hash,
                            "validated", "सही अनुवाद", attempts=1)
        )
        await self.store.save(
            key, TurnResult("1:2", self.turns[1].source_hash,
                            "needs_review", code="meaning_changed", attempts=1)
        )
        async with self.store.exclusive_run():
            first_retry = await self.store.requeue_rejected_turn(
                "1:2", self.turns[1].source_hash,
            )
            self.assertEqual(first_retry, 1)
            with self.assertRaisesRegex(TranslationRejected, "only_rejected"):
                await self.store.requeue_rejected_turn(
                    "1:2", self.turns[1].source_hash,
                )
        self.assertEqual((await self.store.load(key, "1:1")).state, "validated")
        self.assertEqual((await self.store.load(key, "1:2")).state, "queued")
        await self.store.save(
            key, TurnResult("1:2", self.turns[1].source_hash,
                            "needs_review", code="meaning_changed", attempts=1)
        )
        async with self.store.exclusive_run():
            second_retry = await self.store.requeue_rejected_turn(
                "1:2", self.turns[1].source_hash,
            )
        self.assertEqual(second_retry, 2)
        await self.store.save(
            key, TurnResult("1:2", self.turns[1].source_hash,
                            "needs_review", code="meaning_changed", attempts=1)
        )
        with self.assertRaisesRegex(TranslationRejected, "manual_retry_limit"):
            async with self.store.exclusive_run():
                await self.store.requeue_rejected_turn(
                    "1:2", self.turns[1].source_hash,
                )
        self.assertEqual((await self.store.load(key, "1:1")).state, "validated")
        self.assertEqual((await self.store.load(key, "1:2")).state, "needs_review")

    async def test_human_correction_is_persisted_unapproved_and_idempotent(self):
        key = await self.store.initialize(self.turns)
        await self.store.save(
            key, TurnResult("1:1", self.turns[0].source_hash,
                            "validated", "पहला अनुवाद", attempts=1)
        )
        await self.store.save(
            key, TurnResult("1:2", self.turns[1].source_hash,
                            "needs_review", code="meaning_changed", attempts=1)
        )
        edited = "डर अक्सर समझदारी का रूप ले लेता है।"
        async with self.store.exclusive_run():
            revision = await self.store.save_human_edit(
                "1:2", self.turns[1].source_hash, edited
            )
            same = await self.store.save_human_edit(
                "1:2", self.turns[1].source_hash, edited
            )
        self.assertEqual(revision, same)
        row = await self.store.load(key, "1:2")
        self.assertEqual(row.state, "edited_pending_approval")
        self.assertEqual(row.translation, edited)
        self.assertEqual((await self.store.load(key, "1:1")).state, "validated")
        async with self.pool.acquire() as conn:
            audit_count = await conn.fetchval(
                "SELECT count(*) FROM public.dev101_translation_human_edits WHERE batch_key=$1",
                key,
            )
        self.assertEqual(audit_count, 1)
        with self.assertRaisesRegex(TranslationRejected, "stale_or_missing_turn"):
            async with self.store.exclusive_run():
                await self.store.save_human_edit("1:2", "0"*64, "Incorrect")

    async def test_batch_owner_isolation(self):
        key = await self.store.initialize(self.turns)
        foreign = PostgresTurnStore(
            self.pool, BatchIdentity(
                owner_id=self.other,
                thread_id=self.identity.thread_id,
                fingerprint=self.identity.fingerprint,
                source_locale=self.identity.source_locale,
                target_locale=self.identity.target_locale,
                policy_version=self.identity.policy_version,
            )
        )
        with self.assertRaisesRegex(PermissionError, "key_mismatch"):
            await foreign.load(key, "1:1")
        with self.assertRaisesRegex(PermissionError, "key_mismatch"):
            await foreign.save(
                key, TurnResult("1:1", self.turns[0].source_hash, "validated",
                                "Not allowed", attempts=1)
            )

    async def test_only_one_worker_may_translate_same_batch(self):
        await self.store.initialize(self.turns)
        competing = PostgresTurnStore(self.pool, self.identity)
        async with self.store.exclusive_run():
            with self.assertRaisesRegex(
                TranslationRejected, "translation_batch_in_progress"
            ):
                async with competing.exclusive_run():
                    self.fail("a duplicate provider call would have begun")
        async with competing.exclusive_run():
            self.assertEqual(
                (await competing.load(self.identity.key, "1:1")).state, "queued"
            )

    async def test_failed_turn_is_persisted_without_erasing_other(self):
        key = await self.store.initialize(self.turns)
        await self.store.save(
            key, TurnResult("1:1", self.turns[0].source_hash, "validated",
                            "स्वीकृत प्रारूप", attempts=1)
        )
        await self.store.save(
            key, TurnResult("1:2", self.turns[1].source_hash, "needs_review",
                            code="meaning_changed", attempts=3)
        )
        self.assertEqual((await self.store.load(key, "1:1")).state, "validated")
        self.assertEqual((await self.store.load(key, "1:2")).state, "needs_review")
        self.assertEqual((await self.store.load(key, "1:2")).translation, "")


if __name__ == "__main__":
    unittest.main()
