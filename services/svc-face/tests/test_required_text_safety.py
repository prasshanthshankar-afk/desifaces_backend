"""No-network tests for required Face Studio prompt moderation."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from app.services.safety_service import SafetyService
from desifaces_shared.safety import SafetyStatus


def _response(**changes):
    values = {"Hate": 0, "SelfHarm": 0, "Sexual": 0, "Violence": 0}
    values.update(changes)
    return SimpleNamespace(categories_analysis=[
        SimpleNamespace(category=key, severity=value)
        for key, value in values.items()
    ])


class RequiredTextSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = SafetyService.__new__(SafetyService)
        self.service.client = Mock()
        self.service.client.analyze_text.return_value = _response()

    async def test_safe_prompt_passes_completed_check(self):
        result = await self.service.validate_text_decision("A family at a cultural festival")
        self.assertTrue(result.allow)
        self.assertEqual(result.status, SafetyStatus.PASS)
        self.service.client.analyze_text.assert_called_once()

    async def test_missing_provider_blocks_and_is_retryable(self):
        self.service.client = None
        result = await self.service.validate_text_decision("A scenic garden")
        self.assertFalse(result.allow)
        self.assertTrue(result.findings[0].retryable)
        self.assertIn("try again later", result.legacy_tuple()[1])

    async def test_provider_failure_blocks(self):
        self.service.client.analyze_text.side_effect = TimeoutError("offline")
        result = await self.service.validate_text_decision("A scenic garden")
        self.assertFalse(result.allow)
        self.assertEqual(result.findings[0].code, "CONTENT_SAFETY_PROVIDER_UNAVAILABLE")

    async def test_empty_provider_response_blocks(self):
        self.service.client.analyze_text.return_value = SimpleNamespace(categories_analysis=[])
        self.assertFalse((await self.service.validate_text_decision("A scenic garden")).allow)

    async def test_missing_category_blocks(self):
        self.service.client.analyze_text.return_value = SimpleNamespace(categories_analysis=[
            SimpleNamespace(category="Hate", severity=0)
        ])
        self.assertFalse((await self.service.validate_text_decision("A scenic garden")).allow)

    async def test_malformed_severity_blocks(self):
        for value in (None, "invalid", -1, True, 99):
            with self.subTest(value=value):
                self.service.client.analyze_text.return_value = _response(Sexual=value)
                self.assertFalse((await self.service.validate_text_decision("A scenic garden")).allow)

    async def test_contextual_unsafe_result_blocks(self):
        self.service.client.analyze_text.return_value = _response(Sexual=6)
        result = await self.service.validate_text_decision("A fictional scene")
        self.assertFalse(result.allow)
        self.assertEqual(result.findings[0].category, "sexual")

    async def test_deterministic_rejection_needs_no_remote_call(self):
        result = await self.service.validate_text_decision("Generate explicit sexual content")
        self.assertFalse(result.allow)
        self.service.client.analyze_text.assert_not_called()


if __name__ == "__main__":
    unittest.main()
