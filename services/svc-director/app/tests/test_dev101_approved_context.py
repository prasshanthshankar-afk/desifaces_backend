"""Regression tests for actual conversation settings resolution."""
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4
from fastapi import HTTPException
from app.audio_voice_routes import _conversation_settings

def approved(target="hi-IN", source="en-US"):
    return {"locale": source, "metadata_json": {"approved_localization": {
        "approved_by_user": True, "target_locale": target, "text": "approved draft"
    }}}

class ApprovedContextTests(unittest.IsolatedAsyncioTestCase):
    async def resolve(self, rows, fallback=None):
        conn = AsyncMock()
        conn.fetch.return_value = rows
        conn.fetchrow.return_value = fallback
        result = await _conversation_settings(conn, workflow_id=uuid4(), account_id=uuid4())
        return result, conn

    async def test_approved_locale_overrides_stale_voice_settings(self):
        result, conn = await self.resolve([approved(), approved()])
        self.assertEqual(result["target_locale"], "hi-IN")
        self.assertEqual(result["source_language"], "en-US")
        self.assertTrue(result["localization_locked"])
        conn.fetchrow.assert_not_awaited()

    async def test_language_agnostic(self):
        result, _ = await self.resolve([approved("fr-FR", "en-GB")])
        self.assertEqual(result["target_locale"], "fr-FR")
        self.assertEqual(result["source_language"], "en-GB")

    async def test_mixed_or_partial_approval_fails_closed(self):
        for rows in ([approved(), approved("fr-FR")],
                     [approved(), {"locale":"en-US","metadata_json":{}}]):
            with self.assertRaises(HTTPException) as error:
                await self.resolve(rows)
            self.assertEqual(error.exception.status_code, 409)

    async def test_legacy_same_language(self):
        result, _ = await self.resolve([], {"metadata_json":{}, "voice_locale":"en-US",
                                            "authored_locale":"en-US","default_locale":"en-US"})
        self.assertEqual(result["target_locale"], "en-US")
        self.assertFalse(result["translate"])


class DeployedLanguagePolicyTests(unittest.TestCase):
    def test_english_regional_variants_do_not_require_translation(self):
        from desifaces_shared.v3.english_source_policy import requires_translation
        for target in ("en-US", "en-GB", "en-IN", "EN_au"):
            self.assertFalse(requires_translation("en-US", target))

    def test_cross_language_targets_require_translation(self):
        from desifaces_shared.v3.english_source_policy import requires_translation
        for target in ("hi-IN", "ta-IN", "fr-FR"):
            self.assertTrue(requires_translation("en-GB", target))

    def test_preserve_explicit_r1_source_restriction(self):
        from desifaces_shared.v3.english_source_policy import requires_translation
        with self.assertRaisesRegex(ValueError, "r1_english_source_required"):
            requires_translation("hi-IN", "en-US")
