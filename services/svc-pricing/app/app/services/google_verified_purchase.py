"""Fail-closed Google API payment trust boundary; explicit environment and account."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from fastapi import HTTPException


def google_verified_environment(*, validate: bool, mode: str) -> str:
    deployment = os.environ.get("DF_GOOGLE_PLAY_IAP_DEPLOYMENT_ENV", "").strip().lower()
    if not validate or mode != "google_api" or deployment not in {"development", "production"}:
        raise HTTPException(503, "google_verified_payment_environment_unconfigured")
    return deployment


def require_purchase_environment(data: dict, *, kind: str, deployment: str) -> str:
    if not isinstance(data, dict) or not data:
        raise HTTPException(422, "google_verified_payload_missing")
    if kind == "subscription":
        marker = data.get("testPurchase")
        if marker is not None and not isinstance(marker, dict):
            raise HTTPException(422, "google_invalid_test_purchase_marker")
        is_test = isinstance(marker, dict)
    elif kind == "consumable":
        marker = data.get("purchaseType")
        if marker is not None and (type(marker) is not int or marker not in (0, 1, 2)):
            raise HTTPException(422, "google_invalid_purchase_type")
        is_test = type(marker) is int and marker == 0
    else:
        raise HTTPException(503, "google_unknown_verification_kind")
    if deployment not in {"development", "production"} or is_test != (deployment == "development"):
        raise HTTPException(422, "google_test_purchase_environment_mismatch")
    return "Sandbox" if is_test else "Production"


def require_purchase_owner(data: dict, *, kind: str, user_id: UUID) -> None:
    source = data.get("externalAccountIdentifiers") if kind == "subscription" else data
    token = source.get("obfuscatedExternalAccountId") if isinstance(source, dict) else None
    try:
        owner = UUID(str(token or ""))
    except (ValueError, TypeError):
        raise HTTPException(403, "google_verified_account_binding_required") from None
    if owner != user_id:
        raise HTTPException(403, "google_verified_account_binding_mismatch")


def require_subscription_product(data: dict, *, expected_product: Optional[str], expected_plan: Optional[str]) -> None:
    items = data.get("lineItems")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise HTTPException(422, "google_verified_subscription_line_required")
    item = items[0]
    sku = item.get("productId")
    offer = item.get("offerDetails")
    plan = offer.get("basePlanId") if isinstance(offer, dict) else None
    if not sku or not plan or (expected_product and sku != expected_product) or (expected_plan and plan != expected_plan):
        raise HTTPException(422, "google_verified_subscription_product_mismatch")
    if data.get("subscriptionState") not in {
        "SUBSCRIPTION_STATE_ACTIVE", "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
        "SUBSCRIPTION_STATE_ON_HOLD", "SUBSCRIPTION_STATE_PAUSED",
        "SUBSCRIPTION_STATE_CANCELED", "SUBSCRIPTION_STATE_EXPIRED",
        "SUBSCRIPTION_STATE_PENDING", "SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED",
    }:
        raise HTTPException(422, "google_verified_subscription_state_required")


def require_consumable_product(data: dict, *, expected_product: str) -> None:
    # The authenticated products.get endpoint is scoped to the requested SKU.
    if data.get("productId") not in (None, expected_product):
        raise HTTPException(422, "google_verified_consumable_product_mismatch")
    if type(data.get("purchaseState")) is not int or data["purchaseState"] != 0:
        raise HTTPException(409, "google_verified_product_not_purchased")
    quantity = data.get("quantity", 1)
    if type(quantity) is not int or quantity != 1:
        raise HTTPException(422, "google_supported_quantity_is_one")


async def require_google_subscription_authority(conn, *, user_id: UUID) -> None:
    """Do not overwrite another provider's live subscription or entitlement."""
    await conn.execute("select pg_advisory_xact_lock(hashtextextended($1::text,0))", str(user_id))
    conflict = await conn.fetchval("""
        select exists (
          select 1 from public.payment_plan_subscriptions
          where user_id=$1 and gateway_provider is distinct from 'google_play'
            and (subscription_state in ('active','trialing','past_due','incomplete','pending')
                 or entitlement_state in ('active','grace'))
        ) or exists (
          select 1 from public.billing_entitlements where user_id=$1
            and plan_code not in ('','free') and (effective_to is null or effective_to>now())
            and coalesce(source,'') not like 'google_play%'
        )
    """, user_id)
    if conflict:
        raise HTTPException(409, "google_other_payment_provider_active")


