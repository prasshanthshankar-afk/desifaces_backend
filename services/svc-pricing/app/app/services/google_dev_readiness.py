"""Read-only DEV Play billing preflight. No purchase, acknowledgement or DB writes.

The response proves the selected catalog/mapping and configured verifier can be
reached with existing credentials, not that a device is a license tester, or
that purchase-token verification or settlement has occurred.
"""
from __future__ import annotations

import os
from uuid import UUID

from fastapi import HTTPException

from app.config import settings
from app.repo.google_play_iap_repo import resolve_google_product_mapping
from app.services import google_play_iap_service as play

PACKAGE = "ai.desifaces.app"
CREDIT_PRODUCTS = {f"ai.desifaces.credits.{n}": n for n in (1000, 5000, 15000)}
SUB_PRODUCTS = {
    f"ai.desifaces.{tier}.{term}": (term, f"{tier}_{term}_v1")
    for tier in ("pro", "business") for term in ("monthly", "yearly")
}


def require_dev_certification_user(user_id: UUID) -> None:
    # A separate explicit switch and allowlist. Never infer DEV from headers,
    # URLs or a test account alone. Actual purchase confirmation also verifies
    # Google's test marker, authenticated owner, product and package.
    if (os.getenv("DF_GOOGLE_PLAY_IAP_DEPLOYMENT_ENV", "").strip().lower() != "development"
            or os.getenv("DF_GOOGLE_PLAY_IAP_DEV_CERTIFICATION", "") != "1"):
        raise HTTPException(404, "google_dev_certification_unavailable")
    try:
        allowed = {UUID(value.strip()) for value in os.getenv("DF_GOOGLE_PLAY_IAP_DEV_TEST_USERS", "").split(",") if value.strip()}
    except ValueError:
        raise HTTPException(503, "google_dev_test_allowlist_invalid") from None
    if user_id not in allowed:
        raise HTTPException(403, "google_dev_certification_test_account_required")
    play.require_google_play_iap_enabled()
    if play.configured_package_name() != PACKAGE:
        raise HTTPException(503, "google_dev_package_mismatch")
    if not play.google_play_acknowledge_purchases_enabled():
        raise HTTPException(503, "google_dev_purchase_finalization_disabled")


def _exact_catalog(data: dict, product_id: str, base_plan: str, region: str, currency: str) -> None:
    if data.get("packageName") != PACKAGE or data.get("productId") != product_id:
        raise HTTPException(503, "google_dev_catalog_identity_mismatch")
    if base_plan:
        eligible = [p for p in data.get("basePlans", []) if p.get("basePlanId") == base_plan
                    and p.get("state") == "ACTIVE" and "autoRenewingBasePlanType" in p
                    and any(r.get("regionCode") == region and r.get("newSubscriberAvailability") is True
                            and (r.get("price") or {}).get("currencyCode") == currency
                            for r in p.get("regionalConfigs", []))]
    else:
        eligible = [p for p in data.get("purchaseOptions", []) if p.get("state") == "ACTIVE"
                    and isinstance(p.get("buyOption"), dict) and "rentOption" not in p
                    and any(r.get("regionCode") == region and r.get("availability") == "AVAILABLE"
                            and (r.get("price") or {}).get("currencyCode") == currency
                            for r in p.get("regionalPricingAndAvailabilityConfigs", []))]
    if len(eligible) != 1:
        raise HTTPException(503, "google_dev_catalog_exact_active_option_missing")


async def check_dev_payment_readiness(pool, *, user_id: UUID, country_code: str, product_id: str, base_plan: str = "") -> dict:
    require_dev_certification_user(user_id)
    region = str(country_code or "").strip().upper()
    if region not in {"US", "IN"}:
        raise HTTPException(422, "google_dev_unsupported_test_region")
    currency = settings.currency_for_country(region)
    is_sub = product_id in SUB_PRODUCTS
    if is_sub:
        if base_plan != SUB_PRODUCTS[product_id][0]:
            raise HTTPException(422, "google_dev_base_plan_mismatch")
    elif product_id not in CREDIT_PRODUCTS or base_plan:
        raise HTTPException(422, "google_dev_product_not_canonical")
    # Explicit read-only transaction; the existing resolver's flexible
    # fallback must not pass this exact readiness gate on a wrong base plan.
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            try:
                mapping = await resolve_google_product_mapping(conn, google_product_id=product_id,
                    expected_product_type="subscription" if is_sub else "consumable",
                    currency=currency, country_code=region, base_plan_id=base_plan)
            except LookupError:
                raise HTTPException(503, "google_dev_catalog_mapping_missing") from None
            identity_ok = (mapping.get("google_product_id") == product_id and
                           str(mapping.get("base_plan_id") or "") == base_plan and
                           mapping.get("currency") == currency and
                           mapping.get("country_code") in {region, ""} and mapping.get("is_active") is True)
            if is_sub:
                mapped_ok = mapping.get("internal_plan_code") == SUB_PRODUCTS[product_id][1]
            else:
                mapped_ok = (mapping.get("credits") == CREDIT_PRODUCTS[product_id] and
                             mapping.get("internal_pack_code") == f"PACK_{currency}_{CREDIT_PRODUCTS[product_id]}")
            if not identity_ok or not mapped_ok:
                raise HTTPException(503, "google_dev_catalog_mapping_mismatch")
    # Same authenticated publisher client used by the actual verifier. GET
    # only; no dummy purchase token, no credential creation, no writes.
    collection = "subscriptions" if is_sub else "oneTimeProducts"
    data = await play._google_json_request("GET", f"{play.ANDROID_PUBLISHER_BASE}/applications/{PACKAGE}/{collection}/{product_id}")
    _exact_catalog(data, product_id, base_plan, region, currency)
    return {"ok": True, "scope": "dev_catalog_and_verifier_preflight", "environment": "development",
            "package_name": PACKAGE, "google_product_id": product_id, "base_plan_id": base_plan,
            "country_code": region, "currency": currency, "verification_mode": "google_api",
            "test_purchase_only": True, "settlement_verified": False}
