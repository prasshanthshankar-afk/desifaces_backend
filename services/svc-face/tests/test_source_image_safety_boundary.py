"""Offline source-boundary checks: execute extracted worker methods with fake I/O.
These do not certify Azure moderation or the live worker/credit transaction.
"""
import ast
import hashlib
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse
from uuid import uuid4

WORKER = Path(__file__).resolve().parents[1] / "app/app/services/creator_orchestrator.py"
TREE = ast.parse(WORKER.read_text(encoding="utf-8"))
NAMES = {"_prepare_shared_variant_inputs", "_require_moderated_source_file"}
METHODS = [node for node in ast.walk(TREE)
           if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in NAMES]
SCOPE = dict(os=os, hashlib=hashlib, urlparse=urlparse, uuid4=uuid4, Dict=Dict, Any=Any)
exec(compile(ast.Module(body=METHODS, type_ignores=[]), str(WORKER), "exec"), SCOPE)


class FakeWorker:
    _prepare_shared_variant_inputs = SCOPE["_prepare_shared_variant_inputs"]
    _require_moderated_source_file = SCOPE["_require_moderated_source_file"]

    def __init__(self, source, moderation):
        self.source = source
        self.safety_service = types.SimpleNamespace(validate_image=moderation)
        self.validated_urls = []

    async def _resolve_source_image_ref(self, ref):
        return self.source

    @staticmethod
    def _clamp_strength(value, default):
        return default if value is None else value

    @staticmethod
    def _string_or_none(value):
        return value if isinstance(value, str) and value else None

    def _validate_remote_http_url(self, url):
        self.validated_urls.append(url)


class SourceImageBoundaryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.local = tempfile.TemporaryDirectory()
        self.addCleanup(self.local.cleanup)
        self.original = Path(self.local.name) / "sample.png"
        self.bytes = b"synthetic fixture, not a real photo"
        self.original.write_bytes(self.bytes)
        self.request = {"source_image_ref": "reusable-asset"}

    async def test_approved_bytes_and_private_cache(self):
        checker = AsyncMock(return_value=(True, ""))
        worker = FakeWorker(self.original.as_uri(), checker)
        out = await worker._prepare_shared_variant_inputs(self.request, mode="image-to-image")
        self.addCleanup(Path(out["tmp_src_path"]).unlink, missing_ok=True)
        checker.assert_awaited_once_with(self.bytes, filename="sample.png", fail_open=False)
        verified = Path(worker._require_moderated_source_file(out))
        self.assertEqual(verified.read_bytes(), self.bytes)
        self.assertEqual(stat.S_IMODE(verified.stat().st_mode), 0o600)
        self.assertEqual(out["source_safety_sha256"], hashlib.sha256(self.bytes).hexdigest())

    async def test_blocked_image_never_caches(self):
        checker = AsyncMock(return_value=(False, "test policy block"))
        worker = FakeWorker(self.original.as_uri(), checker)
        fixture_uuid = uuid4()
        cache = Path(f"/tmp/df_face_shared_src_{fixture_uuid.hex}.png")
        with patch.dict(SCOPE, {"uuid4": lambda: fixture_uuid}):
            with self.assertRaisesRegex(ValueError, "^unsafe_source_image:"):
                await worker._prepare_shared_variant_inputs(self.request, mode="image-to-image")
        self.assertFalse(cache.exists())
        checker.assert_awaited_once()

    async def test_moderation_unavailable_is_terminal(self):
        checker = AsyncMock(side_effect=RuntimeError("mock provider unavailable"))
        worker = FakeWorker(self.original.as_uri(), checker)
        with self.assertRaisesRegex(ValueError, "^source_image_safety_unavailable:"):
            await worker._prepare_shared_variant_inputs(self.request, mode="image-to-image")
        checker.assert_awaited_once()

    async def test_remote_download_bytes_are_moderated(self):
        class Client:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def get(self, url):
                return types.SimpleNamespace(content=b"remote fixture", raise_for_status=lambda: None)
        fake_httpx = types.SimpleNamespace(AsyncClient=lambda **kwargs: Client())
        checker = AsyncMock(return_value=(True, ""))
        worker = FakeWorker("https://example.invalid/image.png", checker)
        with patch.dict(sys.modules, {"httpx": fake_httpx}):
            out = await worker._prepare_shared_variant_inputs(self.request, mode="image-to-image")
        self.addCleanup(Path(out["tmp_src_path"]).unlink, missing_ok=True)
        checker.assert_awaited_once_with(b"remote fixture", filename="image.png", fail_open=False)
        self.assertEqual(worker.validated_urls, ["https://example.invalid/image.png"])
        self.assertEqual(Path(worker._require_moderated_source_file(out)).read_bytes(), b"remote fixture")

    async def test_tampered_cache_rejected(self):
        checker = AsyncMock(return_value=(True, ""))
        worker = FakeWorker(self.original.as_uri(), checker)
        out = await worker._prepare_shared_variant_inputs(self.request, mode="image-to-image")
        self.addCleanup(Path(out["tmp_src_path"]).unlink, missing_ok=True)
        Path(out["tmp_src_path"]).write_bytes(b"changed fixture")
        with self.assertRaisesRegex(ValueError, "validated source image changed"):
            worker._require_moderated_source_file(out)

    async def test_missing_cache_or_digest_rejected(self):
        worker = FakeWorker(self.original.as_uri(), AsyncMock())
        for payload in ({}, {"tmp_src_path": str(self.original)},
                        {"tmp_src_path": str(self.original) + ".missing", "source_safety_sha256": "test"}):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, "validated source image is missing"):
                    worker._require_moderated_source_file(payload)

    async def test_text_to_image_does_not_incur_image_check(self):
        checker = AsyncMock()
        worker = FakeWorker(self.original.as_uri(), checker)
        self.assertEqual(await worker._prepare_shared_variant_inputs(self.request, mode="text-to-image"), {})
        checker.assert_not_awaited()

    def test_worker_requires_verified_cache_before_provider_and_maps_rejection(self):
        source = WORKER.read_text(encoding="utf-8")
        self.assertNotIn("_download_to_tmp", source)
        process = next(node for node in ast.walk(TREE)
                       if isinstance(node, ast.AsyncFunctionDef) and node.name == "_process_variant")
        body = ast.get_source_segment(source, process)
        self.assertLess(body.index("self._require_moderated_source_file(shared_inputs)"),
                        body.index("router.generate_i2i_bytes"))
        self.assertIn('error_code="SOURCE_IMAGE_SAFETY_UNAVAILABLE" if unavailable else "UNSAFE_SOURCE_IMAGE"', source)
        self.assertIn('release_reason="source_image_safety_unavailable" if unavailable else "unsafe_source_image"', source)


if __name__ == "__main__":
    unittest.main()
