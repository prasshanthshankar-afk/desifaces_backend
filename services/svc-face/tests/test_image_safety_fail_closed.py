"""No-charge regression checks for the actual safety modules with fake remote I/O.

This is not a live classifier accuracy or deployed-service certification.
"""
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT.parent / "shared/python"
SOURCES = ROOT / "app/app/services"


def _module(**attrs):
    return types.SimpleNamespace(**attrs)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# Only provider SDKs and config are stubbed; the actual safety code, image
# decoder and shared SafetyDecision contract execute in this test.
POST = Mock(side_effect=AssertionError("No real provider call permitted"))
sdk = {
    "requests": _module(post=POST),
    "azure": _module(),
    "azure.ai": _module(),
    "azure.ai.contentsafety": _module(ContentSafetyClient=Mock()),
    "azure.ai.contentsafety.models": _module(
        AnalyzeImageOptions=lambda **kwargs: kwargs,
        AnalyzeTextOptions=lambda **kwargs: kwargs,
        ImageData=lambda **kwargs: kwargs,
    ),
    "azure.core": _module(),
    "azure.core.credentials": _module(AzureKeyCredential=Mock()),
    "app.config": _module(settings=_module()),
}
with patch.dict(sys.modules, sdk), patch.object(sys, "path", [str(SHARED), *sys.path]):
    visual = _load("apple_review_visual_policy_test", SOURCES / "product_visual_policy.py")
    sys.modules["app.services.product_visual_policy"] = visual
    safety = _load("apple_review_image_safety_test", SOURCES / "safety_service.py")


def still():
    out = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(out, format="PNG")
    return out.getvalue()


def multi(format):
    out = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(
        out, format=format, save_all=True, append_images=[Image.new("RGB", (64, 64), "black")]
    )
    return out.getvalue()


def categories(**changes):
    scores = {"Hate": 0, "SelfHarm": 0, "Sexual": 0, "Violence": 0}
    scores.update(changes)
    return {"categoriesAnalysis": [{"category": key, "severity": value} for key, value in scores.items()]}


def clean_result(**changes):
    result = {key: False for key in visual._SCHEMA["required"] if key != "reason"}
    result["reason"] = "Synthetic test fixture"
    result.update(changes)
    return result


def response(result=None, *, status="completed", raw=None):
    return _module(
        status_code=200,
        json=lambda: {
            "status": status,
            "output_text": json.dumps(result) if raw is None else raw,
        },
    )


class ImageSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"OPENAI_API_KEY": "mock-only", "DF_PRODUCT_VISUAL_POLICY_ENABLED": "true", "IMAGE_SAFETY_BLOCK_SEVERITY": "3"})
        self.env.start()
        self.addCleanup(self.env.stop)
        POST.reset_mock()
        POST.side_effect = None
        POST.return_value = response(clean_result())
        self.svc = safety.SafetyService()
        self.svc.client = Mock()
        self.svc.client.analyze_image.return_value = categories()
        self.image = still()

    async def check(self, **kwargs):
        return await self.svc.validate_image_decision(self.image, filename="fixture.png", **kwargs)

    async def test_safe_image_passes_both_existing_checks_once(self):
        self.assertTrue((await self.check()).allow)
        self.svc.client.analyze_image.assert_called_once()
        POST.assert_called_once()

    async def test_azure_block_skips_second_provider(self):
        self.svc.client.analyze_image.return_value = categories(Sexual=4)
        self.assertFalse((await self.check()).allow)
        POST.assert_not_called()

    async def test_missing_provider_fails_even_if_legacy_fail_open_requested(self):
        self.svc.client = None
        with self.assertRaises(safety.ImageSafetyUnavailableError):
            await self.check(fail_open=True)
        POST.assert_not_called()

    async def test_provider_error_fails_even_if_legacy_fail_open_requested(self):
        self.svc.client.analyze_image.side_effect = RuntimeError("mock provider error")
        with self.assertRaises(safety.ImageSafetyUnavailableError):
            await self.check(fail_open=True)
        POST.assert_not_called()

    async def test_missing_category_fails(self):
        data = categories()
        data["categoriesAnalysis"].pop()
        self.svc.client.analyze_image.return_value = data
        with self.assertRaises(safety.ImageSafetyUnavailableError):
            await self.check()
        POST.assert_not_called()

    async def test_duplicate_category_fails(self):
        data = categories()
        data["categoriesAnalysis"].append({"category": "Sexual", "severity": 6})
        self.svc.client.analyze_image.return_value = data
        with self.assertRaises(safety.ImageSafetyUnavailableError):
            await self.check()
        POST.assert_not_called()

    async def test_invalid_severity_values_fail(self):
        for value in (None, True, "0", 0.0, -1, 1, 3, 5, 7):
            with self.subTest(value=value):
                self.svc.client.analyze_image.return_value = categories(Sexual=value)
                with self.assertRaises(safety.ImageSafetyUnavailableError):
                    await self.check()
        POST.assert_not_called()

    async def test_sdk_object_shape_and_legacy_shape(self):
        sdk_data = _module(categories_analysis=[_module(**c) for c in categories()["categoriesAnalysis"]])
        self.svc.client.analyze_image.return_value = sdk_data
        self.assertTrue((await self.check()).allow)
        self.svc.client.analyze_image.return_value = _module(**{
            f"{key}_result": _module(severity=0) for key in ("hate", "self_harm", "sexual", "violence")
        })
        self.assertTrue((await self.check()).allow)

    async def test_invalid_still_rejected_before_provider(self):
        self.image = b"not an image"
        with self.assertRaises(safety.UnsupportedImageFormatError):
            await self.check()
        self.svc.client.analyze_image.assert_not_called()
        POST.assert_not_called()

    async def test_multiframe_rejected_before_provider(self):
        for format in ("GIF", "TIFF", "PNG", "WEBP"):
            with self.subTest(format=format):
                self.image = multi(format)
                with self.assertRaises(safety.UnsupportedImageFormatError):
                    await self.check()
        self.svc.client.analyze_image.assert_not_called()
        POST.assert_not_called()

    async def test_disabled_secondary_classifier_is_not_pass(self):
        with patch.dict(os.environ, {"DF_PRODUCT_VISUAL_POLICY_ENABLED": "false"}):
            with self.assertRaises(safety.ImageSafetyUnavailableError):
                await self.check(fail_open=True)
        POST.assert_not_called()

    async def test_secondary_classifier_unavailable_is_not_pass(self):
        POST.side_effect = RuntimeError("mock timeout")
        with self.assertRaises(safety.ImageSafetyUnavailableError):
            await self.check(fail_open=True)

    async def test_empty_secondary_output_fails(self):
        POST.return_value = response({})
        with self.assertRaises(safety.ImageSafetyUnavailableError):
            await self.check()

    async def test_unknown_missing_and_wrong_type_secondary_fields_fail(self):
        missing = clean_result()
        del missing["sexualized_or_intimate_contact"]
        for result in (missing, clean_result(extra=False), clean_result(nudity_or_explicit_sexual="false"),
                       clean_result(sexualized_or_intimate_contact=None), clean_result(reason=1), []):
            with self.subTest(result=result):
                POST.return_value = response(result)
                with self.assertRaises(safety.ImageSafetyUnavailableError):
                    await self.check()

    async def test_incomplete_secondary_response_fails(self):
        POST.return_value = response(clean_result(), status="incomplete")
        with self.assertRaises(safety.ImageSafetyUnavailableError):
            await self.check()

    async def test_duplicate_secondary_field_fails(self):
        raw = json.dumps(clean_result())[:-1] + ', "sexualized_or_intimate_contact": false}'
        POST.return_value = response(raw=raw)
        with self.assertRaises(safety.ImageSafetyUnavailableError):
            await self.check()

    async def test_intimate_contact_is_blocked_by_new_category(self):
        POST.return_value = response(clean_result(sexualized_or_intimate_contact=True))
        decision = await self.check()
        self.assertFalse(decision.allow)
        self.assertEqual(decision.findings[0].category, "sexual")

    async def test_existing_weapons_category_still_blocks(self):
        POST.return_value = response(clean_result(firearm_or_weapon=True))
        self.assertFalse((await self.check()).allow)

    async def test_secondary_warning_cannot_be_upgraded_to_pass(self):
        warning = safety.decision_from_findings([safety.SafetyFinding(
            code="TEST_WARN", status=safety.SafetyStatus.WARN, title="test", reason="uncertain"
        )])
        with patch.object(safety, "evaluate_product_visual_policy", return_value=warning):
            with self.assertRaises(safety.ImageSafetyUnavailableError):
                await self.check()


if __name__ == "__main__":
    unittest.main()
