"""Authentication for customer-facing pricing routes.

Core-issued access JWTs are the identity authority. A caller-supplied user ID
can only corroborate that identity. The existing internal reservation bearer
remains scoped to its separate service authorization contract.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from typing import Optional
from uuid import UUID

import jwt
from fastapi import Depends, Header, HTTPException, status

from app.db import ensure_db_pool


@dataclass(frozen=True)
class AuthContext:
    user_id: UUID
    bearer_token: str
    country_code: str


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized")


def _bearer(authorization: Optional[str]) -> str:
    if not authorization:
        raise _unauthorized()
    scheme, sep, value = authorization.partition(" ")
    if not sep or scheme.lower() != "bearer" or not value.strip():
        raise _unauthorized()
    return value.strip()


def verify_customer_identity(token: str, supplied_user_id: Optional[str]) -> UUID:
    # Match the already deployed Core token issuer. Never select the algorithm
    # from the untrusted JWT header and never accept an unsigned fallback.
    key = (os.getenv("JWT_SECRET") or "").strip()
    issuer = os.getenv("JWT_ISSUER", "desifaces").strip()
    audience = os.getenv("JWT_AUDIENCE", "desifaces_clients").strip()
    algorithm = os.getenv("JWT_ALG", "HS256").strip()
    if not key or not issuer or not audience or algorithm != "HS256":
        raise HTTPException(status_code=503, detail="pricing_auth_not_configured")
    if len(token) > 16384:
        raise _unauthorized()
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=["HS256"],
            issuer=issuer,
            audience=audience,
            options={"require": ["sub", "iss", "aud", "iat", "exp"]},
        )
        # Existing Core access JWTs omit a token type; if explicitly supplied,
        # it must designate an access token, never a refresh token.
        if any(claims.get(k) not in (None, "access") for k in ("type", "token_type")):
            raise ValueError("not_access_token")
        uid = UUID(claims["sub"])
    except (jwt.InvalidTokenError, KeyError, TypeError, ValueError, OverflowError):
        raise _unauthorized() from None
    if supplied_user_id:
        try:
            claimed_id = UUID(supplied_user_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid X-User-Id") from None
        if claimed_id != uid:
            raise HTTPException(status_code=403, detail="user_mismatch")
    return uid


async def get_db_pool():
    return await ensure_db_pool()


async def _account_context(uid: UUID, bearer: str, country: Optional[str], pricing_country: Optional[str],
                           *, internal: bool = False) -> AuthContext:
    header_cc = (country or "").strip().upper()
    if header_cc and (len(header_cc) != 2 or not header_cc.isalpha()):
        raise HTTPException(status_code=400, detail="invalid X-Country-Code")
    pricing_cc = (pricing_country or "").strip().upper()
    if pricing_cc and (len(pricing_cc) != 2 or not pricing_cc.isalpha()):
        raise HTTPException(status_code=400, detail="invalid X-Pricing-Country-Code")
    pool = await ensure_db_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT country_code, is_active FROM core.users WHERE id=$1::uuid", uid)
        if not row or (not internal and not row["is_active"]):
            raise _unauthorized()
        cc = str(row["country_code"] or "").strip().upper()
        # Preserve the established canonical country bootstrap, only after
        # authentication. Existing profile geography remains authoritative.
        if not cc and header_cc:
            cc = header_cc
            await conn.execute(
                "UPDATE core.users SET country_code=$2, updated_at=now() WHERE id=$1::uuid AND country_code IS NULL",
                uid, cc,
            )
        if cc and (len(cc) != 2 or not cc.isalpha()):
            raise HTTPException(status_code=500, detail="invalid_canonical_country_code")
    return AuthContext(user_id=uid, bearer_token=bearer, country_code=pricing_cc or cc)


async def get_auth_context(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
    x_country_code: Optional[str] = Header(default="", alias="X-Country-Code"),
    x_pricing_country_code: Optional[str] = Header(default="", alias="X-Pricing-Country-Code"),
) -> AuthContext:
    bearer = _bearer(authorization)
    uid = verify_customer_identity(bearer, x_user_id)
    return await _account_context(uid, bearer, x_country_code, x_pricing_country_code)


async def get_balance_auth_context(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
    x_country_code: Optional[str] = Header(default="", alias="X-Country-Code"),
    x_pricing_country_code: Optional[str] = Header(default="", alias="X-Pricing-Country-Code"),
    x_service_name: Optional[str] = Header(default=None, alias="X-Service-Name"),
) -> AuthContext:
    # The existing pricing-settlement acceptance and trusted worker balance
    # lookup use the service bearer. Preserve only this read-only capability.
    # Reuse the reservation API's exact internal credential/service allowlist.
    bearer = _bearer(authorization)
    from app.api.routes.reservations import _clean_bearer, _require_internal_pricing_caller
    internal_key = _clean_bearer(os.getenv("DF_PRICING_INTERNAL_BEARER") or os.getenv("SVC_TO_SVC_BEARER") or "")
    if internal_key and secrets.compare_digest(bearer.encode("utf-8"), internal_key.encode("utf-8")):
        # Unlike older internal routes, this compatibility scope also requires
        # an explicit service identity, never an inferred "unknown" caller.
        if not x_service_name or not x_service_name.strip():
            raise HTTPException(status_code=403, detail="service_not_allowed")
        caller = _require_internal_pricing_caller(authorization, x_user_id, x_service_name)
        return await _account_context(UUID(caller.user_id), bearer, x_country_code, x_pricing_country_code, internal=True)
    uid = verify_customer_identity(bearer, x_user_id)
    return await _account_context(uid, bearer, x_country_code, x_pricing_country_code)


AuthDep = Depends(get_auth_context)
BalanceAuthDep = Depends(get_balance_auth_context)
PoolDep = Depends(get_db_pool)
