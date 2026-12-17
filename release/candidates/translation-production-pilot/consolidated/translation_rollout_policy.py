"""Production rollout policy; default is the frozen DEV HITL contract."""
import os
from uuid import UUID


def translation_review_mode(owner_user_id):
    """Only explicitly configured production nonpilot owners retain legacy TTS.

    Malformed/missing identity or configuration never disables review.
    """
    if os.getenv("DF_RUNTIME_ENV", "").strip().lower() not in {"prod", "production"}:
        return "hitl"
    if (os.getenv("DF_UNIFIED_TRANSLATION_ENGINE_ENABLED", "").strip().lower() != "true"
        or os.getenv("DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED", "").strip().lower() != "true"
        or os.getenv("DF_DEV_PROVIDER_TRANSLATION_ENABLED", "").strip().lower() == "true"):
        return "hitl"
    try:
        owner = UUID(str(owner_user_id))
        pilot = {UUID(x.strip()) for x in
                 os.getenv("DF_PROD_UNIFIED_TRANSLATION_USER_IDS", "").split(",") if x.strip()}
    except (ValueError, TypeError, AttributeError):
        return "hitl"
    if owner.int == 0 or not 1 <= len(pilot) <= 20 or any(x.int == 0 for x in pilot):
        return "hitl"
    return "hitl" if owner in pilot else "legacy"
