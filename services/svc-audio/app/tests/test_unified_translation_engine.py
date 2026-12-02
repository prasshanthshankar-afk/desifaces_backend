"""Offline state-machine tests; no credentials, provider calls or database."""
import unittest
from app.services.unified_translation_engine import (
    SourceTurn, TurnResult, TranslationRejected,
    batch_fingerprint, translate_batch,
)


class MemoryStore:
    def __init__(self):
        self.rows = {}
        self.saves = []

    async def load(self, key, turn_id):
        return self.rows.get((key, turn_id))

    async def save(self, key, value):
        self.rows[(key, value.turn_id)] = value
        self.saves.append((key, value.turn_id, value.state))


class BatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.turns = [
            SourceTurn(f"1:{i}", "Asha" if i % 2 else "Arjun",
                       f"Natural dialogue line {i}", "female" if i % 2 else "male")
            for i in range(1, 11)
        ]
        self.provider_calls = []
        self.audit_calls = []
        self.repair_calls = []
        self.reject = {"1:8"}

    async def translator(self, turn):
        self.provider_calls.append(turn.turn_id)
        return "draft:" + turn.text

    async def auditor(self, turn, text):
        self.audit_calls.append(turn.turn_id)
        if turn.turn_id in self.reject:
            raise TranslationRejected("meaning_preserved_failed")

    async def repairer(self, turn, text, code):
        self.repair_calls.append(turn.turn_id)
        return "repaired:" + turn.text

    async def call(self):
        return await translate_batch(
            batch_key="known-batch", turns=self.turns, store=self.store,
            translator=self.translator, auditor=self.auditor,
            repairer=self.repairer, max_corrections=2,
        )

    async def test_one_failed_turn_does_not_erase_other_nine(self):
        result = await self.call()
        self.assertEqual(len(result), 10)
        self.assertEqual([x.state for x in result].count("validated"), 9)
        self.assertEqual(result[7].state, "needs_review")
        self.assertEqual(result[7].attempts, 3)
        self.assertEqual(self.audit_calls.count("1:8"), 3)
        self.assertEqual(self.repair_calls.count("1:8"), 2)
        self.assertEqual(len(self.store.saves), 10)

    async def test_resume_does_not_recompute_validated_turns(self):
        await self.call()
        self.reject.clear()
        await self.call()
        self.assertEqual(len(self.provider_calls), 10)
        self.assertEqual(self.audit_calls.count("1:1"), 1)
        # Exhausted attempts require an explicit human edit/new authorized
        # revision; an unchanged rerun cannot burn more provider credits.
        self.assertEqual(self.store.rows[("known-batch", "1:8")].state, "needs_review")

    async def test_resume_only_incomplete_turn_and_preserve_succeeded(self):
        await self.call()
        prior = self.store.rows[("known-batch", "1:8")]
        self.store.rows[("known-batch", "1:8")] = TurnResult(
            prior.turn_id, prior.source_hash, "needs_review",
            code=prior.code, attempts=1,
        )
        self.reject.clear()
        await self.call()
        self.assertEqual(self.provider_calls.count("1:1"), 1)
        self.assertEqual(self.provider_calls.count("1:8"), 2)
        self.assertEqual(self.store.rows[("known-batch", "1:8")].state, "validated")

    async def test_source_identity_mismatch_fails_closed(self):
        await self.call()
        self.turns[0] = SourceTurn("1:1", "Asha", "Changed", "female")
        with self.assertRaisesRegex(TranslationRejected, "stale_source_turn"):
            await self.call()

    async def test_duplicate_and_invalid_budget_blocked(self):
        self.turns[1] = self.turns[0]
        with self.assertRaisesRegex(ValueError, "duplicate_turn_id"):
            await self.call()
        with self.assertRaisesRegex(ValueError, "invalid_repair_budget"):
            await translate_batch(
                batch_key="x", turns=self.turns, store=self.store,
                translator=self.translator, auditor=self.auditor,
                repairer=self.repairer, max_corrections=99
            )

    async def test_golden_meaning_reference_and_rejected_cyrillic_candidate(self):
        turn = SourceTurn(
            "1:1", "Asha",
            "How many dreams do we call impractical when what we really mean is that they scare us?",
            "female",
        )
        expected = "हम कितने सपनों को अव्यावहारिक कह देते हैं, जबकि असल में हम उनसे डर रहे होते हैं?"
        async def draft(_):
            return "हम कितने सपनों को очевид कह देते हैं?"
        async def audit(_, candidate):
            if candidate != expected:
                raise TranslationRejected("meaning_preserved_failed")
        async def repair(_, candidate, issue):
            self.assertEqual(issue, "meaning_preserved_failed")
            return expected

        result = await translate_batch(
            batch_key="golden", turns=[turn], store=self.store,
            translator=draft, auditor=audit, repairer=repair,
        )
        self.assertEqual(result[0].state, "validated")
        self.assertEqual(result[0].translation, expected)
        self.assertEqual(result[0].attempts, 2)
        # A deterministic test double, not proof that a real provider can
        # reliably generate this sentence.
    
    def test_batch_key_is_owner_and_fingerprint_scoped(self):
        fields = dict(
            owner_id="owner-a", thread_id="thread-1",
            source_fingerprint="f" * 64,
            source_locale="en-US", target_locale="hi-IN",
            policy_version="v1",
        )
        k1 = batch_fingerprint(**fields)
        self.assertEqual(len(k1), 64)
        fields["owner_id"] = "owner-b"
        self.assertNotEqual(k1, batch_fingerprint(**fields))


if __name__ == "__main__":
    unittest.main()
