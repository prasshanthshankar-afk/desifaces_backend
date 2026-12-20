"""Apple-only trust boundary. No receipt may affect billing until verified.

Server deployment and receipt environment are deliberately separate from
client-provided fields. Missing/legacy configuration fails closed.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict
from uuid import UUID

from fastapi import HTTPException

_BUNDLE = "ai.desifaces.app"
_APP_ID = 6770987492
_ROOT_FILES = ("AppleRoot.cer", "AppleRootG2.cer", "AppleRootG3.cer")
_LOCAL = threading.local()
_METHODS = {
    "transaction": "verify_and_decode_transaction",
    "renewal": "verify_and_decode_renewal_info",
    "notification": "verify_and_decode_notification",
}


def signed_environment() -> str:
    deployment = os.environ.get("DF_APPLE_IAP_DEPLOYMENT_ENV", "").strip().lower()
    mode = os.environ.get("DF_APPLE_IAP_VERIFICATION_MODE", "").strip().lower()
    if (deployment, mode) == ("development", "signed_sandbox"):
        return "Sandbox"
    if (deployment, mode) == ("production", "signed_production"):
        return "Production"
    raise HTTPException(status_code=503, detail="apple_signed_verification_unconfigured")


def _get_verifier(environment: str):
    # Deferred import: Stripe, Android, and disabled Apple routes do not need
    # the SDK to load or contact Apple.
    from appstoreserverlibrary.models.Environment import Environment
    from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier

    location = os.environ.get("DF_APPLE_IAP_ROOT_CERT_DIR", "")
    root_dir = Path(location)
    if not location or not root_dir.is_absolute() or not root_dir.is_dir():
        raise HTTPException(status_code=503, detail="apple_root_certificates_unconfigured")
    roots = tuple((root_dir / name).read_bytes() for name in _ROOT_FILES)
    if not all(roots):
        raise HTTPException(status_code=503, detail="apple_root_certificates_unconfigured")
    # Keep each worker thread's official SDK cache independent.
    key = (environment, roots)
    if getattr(_LOCAL, "key", None) != key:
        env = Environment.SANDBOX if environment == "Sandbox" else Environment.PRODUCTION
        _LOCAL.verifier = SignedDataVerifier(
            list(roots), True, env, _BUNDLE,
            None if environment == "Sandbox" else _APP_ID,
        )
        _LOCAL.key = key
    return _LOCAL.verifier


def _verified_payload(token: str, kind: str, environment: str) -> Dict[str, Any]:
    if not isinstance(token, str) or len(token) > 131072:
        raise HTTPException(status_code=422, detail="apple_invalid_signed_payload")
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        raise HTTPException(status_code=422, detail="apple_invalid_signed_payload")
    method = _METHODS.get(kind)
    if method is None:
        raise HTTPException(status_code=503, detail="apple_verifier_invalid_kind")
    try:
        from appstoreserverlibrary.signed_data_verifier import VerificationException, VerificationStatus
        verifier = _get_verifier(environment)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="apple_signed_verifier_unavailable") from None
    try:
        # The SDK validates the signature, Apple trust chain, certificate
        # revocation, and the applicable app / environment fields first.
        getattr(verifier, method)(token)
    except VerificationException as exc:
        if exc.status == VerificationStatus.RETRYABLE_VERIFICATION_FAILURE:
            raise HTTPException(status_code=503, detail="apple_verification_retry_required") from None
        raise HTTPException(status_code=422, detail="apple_signed_verification_failed") from None
    except Exception:
        raise HTTPException(status_code=503, detail="apple_signed_verifier_unavailable") from None
    # Decode the exact bytes just verified, preserving the existing JSON
    # schema and the Apple provider's signed fields for the accounting layer.
    try:
        body = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.b64decode(body, altchars=b"-_", validate=True))
        if not isinstance(payload, dict) or not payload:
            raise ValueError("empty payload")
        return payload
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="apple_invalid_signed_payload") from None


async def verified_apple_payload(token: str, kind: str) -> Dict[str, Any]:
    # OCSP/network checks are blocking, so never perform them on the ASGI loop.
    return await asyncio.to_thread(_verified_payload, token, kind, signed_environment())


def require_authenticated_transaction(
    txn: Dict[str, Any], *, user_id: UUID, product_id: str, product_type: str,
) -> None:
    try:
        account = UUID(str(txn.get("appAccountToken") or ""))
    except (ValueError, TypeError):
        raise HTTPException(status_code=403, detail="apple_signed_account_binding_required") from None
    if account != user_id:
        raise HTTPException(status_code=403, detail="apple_app_account_token_mismatch")
    if txn.get("productId") != product_id or txn.get("type") != product_type:
        raise HTTPException(status_code=422, detail="apple_signed_product_mismatch")
    if txn.get("environment") != signed_environment() or txn.get("bundleId") != _BUNDLE:
        raise HTTPException(status_code=422, detail="apple_signed_environment_or_bundle_mismatch")
    if not txn.get("transactionId") or not txn.get("originalTransactionId"):
        raise HTTPException(status_code=422, detail="apple_signed_transaction_ids_required")
    if txn.get("revocationDate") is not None:
        raise HTTPException(status_code=422, detail="apple_signed_transaction_revoked")
    if product_type == "Consumable" and txn.get("quantity") != 1:
        raise HTTPException(status_code=422, detail="apple_supported_quantity_is_one")


def require_matching_renewal(txn: Dict[str, Any], renewal: Dict[str, Any]) -> None:
    if renewal and (
        not txn or not txn.get("originalTransactionId")
        or renewal.get("originalTransactionId") != txn.get("originalTransactionId")
        or renewal.get("environment") != signed_environment()
    ):
        raise HTTPException(status_code=422, detail="apple_signed_renewal_mismatch")
