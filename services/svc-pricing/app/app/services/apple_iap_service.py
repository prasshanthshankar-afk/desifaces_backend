from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from uuid import UUID

from fastapi import HTTPException

from app.config import settings
from app.repo.apple_iap_repo import (
    as_dict_loose,
    apply_subscription_entitlement,
    best_effort_grant_apple_credits,
    fetch_credit_pack_profile,
    fetch_plan_profile,
    find_subscription_user_id,
    record_apple_notification_event,
    resolve_apple_product_mapping,
    revert_user_to_free_entitlement,
    upsert_apple_subscription_row,
    upsert_apple_transaction_audit,
)
from app.services.apple_signed_data import (
    require_authenticated_transaction,
    require_matching_renewal,
    signed_environment,
    verified_apple_payload,
)
from app.services.payments.wallet_fulfillment_service import fulfill_wallet_topup_order
from app.services.entitlements.plan_credit_reconciliation_service import reconcile_included_plan_credits
from app.schemas.apple_iap import (
    AppleCreditsConfirmIn,
    AppleCreditsConfirmOut,
    AppleNotificationIn,
    AppleNotificationOut,
    AppleSubscriptionConfirmIn,
    AppleSubscriptionConfirmOut,
)


def apple_iap_enabled() -> bool:
    raw = str(
        os.getenv("DF_APPLE_IAP_ENABLE")
        or getattr(settings, "DF_APPLE_IAP_ENABLE", False)
        or ""
    ).strip().lower()
    return raw in {"1", "true", "t", "yes", "y", "on"}


def apple_iap_verification_mode() -> str:
    return str(
        os.getenv("DF_APPLE_IAP_VERIFICATION_MODE")
        or getattr(settings, "DF_APPLE_IAP_VERIFICATION_MODE", "decode_only")
        or "decode_only"
    ).strip().lower()


def require_apple_iap_enabled() -> None:
    if not apple_iap_enabled():
        raise HTTPException(status_code=503, detail="apple_iap_disabled")
    signed_environment()  # refuse legacy decode-only / mismatched deployment


def apple_iap_auto_fulfill_topups_enabled() -> bool:
    raw = str(
        os.getenv("DF_APPLE_IAP_AUTO_FULFILL_TOPUPS")
        or getattr(settings, "DF_APPLE_IAP_AUTO_FULFILL_TOPUPS", False)
        or ""
    ).strip().lower()
    return raw in {"1", "true", "t", "yes", "y", "on"}


def normalize_currency(value: Optional[str]) -> str:
    return str(value or getattr(settings, "DF_WALLET_TOPUP_CURRENCY", "USD") or "USD").strip().upper()


def normalize_country_code_value(value: Optional[str]) -> str:
    return str(value or "").strip().upper()


def normalize_apple_environment(value: Optional[str]) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"sandbox", "xcode", "local"}:
        return "Sandbox"
    if raw in {"production", "prod", "live"}:
        return "Production"
    return "Sandbox" if apple_iap_verification_mode() == "decode_only" else "Production"


def as_uuid_or_none(value: Any):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return UUID(raw)
    except Exception:
        return None


def apple_epoch_ms_to_datetime(value: Any) -> Optional[datetime]:
    if value in (None, "", 0, "0"):
        return None
    try:
        ivalue = int(str(value))
    except Exception:
        return None
    if ivalue <= 0:
        return None
    return datetime.fromtimestamp(ivalue / 1000.0, tz=timezone.utc)


def apple_cycle_key(*, interval_code: str, period_start: Optional[datetime], period_end: Optional[datetime]) -> str:
    # Match the canonical native provider period, including accelerated renewals.
    if period_end is None or period_end.tzinfo is None:
        raise HTTPException(422, "apple_verified_subscription_expiry_required")
    return period_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def coerce_transaction_country_code(
    explicit_country_code: Optional[str],
    auth_country_code: Optional[str],
    storefront: Optional[str],
) -> str:
    cc = normalize_country_code_value(explicit_country_code)
    if cc:
        return cc
    cc = normalize_country_code_value(auth_country_code)
    if cc:
        return cc
    storefront_code = str(storefront or "").strip().upper()
    if storefront_code == "IND":
        return "IN"
    return ""



