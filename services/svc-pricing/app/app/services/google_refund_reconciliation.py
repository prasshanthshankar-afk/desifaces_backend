"""Google-only refund reconciliation. Requires the caller's DB transaction.

A canceled, single-quantity provider purchase may reverse only its own proven
wallet lot. Never debit unrelated lots or manufacture debt for used credits.
A live reservation is a retryable condition, not authority to cancel a job.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException

from app.repo.google_play_iap_repo import as_dict_loose
from app.services.google_verified_purchase import (
    require_purchase_environment, require_purchase_owner, require_token_owner,
)
from app.services.payments.wallet_fulfillment_service import sync_credit_account_from_lots
from app.services.reservations.reservation_service import _ledger_event


def require_canceled_product(data: dict, *, sku: str, order_id: str | None) -> str:
    # The authenticated API is scoped to the exact package, SKU and token.
    if data.get("productId") not in (None, sku):
        raise HTTPException(422, "google_refund_product_mismatch")
    if type(data.get("purchaseState")) is not int or data["purchaseState"] != 1:
        raise HTTPException(409, "google_refund_provider_not_canceled")
    quantity = data.get("quantity", 1)
    if type(quantity) is not int or quantity != 1:
        raise HTTPException(422, "google_refund_quantity_unsupported")
    verified_order = data.get("orderId")
    if not isinstance(verified_order, str) or not verified_order.strip() or (
        order_id is not None and verified_order != order_id
    ):
        raise HTTPException(409, "google_refund_order_mismatch")
    return verified_order


async def lookup_google_refund_purchase(conn, *, package_name: str, token_hash: str,
                                        kind: str) -> dict:
    rows = await conn.fetch("""
        select user_id, google_product_id, order_id, raw_purchase_json
        from public.google_play_iap_purchases
        where package_name=$1 and purchase_token_hash=$2 and product_type=$3
    """, package_name, token_hash, kind)
    if len(rows) != 1:
        raise HTTPException(409, "google_refund_local_purchase_not_unique")
    return dict(rows[0])


async def require_not_reversed(conn, *, package_name: str, sku: str, token_hash: str) -> None:
    # Called only after the normal purchase token lock, before any upsert/grant.
    if await conn.fetchval("""
        select exists (
            select 1 from public.google_play_iap_purchases
            where package_name=$1 and google_product_id=$2 and purchase_token_hash=$3
              and fulfillment_state='reversed'
        ) or exists (
            select 1 from public.payment_wallet_orders
            where gateway_provider='google_play' and idempotency_key='google_play:' || $3
              and (payment_state='refunded' or fulfillment_state='reversed')
        )
    """, package_name, sku, token_hash):
        raise HTTPException(409, "google_purchase_already_reversed")


def _whole_credits(value: Any) -> int:
    n = Decimal(str(value))
    if not n.is_finite() or n < 0 or n != n.to_integral_value():
        raise HTTPException(409, "google_refund_credit_amount_invalid")
    return int(n)


async def reconcile_canceled_google_product(conn, *, package_name: str, sku: str,
                                               token_hash: str, expected_order_id: str | None,
                                               verified: dict, deployment: str,
                                               user_id: UUID) -> dict:
    environment = require_purchase_environment(verified, kind="consumable", deployment=deployment)
    require_purchase_owner(verified, kind="consumable", user_id=user_id)
    order_id = require_canceled_product(verified, sku=sku, order_id=expected_order_id)
    await require_token_owner(conn, user_id=user_id, package_name=package_name,
                              product_id=sku, kind="consumable", token_hash=token_hash)
    purchase = await conn.fetchrow("""
        select id, order_id, fulfillment_state, raw_purchase_json
        from public.google_play_iap_purchases
        where user_id=$1 and package_name=$2 and google_product_id=$3
          and purchase_token_hash=$4 and product_type='consumable'
        for update
    """, user_id, package_name, sku, token_hash)
    if not purchase or purchase["order_id"] != order_id:
        raise HTTPException(409, "google_refund_local_order_mismatch")
    if as_dict_loose(purchase["raw_purchase_json"]).get("purchase_environment") != environment:
        raise HTTPException(409, "google_refund_local_environment_mismatch")
    order = await conn.fetchrow("""
        select id, payment_state, fulfillment_state, credits_to_grant, metadata_json, currency
        from public.payment_wallet_orders
        where user_id=$1 and gateway_provider='google_play' and order_type='topup'
          and idempotency_key=$2
        for update
    """, user_id, "google_play:" + token_hash)
    if not order:
        raise HTTPException(409, "google_refund_wallet_order_missing")
    metadata = as_dict_loose(order["metadata_json"])
    if any(metadata.get(k) != v for k, v in {
        "google_product_id": sku, "order_id": order_id,
        "purchase_token_hash": token_hash, "package_name": package_name,
    }.items()):
        raise HTTPException(409, "google_refund_wallet_binding_mismatch")
    reversal_key = "google_wallet_refund:" + str(order["id"])
    if (purchase["fulfillment_state"], order["payment_state"], order["fulfillment_state"]) == (
        "reversed", "refunded", "reversed"
    ):
        if not await conn.fetchval("""
            select exists(select 1 from public.pricing_credit_ledger_events
              where user_id=$1 and idempotency_key=$2)
        """, user_id, reversal_key):
            raise HTTPException(409, "google_refund_reversal_ledger_missing")
        return {"action": "already_reversed"}
    if (purchase["fulfillment_state"], order["payment_state"], order["fulfillment_state"]) != (
        "granted", "succeeded", "granted"
    ):
        raise HTTPException(409, "google_refund_wallet_state_requires_review")
    # Same account lock used before reservation allocation; lock the exact lot.
    account = await conn.fetchrow("""
        select user_id from public.pricing_credit_accounts where user_id=$1 for update
    """, user_id)
    if not account:
        raise HTTPException(409, "google_refund_credit_account_missing")
    lots = await conn.fetch("""
        select id, granted_amount, remaining_amount, reserved_amount, status, metadata_json
        from public.pricing_credit_lots
        where user_id=$1 and bucket_type='purchased' and source_type='topup'
          and source_ref=$2
        for update
    """, user_id, str(order["id"]))
    if len(lots) != 1:
        raise HTTPException(409, "google_refund_credit_lot_not_unique")
    lot = lots[0]
    lot_meta = as_dict_loose(lot["metadata_json"])
    if lot_meta.get("provider") != "google_play" or lot_meta.get("wallet_order_id") != str(order["id"]):
        raise HTTPException(409, "google_refund_credit_lot_binding_mismatch")
    granted = _whole_credits(lot["granted_amount"])
    remaining = _whole_credits(lot["remaining_amount"])
    reserved = _whole_credits(lot["reserved_amount"])
    if granted != _whole_credits(order["credits_to_grant"]) or granted <= 0 or not 0 <= reserved <= remaining <= granted:
        raise HTTPException(409, "google_refund_credit_lot_inconsistent")
    if reserved:
        # Do not invalidate an in-flight generation or its payment reservation.
        # Non-2xx causes Pub/Sub retry; no database writes have occurred.
        raise HTTPException(409, "google_refund_active_reservation_retry")
    if lot["status"] != "active" and remaining != 0:
        raise HTTPException(409, "google_refund_credit_lot_inactive")
    original_delta = await conn.fetchval("""
        select credits_delta from public.pricing_credit_ledger_events
        where user_id=$1 and idempotency_key=$2
    """, user_id, "wallet_topup_grant:" + str(order["id"]))
    if original_delta != granted:
        raise HTTPException(409, "google_refund_grant_ledger_mismatch")
    if await conn.fetchval("""
        select exists(select 1 from public.pricing_credit_ledger_events
          where user_id=$1 and idempotency_key=$2)
    """, user_id, reversal_key):
        raise HTTPException(409, "google_refund_partial_local_reversal")
    review = {
        "provider": "google_play", "wallet_order_id": str(order["id"]),
        "order_id": order_id, "purchase_token_hash": token_hash,
        "reversed_unspent_credits": remaining, "already_used_credits": granted - remaining,
        "manual_review_required": granted > remaining,
        "credit_lot_id": str(lot["id"]), "purchase_environment": environment,
    }
    await conn.execute("""
        update public.pricing_credit_lots
        set remaining_amount=0, status='expired',
            metadata_json=coalesce(metadata_json,'{}'::jsonb) || $2::jsonb,
            updated_at=now()
        where id=$1
    """, lot["id"], json.dumps({"google_refund_reversal": review}))
    await _ledger_event(conn, user_id=user_id, event_type="google_wallet_refund_reversal",
                        credits_delta=-remaining, idempotency_key=reversal_key,
                        currency=order["currency"], channel="mobile", metadata=review,
                        settlement_mode="credits", service_name="svc-pricing",
                        service_action="google_wallet_refund_reversal")
    await conn.execute("""
        update public.payment_wallet_orders
        set payment_state='refunded', fulfillment_state='reversed', reversed_at=now(),
            metadata_json=coalesce(metadata_json,'{}'::jsonb) || $2::jsonb, updated_at=now()
        where id=$1
    """, order["id"], json.dumps({"google_refund_reversal": review, "fulfillment_status": "reversed"}))
    await conn.execute("""
        update public.google_play_iap_purchases
        set purchase_state='CANCELED', fulfillment_state='reversed',
            raw_purchase_json=coalesce(raw_purchase_json,'{}'::jsonb) || $2::jsonb,
            updated_at=now()
        where id=$1
    """, purchase["id"], json.dumps({"google_refund_reversal": review}))
    await sync_credit_account_from_lots(conn, user_id=user_id)
    return {"action": "reversed", **review}