async def verify_google_pubsub_push(authorization: Optional[str], subscription: Optional[str], has_message: bool) -> None:
    audience = os.environ.get("DF_GOOGLE_PLAY_RTDN_PUSH_AUDIENCE", "").strip()
    email = os.environ.get("DF_GOOGLE_PLAY_RTDN_PUSH_SERVICE_ACCOUNT", "").strip()
    expected_subscription = os.environ.get("DF_GOOGLE_PLAY_RTDN_SUBSCRIPTION", "").strip()
    if not audience or not email or not expected_subscription:
        raise HTTPException(503, "google_rtdn_authentication_unconfigured")
    scheme, _, token = str(authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 16384:
        raise HTTPException(401, "google_rtdn_bearer_required")
    if not has_message or subscription != expected_subscription:
        raise HTTPException(403, "google_rtdn_subscription_mismatch")
    try:
        try:
            from google.oauth2 import id_token
            from google.auth.transport.requests import Request
        except ImportError:
            raise HTTPException(503, "google_rtdn_verifier_unavailable") from None
        claims = await asyncio.to_thread(id_token.verify_oauth2_token, token, Request(), audience)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "google_rtdn_token_rejected") from None
    if claims.get("email") != email or claims.get("email_verified") is not True:
        raise HTTPException(403, "google_rtdn_service_account_mismatch")


async def require_token_owner(conn, *, user_id: UUID, package_name: str,
                              product_id: str, kind: str, token_hash: str,
                              linked_hash: Optional[str] = None) -> None:
    """Serialize token claims across all account and product IDs, even on first use."""
    for token in sorted({token_hash} | ({linked_hash} if linked_hash else set())):
        await conn.execute("select pg_advisory_xact_lock(hashtextextended($1, 23171))", token)
    conflict = await conn.fetchval("""
        select exists (
          select 1 from public.google_play_iap_purchases
          where package_name=$2 and purchase_token_hash=$3
          and (user_id is distinct from $1 or google_product_id is distinct from $4
               or product_type is distinct from $5)
        ) or exists (
          select 1 from public.payment_wallet_orders
          where idempotency_key='google_play:' || $3
          and (user_id is distinct from $1 or gateway_provider is distinct from 'google_play' or $5 <> 'consumable')
        ) or exists (
          select 1 from public.payment_plan_subscriptions
          where gateway_subscription_id=$3
            and (user_id is distinct from $1 or gateway_provider is distinct from 'google_play' or $5 <> 'subscription')
        ) or exists (
          select 1 from public.google_play_iap_purchases
          where package_name=$2 and purchase_token_hash=$6 and user_id is distinct from $1
        ) or exists (
          select 1 from public.payment_plan_subscriptions
          where gateway_subscription_id=$6 and (user_id is distinct from $1 or gateway_provider is distinct from 'google_play')
        )
    """, user_id, package_name, token_hash, product_id, kind, linked_hash)
    if conflict:
        raise HTTPException(409, "google_purchase_token_ownership_conflict")


async def require_current_subscription_token(conn, *, user_id: UUID, token_hash: str,
                                             active: bool) -> None:
    """Avoid applying a stale token to a newer subscription or granting canceled history."""
    other = await conn.fetchval("""
        select exists (select 1 from public.payment_plan_subscriptions
        where user_id=$1 and gateway_provider='google_play'
          and gateway_subscription_id is distinct from $2
          and (entitlement_state in ('active','grace')
               or subscription_state in ('active','trialing','past_due','pending','incomplete')))
    """, user_id, token_hash)
    if other:
        raise HTTPException(409, "google_other_subscription_token_current")
    if not active:
        known = await conn.fetchval("""
            select exists (select 1 from public.payment_plan_subscriptions
              where user_id=$1 and gateway_provider='google_play' and gateway_subscription_id=$2)
        """, user_id, token_hash)
        if not known:
            raise HTTPException(409, "google_inactive_subscription_not_previously_owned")