# ISO 3166-1 alpha-3 to alpha-2 mapping; Apple's signed storefront uses alpha-3.
# Kept as data so there is no new dependency or provider call on the payment path.
_APPLE_STOREFRONT_COUNTRIES = dict(pair.split(":") for pair in (
    "ABW:AW AFG:AF AGO:AO AIA:AI ALA:AX ALB:AL AND:AD ARE:AE ARG:AR ARM:AM ASM:AS ATA:AQ ATF:TF ATG:AG "
    "AUS:AU AUT:AT AZE:AZ BDI:BI BEL:BE BEN:BJ BES:BQ BFA:BF BGD:BD BGR:BG BHR:BH BHS:BS BIH:BA BLM:BL "
    "BLR:BY BLZ:BZ BMU:BM BOL:BO BRA:BR BRB:BB BRN:BN BTN:BT BVT:BV BWA:BW CAF:CF CAN:CA CCK:CC CHE:CH "
    "CHL:CL CHN:CN CIV:CI CMR:CM COD:CD COG:CG COK:CK COL:CO COM:KM CPV:CV CRI:CR CUB:CU CUW:CW CXR:CX "
    "CYM:KY CYP:CY CZE:CZ DEU:DE DJI:DJ DMA:DM DNK:DK DOM:DO DZA:DZ ECU:EC EGY:EG ERI:ER ESH:EH ESP:ES "
    "EST:EE ETH:ET FIN:FI FJI:FJ FLK:FK FRA:FR FRO:FO FSM:FM GAB:GA GBR:GB GEO:GE GGY:GG GHA:GH GIB:GI "
    "GIN:GN GLP:GP GMB:GM GNB:GW GNQ:GQ GRC:GR GRD:GD GRL:GL GTM:GT GUF:GF GUM:GU GUY:GY HKG:HK HMD:HM "
    "HND:HN HRV:HR HTI:HT HUN:HU IDN:ID IMN:IM IND:IN IOT:IO IRL:IE IRN:IR IRQ:IQ ISL:IS ISR:IL ITA:IT "
    "JAM:JM JEY:JE JOR:JO JPN:JP KAZ:KZ KEN:KE KGZ:KG KHM:KH KIR:KI KNA:KN KOR:KR KWT:KW LAO:LA LBN:LB "
    "LBR:LR LBY:LY LCA:LC LIE:LI LKA:LK LSO:LS LTU:LT LUX:LU LVA:LV MAC:MO MAF:MF MAR:MA MCO:MC MDA:MD "
    "MDG:MG MDV:MV MEX:MX MHL:MH MKD:MK MLI:ML MLT:MT MMR:MM MNE:ME MNG:MN MNP:MP MOZ:MZ MRT:MR MSR:MS "
    "MTQ:MQ MUS:MU MWI:MW MYS:MY MYT:YT NAM:NA NCL:NC NER:NE NFK:NF NGA:NG NIC:NI NIU:NU NLD:NL NOR:NO "
    "NPL:NP NRU:NR NZL:NZ OMN:OM PAK:PK PAN:PA PCN:PN PER:PE PHL:PH PLW:PW PNG:PG POL:PL PRI:PR PRK:KP "
    "PRT:PT PRY:PY PSE:PS PYF:PF QAT:QA REU:RE ROU:RO RUS:RU RWA:RW SAU:SA SDN:SD SEN:SN SGP:SG SGS:GS "
    "SHN:SH SJM:SJ SLB:SB SLE:SL SLV:SV SMR:SM SOM:SO SPM:PM SRB:RS SSD:SS STP:ST SUR:SR SVK:SK SVN:SI "
    "SWE:SE SWZ:SZ SXM:SX SYC:SC SYR:SY TCA:TC TCD:TD TGO:TG THA:TH TJK:TJ TKL:TK TKM:TM TLS:TL TON:TO "
    "TTO:TT TUN:TN TUR:TR TUV:TV TWN:TW TZA:TZ UGA:UG UKR:UA UMI:UM URY:UY USA:US UZB:UZ VAT:VA VCT:VC "
    "VEN:VE VGB:VG VIR:VI VNM:VN VUT:VU WLF:WF WSM:WS YEM:YE ZAF:ZA ZMB:ZM ZWE:ZW "
).split())


def apple_payment_catalog_context(
    decoded_txn: Dict[str, Any],
    explicit_country_code: Optional[str],
    auth_country_code: Optional[str],
) -> Dict[str, Any]:
    """Call only after Apple signature and transaction ownership checks.

    The signed storefront determines catalog geography. The signed currency
    and price are payment evidence, not entitlement lookup keys. Older
    receipts lacking storefront retain their original USD/INR lookup behavior.
    """
    storefront = str(decoded_txn.get("storefront") or "").strip().upper()
    store_currency = str(decoded_txn.get("currency") or "").strip().upper() or None
    if storefront:
        country_code = _APPLE_STOREFRONT_COUNTRIES.get(storefront)
        if not country_code:
            raise HTTPException(422, "apple_verified_storefront_unsupported")
        catalog_currency = settings.currency_for_country(country_code)
    else:
        country_code = coerce_transaction_country_code(explicit_country_code, auth_country_code, None)
        catalog_currency = store_currency or settings.currency_for_country(auth_country_code)
        if catalog_currency not in {"INR", "USD"}:
            raise HTTPException(422, "apple_verified_storefront_required")

    return {
        "country_code": country_code,
        "catalog_currency": catalog_currency,
        "store_currency": store_currency,
        # Apple's signed price is in milliunits, not cents.
        "store_price_milliunits": decoded_txn.get("price"),
        "allow_us_base_fallback": bool(storefront and country_code != "IN"),
    }


def apple_payment_money_metadata(context: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "catalog_currency": context["catalog_currency"],
        "store_currency": context["store_currency"],
        "store_price_milliunits": context["store_price_milliunits"],
    }


_APPLE_IAP_PLACEHOLDER_ID_VALUES = {
    "",
    "0",
    "null",
    "none",
    "undefined",
    "n/a",
    "na",
}

_APPLE_IAP_PLACEHOLDER_ID_MARKERS = (
    "smoke",
    "placeholder",
    "dummy",
    "fake",
    "test",
)


def _is_placeholder_apple_iap_identifier(value: Optional[str]) -> bool:
    text = str(value or "").strip().lower()
    if text in _APPLE_IAP_PLACEHOLDER_ID_VALUES:
        return True
    return any(marker in text for marker in _APPLE_IAP_PLACEHOLDER_ID_MARKERS)


