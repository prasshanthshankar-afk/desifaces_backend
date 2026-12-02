"""PostgreSQL translation-store integration tests on disposable CI database."""
from __future__ import annotations

import os
import unittest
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
