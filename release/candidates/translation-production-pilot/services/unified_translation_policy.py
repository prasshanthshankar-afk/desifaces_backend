"""Separate production-pilot authorization from the existing DEV trial.

A production deployment must use production runtime identity, explicit opt-in
and a limited, authenticated cohort. Existing DEV-only provider previews and
Azure host attestation are deliberately unchanged. No public rollout here.
"""
from __future__ import annotations

import os
from uuid import UUID


def runtime_environment() -> str:
    return os.getenv("DF_RUNTIME_ENV", "").strip().lower()


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() == "true"


def production_pilot_owners() -> tuple[UUID, ...]:
    if runtime_environment() not in {"prod", "production"}:
        return ()
    if not _flag("DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED"):
        return ()
    if _flag("DF_DEV_PROVIDER_TRANSLATION_ENABLED"):
        return ()
    try:
        owners = {
            UUID(item.strip())
            for item in os.getenv("DF_PROD_UNIFIED_TRANSLATION_USER_IDS", "").split(",")
            if item.strip()
        }
    except (ValueError, TypeError, AttributeError):
        return ()
    if not owners or len(owners) > 20:
        return ()
    return tuple(sorted(owners))


def unified_engine_enabled() -> bool:
    if not _flag("DF_UNIFIED_TRANSLATION_ENGINE_ENABLED"):
        return False
    if runtime_environment() in {"dev", "development"}:
        return True
    return bool(production_pilot_owners())


def selected_for_unified_translation(user_id: str) -> bool:
    if not unified_engine_enabled():
        return False
    try:
        owner = UUID(str(user_id))
    except (ValueError, TypeError, AttributeError):
        return False
    if runtime_environment() in {"dev", "development"}:
        # Retain the existing VM attestation and DEV cohort validation.
        from app.services.dev_provider_translation import selected_for_dev
        return selected_for_dev(str(owner))
    return owner in production_pilot_owners()