def _apple_local_storekit_placeholders_enabled(
    *,
    environment: Optional[str],
    verification_mode: Optional[str],
) -> bool:
    """Allow local StoreKit placeholder IDs only when explicitly enabled.

    Production/TestFlight/App Store verification should always provide real
    transactionId/originalTransactionId values. The explicit flag exists only
    for Xcode-local StoreKit smoke testing where Apple may return "0".
    """
    flag = str(
        os.getenv("DF_APPLE_IAP_ALLOW_LOCAL_PLACEHOLDER_IDS")
        or getattr(settings, "DF_APPLE_IAP_ALLOW_LOCAL_PLACEHOLDER_IDS", "")
        or ""
    ).strip().lower()
    if flag not in {"1", "true", "t", "yes", "y", "on"}:
        return False

    env = str(environment or "").strip().lower()
    mode = str(verification_mode or "").strip().lower()
    if mode in {"signed_sandbox", "signed_production"}:
        return False
    return env in {"sandbox", "xcode", "local", "storekit"} or mode in {
        "decode_only",
        "local",
        "storekit",
        "mock",
        "disabled",
    }


def _stable_local_storekit_identifier(
    *,
    prefix: str,
    user_id: UUID,
    apple_product_id: str,
    transaction_id: Optional[str],
    original_transaction_id: Optional[str],
    signed_transaction_info: Optional[str],
) -> str:
    import hashlib

    digest_src = "|".join(
        [
            str(user_id),
            str(apple_product_id or ""),
            str(transaction_id or ""),
            str(original_transaction_id or ""),
            str(signed_transaction_info or ""),
        ]
    )
    return f"{prefix}-" + hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:32]


def _safe_apple_transaction_id(
    *,
    user_id: UUID,
    apple_product_id: str,
    transaction_id: str,
    original_transaction_id: Optional[str],
    environment: Optional[str],
    verification_mode: Optional[str],
    signed_transaction_info: Optional[str],
    id_role: str = "transaction",
) -> str:
    txid = str(transaction_id or "").strip()
    if not _is_placeholder_apple_iap_identifier(txid):
        return txid

    if not _apple_local_storekit_placeholders_enabled(
        environment=environment,
        verification_mode=verification_mode,
    ):
        raise HTTPException(
            status_code=422,
            detail=f"apple_{id_role}_id_placeholder_not_allowed",
        )

    return _stable_local_storekit_identifier(
        prefix="local-storekit-tx",
        user_id=user_id,
        apple_product_id=apple_product_id,
        transaction_id=transaction_id,
        original_transaction_id=original_transaction_id,
        signed_transaction_info=signed_transaction_info,
    )


def _safe_apple_original_transaction_id(
    *,
    user_id: UUID,
    apple_product_id: str,
    transaction_id: Optional[str],
    original_transaction_id: Optional[str],
    environment: Optional[str],
    verification_mode: Optional[str],
    signed_transaction_info: Optional[str],
) -> str:
    original = str(original_transaction_id or "").strip()
    if not _is_placeholder_apple_iap_identifier(original):
        return original

    if not _apple_local_storekit_placeholders_enabled(
        environment=environment,
        verification_mode=verification_mode,
    ):
        raise HTTPException(
            status_code=422,
            detail="apple_original_transaction_id_placeholder_not_allowed",
        )

    return _stable_local_storekit_identifier(
        prefix="local-storekit-sub",
        user_id=user_id,
        apple_product_id=apple_product_id,
        transaction_id=transaction_id,
        original_transaction_id=original_transaction_id,
        signed_transaction_info=signed_transaction_info,
    )

def derive_subscription_state_from_notification(
    notification_type: str,
    subtype: Optional[str],
    decoded_txn: Dict[str, Any],
) -> Dict[str, Any]:
    ntype = str(notification_type or "").strip().upper()
    sub = str(subtype or "").strip().upper()
    if ntype in {"EXPIRED", "REVOKE", "REFUND", "GRACE_PERIOD_EXPIRED"}:
        return {
            "subscription_state": "canceled",
            "entitlement_state": "inactive",
            "cancel_at_period_end": False,
            "revert_to_free": True,
        }
    if ntype == "DID_FAIL_TO_RENEW":
        return {
            "subscription_state": "past_due",
            "entitlement_state": "grace",
            "cancel_at_period_end": False,
            "revert_to_free": False,
        }
    if ntype == "DID_CHANGE_RENEWAL_STATUS" and sub == "AUTO_RENEW_DISABLED":
        return {
            "subscription_state": "active",
            "entitlement_state": "active",
            "cancel_at_period_end": True,
            "revert_to_free": False,
        }
    if ntype in {"SUBSCRIBED", "DID_RENEW", "DID_RECOVER", "RENEWAL_EXTENDED"}:
        return {
            "subscription_state": "active",
            "entitlement_state": "active",
            "cancel_at_period_end": False,
            "revert_to_free": False,
        }
    if str(decoded_txn.get("offerType") or "").strip():
        return {
            "subscription_state": "trialing",
            "entitlement_state": "active",
            "cancel_at_period_end": False,
            "revert_to_free": False,
        }
    return {
        "subscription_state": "active",
        "entitlement_state": "active",
        "cancel_at_period_end": False,
        "revert_to_free": False,
    }


def _raise_from_repo_error(exc: Exception) -> None:
    detail = str(exc)
    if detail in {"apple_transaction_identity_conflict", "apple_subscription_identity_conflict"}:
        raise HTTPException(status_code=409, detail=detail)
    if detail in {
        "apple_iap_tables_missing",
        "apple_iap_mappings_missing",
    }:
        raise HTTPException(status_code=503, detail=detail)
    if detail in {
        "apple_product_not_mapped",
        "apple_plan_profile_missing",
        "apple_credit_pack_missing",
        "invalid_apple_original_transaction_id_for_subscription",
    }:
        raise HTTPException(status_code=422, detail=detail)
    raise exc


async def _find_existing_apple_wallet_order_id(
    conn,
    *,
    user_id: UUID,
    transaction_id: str,
) -> Optional[str]:
    row = await conn.fetchrow(
        '''
        select id
        from public.payment_wallet_orders
        where user_id = $1
          and idempotency_key = $2
        limit 1
        ''',
        user_id,
        f"apple_iap:{transaction_id}",
    )
    return str(row["id"]) if row and row.get("id") else None


async def _guard_apple_subscription_authority(conn, *, user_id: UUID,
        original_transaction_id: str, period_end: Optional[datetime],
        active: bool, allow_reactivation: bool=False) -> bool:
    # Same account-level lock as Google; never overwrite another live provider.
    await conn.execute("select pg_advisory_xact_lock(hashtextextended($1::text,0))", str(user_id))
    conflict = await conn.fetchval("""
        select exists (
          select 1 from public.payment_plan_subscriptions where user_id=$1
            and (gateway_provider is distinct from 'apple_iap'
                 or gateway_subscription_id is distinct from $2)
            and (subscription_state in ('active','trialing','past_due','incomplete','pending')
                 or entitlement_state in ('active','grace'))
        ) or exists (
          select 1 from public.billing_entitlements where user_id=$1
            and plan_code not in ('','free') and (effective_to is null or effective_to>now())
            and coalesce(source,'') not like 'apple_iap%'
        )
    """, user_id, original_transaction_id)
    if conflict:
        raise HTTPException(409,"apple_other_subscription_authority_active")
    current=await conn.fetchrow("""
        select user_id, gateway_provider, current_period_end, entitlement_state,
               metadata_json->>'environment' as environment
        from public.payment_plan_subscriptions where gateway_subscription_id=$1
    """,original_transaction_id)
    if current:
        if current["user_id"] != user_id or current["gateway_provider"] != "apple_iap" or current["environment"] != signed_environment():
            raise HTTPException(409,"apple_subscription_identity_conflict")
        if period_end is None:
            raise HTTPException(422,"apple_verified_subscription_expiry_required")
        if current["current_period_end"] and period_end < current["current_period_end"]:
            return False
        if active and not allow_reactivation and current["entitlement_state"]=="inactive" and current["current_period_end"]==period_end:
            return False
    elif not active:
        # A terminal event for an unknown subscription cannot revoke a wallet.
        return False
    return True


async def _adopt_apple_current_period_lot(conn, *, user_id, plan_code, chain,
        period_end, cycle_key):
    # Preserve already-spent credits when an old month-keyed canonical lot is
    # unequivocally bound to the same signed provider chain and exact period.
    await conn.execute("""
        update public.pricing_credit_lots
        set metadata_json=jsonb_set(metadata_json,'{cycle_key}',to_jsonb($5::text),true),
            updated_at=now()
        where user_id=$1 and bucket_type='included' and source_type='plan_grant'
          and status='active' and plan_code_at_grant=$2
          and metadata_json->>'provider'='apple_iap'
          and metadata_json->>'original_transaction_id'=$3
          and metadata_json->>'current_period_end'=$4
          and metadata_json->>'cycle_key' is distinct from $5
    """,user_id,plan_code,chain,period_end.isoformat(),cycle_key)


async def confirm_subscription_purchase(
    conn,
    *,
    user_id: UUID,
    auth_country_code: Optional[str],
    payload: AppleSubscriptionConfirmIn,
) -> AppleSubscriptionConfirmOut:
    require_apple_iap_enabled()
    verification_mode = apple_iap_verification_mode()
    decoded_txn = await verified_apple_payload(payload.signed_transaction_info, "transaction")
    require_authenticated_transaction(
        decoded_txn, user_id=user_id, product_id=payload.apple_product_id,
        product_type="Auto-Renewable Subscription",
    )
    decoded_renewal = (
        await verified_apple_payload(payload.signed_renewal_info, "renewal")
        if payload.signed_renewal_info else {}
    )
    require_matching_renewal(decoded_txn, decoded_renewal)

    decoded_product_id = str(decoded_txn.get("productId") or "").strip()
    payload_product_id = str(payload.apple_product_id or "").strip()
    if decoded_product_id and payload_product_id and decoded_product_id != payload_product_id:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "apple_product_id_mismatch",
                "payload_product_id": payload_product_id,
                "decoded_product_id": decoded_product_id,
            },
        )

    apple_product_id = decoded_product_id or payload_product_id
    if not apple_product_id:
        raise HTTPException(status_code=422, detail="apple_product_id_missing")

    raw_transaction_id = str(decoded_txn.get("transactionId") or payload.transaction_id or "").strip()
    raw_original_transaction_id = str(decoded_txn.get("originalTransactionId") or payload.original_transaction_id or "").strip()
    if not raw_transaction_id or not raw_original_transaction_id:
        raise HTTPException(status_code=422, detail="apple_subscription_ids_missing")

    app_account_token = as_uuid_or_none(decoded_txn.get("appAccountToken"))
    if app_account_token and app_account_token != user_id:
        raise HTTPException(status_code=403, detail="apple_app_account_token_mismatch")

    payment_context = apple_payment_catalog_context(decoded_txn, payload.country_code, auth_country_code)
    country_code = payment_context["country_code"]
    currency = payment_context["store_currency"] or payment_context["catalog_currency"]
    purchase_date = apple_epoch_ms_to_datetime(decoded_txn.get("purchaseDate"))
    expires_date = apple_epoch_ms_to_datetime(decoded_txn.get("expiresDate"))
    if not expires_date or expires_date <= datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="apple_signed_subscription_expired")
    environment = signed_environment()
    transaction_id = _safe_apple_transaction_id(
        user_id=user_id,
        apple_product_id=apple_product_id,
        transaction_id=raw_transaction_id,
        original_transaction_id=raw_original_transaction_id,
        environment=environment,
        verification_mode=verification_mode,
        signed_transaction_info=payload.signed_transaction_info,
        id_role="transaction",
    )
    original_transaction_id = _safe_apple_original_transaction_id(
        user_id=user_id,
        apple_product_id=apple_product_id,
        transaction_id=transaction_id,
        original_transaction_id=raw_original_transaction_id,
        environment=environment,
        verification_mode=verification_mode,
        signed_transaction_info=payload.signed_transaction_info,
    )
    storefront = str(decoded_txn.get("storefront") or "").strip() or None
    storefront_id = str(decoded_txn.get("storefrontId") or "").strip() or None
    ownership_type = str(decoded_txn.get("inAppOwnershipType") or "").strip() or None
    transaction_reason = str(decoded_txn.get("transactionReason") or "").strip() or None

    try:
        if not await _guard_apple_subscription_authority(conn, user_id=user_id,
            original_transaction_id=original_transaction_id, period_end=expires_date, active=True):
            raise HTTPException(409,"apple_stale_subscription_period")
        mapping = await resolve_apple_product_mapping(
            conn,
            apple_product_id=apple_product_id,
            expected_product_type="subscription",
            currency=payment_context["catalog_currency"],
            country_code=country_code,
            allow_us_base_fallback=payment_context["allow_us_base_fallback"],
        )
        internal_plan_code = str(mapping.get("internal_plan_code") or "").strip()
        if not internal_plan_code:
            raise HTTPException(status_code=422, detail="apple_subscription_plan_mapping_missing")

        plan_profile = await fetch_plan_profile(conn, internal_plan_code=internal_plan_code)
        mapping_md = as_dict_loose(mapping.get("metadata_json"))
        tier_code = str(plan_profile.get("tier_code") or mapping_md.get("tier_code") or "").strip().lower()
        interval_code = str(plan_profile.get("interval_code") or mapping_md.get("billing_interval") or "monthly").strip().lower()
        monthly_grant_credits = int(plan_profile.get("monthly_grant_credits") or 0)

        trial_offer = str(decoded_txn.get("offerType") or "").strip()
        subscription_state = "trialing" if trial_offer else "active"
        entitlement_state = "active"
        cancel_at_period_end = str(decoded_renewal.get("autoRenewStatus") or "").strip() == "0"

        metadata_json = {
            "provider": "apple_iap",
            "apple_product_id": apple_product_id,
            "transaction_id": transaction_id,
            "original_transaction_id": original_transaction_id,
            "verification_mode": verification_mode,
            "environment": environment,
            "country_code": country_code,
            "currency": currency,
            **apple_payment_money_metadata(payment_context),
        }

        await upsert_apple_transaction_audit(
            conn,
            user_id=user_id,
            apple_product_id=apple_product_id,
            product_type="subscription",
            transaction_id=transaction_id,
            original_transaction_id=original_transaction_id,
            app_account_token=app_account_token,
            environment=environment,
            currency=currency,
            country_code=country_code,
            storefront=storefront,
            storefront_id=storefront_id,
            purchase_date=purchase_date,
            expires_date=expires_date,
            ownership_type=ownership_type,
            transaction_reason=transaction_reason,
            raw_signed_transaction=payload.signed_transaction_info,
            raw_signed_renewal=payload.signed_renewal_info,
            raw_decoded_json={"transaction": decoded_txn, "renewal": decoded_renewal},
        )

        await upsert_apple_subscription_row(
            conn,
            user_id=user_id,
            app_account_token=app_account_token,
            original_transaction_id=original_transaction_id,
            apple_product_id=apple_product_id,
            internal_plan_code=internal_plan_code,
            subscription_state=subscription_state,
            entitlement_state=entitlement_state,
            current_period_start=purchase_date,
            current_period_end=expires_date,
            cancel_at_period_end=cancel_at_period_end,
            canceled_at=None,
            trial_start=purchase_date if trial_offer else None,
            trial_end=expires_date if trial_offer else None,
            metadata_json=metadata_json,
        )

        cycle_key = apple_cycle_key(
            interval_code=interval_code,
            period_start=purchase_date,
            period_end=expires_date,
        )
        await _adopt_apple_current_period_lot(conn, user_id=user_id,
            plan_code=internal_plan_code, chain=original_transaction_id,
            period_end=expires_date, cycle_key=cycle_key)
        await apply_subscription_entitlement(
            conn,
            user_id=user_id,
            tier_code=tier_code,
            internal_plan_code=internal_plan_code,
            cycle_key=cycle_key,
            monthly_grant_credits=monthly_grant_credits,
            current_period_start=purchase_date,
            source="apple_iap",
            metadata_json=metadata_json,
        )
        await reconcile_included_plan_credits(
            conn,
            user_id=user_id,
            plan_code=internal_plan_code,
            tier_code=tier_code,
            included_credit_cap=monthly_grant_credits,
            cycle_key=cycle_key,
            current_period_start=purchase_date,
            current_period_end=expires_date,
            source="apple_iap",
            metadata_json=metadata_json,
        )

        return AppleSubscriptionConfirmOut(
            apple_product_id=apple_product_id,
            plan_code=internal_plan_code,
            tier_code=tier_code,
            subscription_state=subscription_state,
            entitlement_state=entitlement_state,
            current_period_start=purchase_date.isoformat() if purchase_date else None,
            current_period_end=expires_date.isoformat() if expires_date else None,
            verification_mode=verification_mode,
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_from_repo_error(exc)


async def confirm_credit_purchase(
    conn,
    *,
    user_id: UUID,
    auth_country_code: Optional[str],
    payload: AppleCreditsConfirmIn,
) -> AppleCreditsConfirmOut:
    require_apple_iap_enabled()
    verification_mode = apple_iap_verification_mode()
    decoded_txn = await verified_apple_payload(payload.signed_transaction_info, "transaction")
    require_authenticated_transaction(
        decoded_txn, user_id=user_id, product_id=payload.apple_product_id,
        product_type="Consumable",
    )

    decoded_product_id = str(decoded_txn.get("productId") or "").strip()
    payload_product_id = str(payload.apple_product_id or "").strip()
    if decoded_product_id and payload_product_id and decoded_product_id != payload_product_id:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "apple_product_id_mismatch",
                "payload_product_id": payload_product_id,
                "decoded_product_id": decoded_product_id,
            },
        )

    apple_product_id = decoded_product_id or payload_product_id
    if not apple_product_id:
        raise HTTPException(status_code=422, detail="apple_product_id_missing")
    raw_transaction_id = str(decoded_txn.get("transactionId") or payload.transaction_id or "").strip()
    if not raw_transaction_id:
        raise HTTPException(status_code=422, detail="apple_transaction_id_missing")

    original_transaction_id = str(decoded_txn.get("originalTransactionId") or payload.original_transaction_id or "").strip() or None
    app_account_token = as_uuid_or_none(decoded_txn.get("appAccountToken"))
    if app_account_token and app_account_token != user_id:
        raise HTTPException(status_code=403, detail="apple_app_account_token_mismatch")

    payment_context = apple_payment_catalog_context(decoded_txn, payload.country_code, auth_country_code)
    country_code = payment_context["country_code"]
    currency = payment_context["store_currency"] or payment_context["catalog_currency"]
    purchase_date = apple_epoch_ms_to_datetime(decoded_txn.get("purchaseDate"))
    environment = signed_environment()
    transaction_id = _safe_apple_transaction_id(
        user_id=user_id,
        apple_product_id=apple_product_id,
        transaction_id=raw_transaction_id,
        original_transaction_id=original_transaction_id,
        environment=environment,
        verification_mode=verification_mode,
        signed_transaction_info=payload.signed_transaction_info,
        id_role="transaction",
    )
    storefront = str(decoded_txn.get("storefront") or "").strip() or None
    storefront_id = str(decoded_txn.get("storefrontId") or "").strip() or None

    try:
        mapping = await resolve_apple_product_mapping(
            conn,
            apple_product_id=apple_product_id,
            expected_product_type="consumable",
            currency=payment_context["catalog_currency"],
            country_code=country_code,
            allow_us_base_fallback=payment_context["allow_us_base_fallback"],
        )
        internal_pack_code = str(mapping.get("internal_pack_code") or "").strip()
        if not internal_pack_code:
            raise HTTPException(status_code=422, detail="apple_consumable_pack_mapping_missing")

        inserted = await upsert_apple_transaction_audit(
            conn,
            user_id=user_id,
            apple_product_id=apple_product_id,
            product_type="consumable",
            transaction_id=transaction_id,
            original_transaction_id=original_transaction_id,
            app_account_token=app_account_token,
            environment=environment,
            currency=currency,
            country_code=country_code,
            storefront=storefront,
            storefront_id=storefront_id,
            purchase_date=purchase_date,
            expires_date=None,
            ownership_type=str(decoded_txn.get("inAppOwnershipType") or "").strip() or None,
            transaction_reason=str(decoded_txn.get("transactionReason") or "").strip() or None,
            raw_signed_transaction=payload.signed_transaction_info,
            raw_signed_renewal=None,
            raw_decoded_json={"transaction": decoded_txn},
        )

        pack_profile = await fetch_credit_pack_profile(conn, internal_pack_code=internal_pack_code)
        grant_result = {"wallet_order_id": None, "granted_credits": int(pack_profile.get("credits") or 0)}

        if inserted:
            grant_result = await best_effort_grant_apple_credits(
                conn,
                user_id=user_id,
                internal_pack_code=internal_pack_code,
                pack_profile=pack_profile,
                transaction_id=transaction_id,
                original_transaction_id=original_transaction_id,
                apple_product_id=apple_product_id,
                currency=currency,
                country_code=country_code,
                storefront=storefront,
                money_metadata=apple_payment_money_metadata(payment_context),
            )
        else:
            existing_wallet_order_id = await _find_existing_apple_wallet_order_id(
                conn,
                user_id=user_id,
                transaction_id=transaction_id,
            )
            if existing_wallet_order_id:
                grant_result["wallet_order_id"] = existing_wallet_order_id

        if not grant_result.get("wallet_order_id"):
            raise HTTPException(status_code=409, detail="apple_wallet_order_reconciliation_required")
        # Canonical rule: Apple, Stripe, and any future gateway only verify payment.
        # Actual wallet credit fulfillment is centralized here and is idempotent.
        if grant_result.get("wallet_order_id"):
            fulfillment_result = await fulfill_wallet_topup_order(
                conn,
                wallet_order_id=UUID(str(grant_result["wallet_order_id"])),
                gateway_provider="apple_iap",
                gateway_checkout_session_id=None,
                source_metadata={
                    "apple_product_id": apple_product_id,
                    "internal_pack_code": internal_pack_code,
                    "transaction_id": transaction_id,
                    "original_transaction_id": original_transaction_id,
                    "country_code": country_code,
                    "storefront": storefront,
                    "environment": environment,
                    "purchase_date": purchase_date.isoformat() if purchase_date else None,
                    **apple_payment_money_metadata(payment_context),
                },
            )
            if (
                not fulfillment_result or fulfillment_result.get("fulfillment_state") != "granted"
                or not fulfillment_result.get("ledger_entry_id")
                or not fulfillment_result.get("credit_lot_id")
            ):
                raise HTTPException(status_code=409, detail="apple_wallet_fulfillment_reconciliation_required")
            if fulfillment_result:
                grant_result["granted_credits"] = int(fulfillment_result.get("credits_to_grant") or grant_result.get("granted_credits") or 0)
                grant_result["fulfillment_state"] = str(fulfillment_result.get("fulfillment_state") or "granted")
                grant_result["ledger_entry_id"] = fulfillment_result.get("ledger_entry_id")
                grant_result["credit_lot_id"] = fulfillment_result.get("credit_lot_id")

        return AppleCreditsConfirmOut(
            apple_product_id=apple_product_id,
            internal_pack_code=internal_pack_code,
            granted_credits=int(grant_result.get("granted_credits") or 0),
            wallet_order_id=grant_result.get("wallet_order_id"),
            verification_mode=verification_mode,
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_from_repo_error(exc)


async def process_notification(
    conn,
    *,
    payload: AppleNotificationIn,
) -> AppleNotificationOut:
    require_apple_iap_enabled()
    verification_mode = apple_iap_verification_mode()
    decoded_notification = await verified_apple_payload(payload.signedPayload, "notification")

    data = as_dict_loose(decoded_notification.get("data"))
    signed_txn = str(data.get("signedTransactionInfo") or "").strip()
    signed_renewal = str(data.get("signedRenewalInfo") or "").strip()
    decoded_txn = await verified_apple_payload(signed_txn, "transaction") if signed_txn else {}
    decoded_renewal = await verified_apple_payload(signed_renewal, "renewal") if signed_renewal else {}
    if decoded_txn:
        require_matching_renewal(decoded_txn, decoded_renewal)

    notification_uuid = str(decoded_notification.get("notificationUUID") or "").strip()
    notification_type = str(decoded_notification.get("notificationType") or "").strip().upper()
    subtype = str(decoded_notification.get("subtype") or "").strip().upper() or None
    environment = signed_environment()
    transaction_id = str(decoded_txn.get("transactionId") or "").strip() or None
    original_transaction_id = str(decoded_txn.get("originalTransactionId") or "").strip() or None
    app_account_token = as_uuid_or_none(decoded_txn.get("appAccountToken"))
    has_placeholder_notification_ids = (
        bool(decoded_txn)
        and (
            _is_placeholder_apple_iap_identifier(transaction_id)
            or _is_placeholder_apple_iap_identifier(original_transaction_id)
        )
    )

    if not notification_uuid:
        raise HTTPException(status_code=422, detail="apple_notification_uuid_missing")

    try:
        inserted = await record_apple_notification_event(
            conn,
            notification_uuid=notification_uuid,
            notification_type=notification_type or "UNKNOWN",
            subtype=subtype,
            environment=environment,
            signed_payload=payload.signedPayload,
            decoded_payload_json={"notification": decoded_notification, "transaction": decoded_txn, "renewal": decoded_renewal},
            transaction_id=transaction_id,
            original_transaction_id=original_transaction_id,
            app_account_token=app_account_token,
        )

        # Non-subscription notifications are audited, not sent to the
        # subscription entitlement writer. Refund review remains a separate
        # wallet policy; a signed consumable notification cannot grant credits.
        if (
            inserted and original_transaction_id and decoded_txn
            and decoded_txn.get("type") == "Auto-Renewable Subscription"
            and not has_placeholder_notification_ids
            and notification_type in {
                "SUBSCRIBED", "DID_RENEW", "EXPIRED", "REVOKE", "REFUND",
                "DID_FAIL_TO_RENEW", "GRACE_PERIOD_EXPIRED",
                "DID_CHANGE_RENEWAL_STATUS", "DID_RECOVER", "RENEWAL_EXTENDED",
                "REFUND_REVERSED",
            }
        ):
            apple_product_id = str(decoded_txn.get("productId") or "").strip()
            payment_context = apple_payment_catalog_context(decoded_txn, None, None)
            transaction_country = payment_context["country_code"]
            currency = payment_context["store_currency"] or payment_context["catalog_currency"]

            mapping = await resolve_apple_product_mapping(
                conn,
                apple_product_id=apple_product_id,
                expected_product_type="subscription",
                currency=payment_context["catalog_currency"],
                country_code=transaction_country,
                allow_us_base_fallback=payment_context["allow_us_base_fallback"],
            )
            internal_plan_code = str(mapping.get("internal_plan_code") or "").strip()
            if internal_plan_code:
                plan_profile = await fetch_plan_profile(conn, internal_plan_code=internal_plan_code)
                mapping_md = as_dict_loose(mapping.get("metadata_json"))
                tier_code = str(plan_profile.get("tier_code") or mapping_md.get("tier_code") or "").strip().lower()
                interval_code = str(plan_profile.get("interval_code") or mapping_md.get("billing_interval") or "monthly").strip().lower()
                monthly_grant_credits = int(plan_profile.get("monthly_grant_credits") or 0)
                purchase_date = apple_epoch_ms_to_datetime(decoded_txn.get("purchaseDate"))
                expires_date = apple_epoch_ms_to_datetime(decoded_txn.get("expiresDate"))
                state = derive_subscription_state_from_notification(notification_type, subtype, decoded_txn)

                existing_user_id = await find_subscription_user_id(
                    conn, original_transaction_id=original_transaction_id,
                    environment=environment,
                )
                if existing_user_id and app_account_token and existing_user_id != app_account_token:
                    raise HTTPException(status_code=409, detail="apple_subscription_identity_conflict")
                # Never take over another provider / environment's binding.
                resolved_user_id = app_account_token or existing_user_id

                if resolved_user_id is not None:
                    active = not bool(state.get("revert_to_free"))
                    if state.get("entitlement_state")=="active" and (expires_date is None or expires_date <= datetime.now(timezone.utc)):
                        return AppleNotificationOut(notification_uuid=notification_uuid,
                            notification_type=notification_type,processing_status="processed",
                            verification_mode=verification_mode)
                    if not await _guard_apple_subscription_authority(conn,user_id=resolved_user_id,
                        original_transaction_id=original_transaction_id,period_end=expires_date,active=active,
                        allow_reactivation=notification_type=="REFUND_REVERSED"):
                        return AppleNotificationOut(notification_uuid=notification_uuid,
                            notification_type=notification_type,processing_status="processed",
                            verification_mode=verification_mode)
                    metadata_json = {
                        "provider": "apple_iap",
                        "apple_product_id": apple_product_id,
                        "transaction_id": transaction_id,
                        "original_transaction_id": original_transaction_id,
                        "notification_uuid": notification_uuid,
                        "notification_type": notification_type,
                        "notification_subtype": subtype,
                        "verification_mode": verification_mode,
                        "environment": environment,
                        "currency": currency,
                        "country_code": transaction_country,
                        **apple_payment_money_metadata(payment_context),
                    }

                    await upsert_apple_subscription_row(
                        conn,
                        user_id=resolved_user_id,
                        app_account_token=app_account_token,
                        original_transaction_id=original_transaction_id,
                        apple_product_id=apple_product_id,
                        internal_plan_code=internal_plan_code,
                        subscription_state=str(state["subscription_state"]),
                        entitlement_state=str(state["entitlement_state"]),
                        current_period_start=purchase_date,
                        current_period_end=expires_date,
                        cancel_at_period_end=bool(state["cancel_at_period_end"]),
                        canceled_at=datetime.now(timezone.utc) if str(state["subscription_state"]) == "canceled" else None,
                        trial_start=purchase_date if str(state["subscription_state"]) == "trialing" else None,
                        trial_end=expires_date if str(state["subscription_state"]) == "trialing" else None,
                        metadata_json=metadata_json,
                    )

                    if bool(state.get("revert_to_free")):
                        # Free credit allocation is not an expired paid cycle.
                        cycle_key = datetime.now(timezone.utc).strftime("%Y-%m")
                        await revert_user_to_free_entitlement(
                            conn,
                            user_id=resolved_user_id,
                            source="apple_iap_notification",
                            metadata_json=metadata_json,
                        )
                        await reconcile_included_plan_credits(
                            conn,
                            user_id=resolved_user_id,
                            plan_code="free",
                            tier_code="free",
                            included_credit_cap=None,
                            cycle_key=cycle_key,
                            current_period_start=None,
                            current_period_end=None,
                            source="apple_iap_notification_revert_to_free",
                            metadata_json=metadata_json,
                        )
                    else:
                        cycle_key = apple_cycle_key(
                            interval_code=interval_code,
                            period_start=purchase_date,
                            period_end=expires_date,
                        )
                        await _adopt_apple_current_period_lot(conn,user_id=resolved_user_id,
                            plan_code=internal_plan_code,chain=original_transaction_id,
                            period_end=expires_date,cycle_key=cycle_key)
                        await apply_subscription_entitlement(
                            conn,
                            user_id=resolved_user_id,
                            tier_code=tier_code,
                            internal_plan_code=internal_plan_code,
                            cycle_key=cycle_key,
                            monthly_grant_credits=monthly_grant_credits,
                            current_period_start=purchase_date,
                            source="apple_iap_notification",
                            metadata_json=metadata_json,
                        )
                        await reconcile_included_plan_credits(
                            conn,
                            user_id=resolved_user_id,
                            plan_code=internal_plan_code,
                            tier_code=tier_code,
                            included_credit_cap=monthly_grant_credits,
                            cycle_key=cycle_key,
                            current_period_start=purchase_date,
                            current_period_end=expires_date,
                            source="apple_iap_notification",
                            metadata_json=metadata_json,
                        )

        return AppleNotificationOut(
            notification_uuid=notification_uuid,
            notification_type=notification_type or None,
            subtype=subtype,
            processing_status="processed",
            verification_mode=verification_mode,
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_from_repo_error(exc)
