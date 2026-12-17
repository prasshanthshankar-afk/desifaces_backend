"""Read-only customer context from authenticated service API projections.

Never pass service responses, user-authored titles, identifiers, media URLs,
payment instruments or notification bodies to the language model.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from math import isfinite
import re
from typing import Any


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def _code(value: Any) -> str | None:
    # Machine-generated enum/token fields only, not prose or arbitrary objects.
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,39}", value) else None


def _date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None


def _numeric_fields(raw: Any, fields: tuple[str, ...]) -> dict:
    if not isinstance(raw, dict):
        return {}
    return {key: number for key in fields if (number := _number(raw.get(key))) is not None}


def _library_kind(item: dict) -> str:
    studio = str(item.get("studio") or "").lower()
    kind = str(item.get("asset_class") or "").lower()
    workflow = str(item.get("conversation_kind") or item.get("workflow_kind") or "").lower()
    if kind in {"group_photo", "group_audio", "group_video", "multi_person_face", "multi_person_audio", "multi_person_video"}:
        return kind
    if studio == "fusion":
        studio = "video"
    if workflow == "group_photo_conversation":
        return {"face": "group_photo", "audio": "group_audio", "video": "group_video"}.get(studio, "unknown")
    if workflow == "multi_person_conversation":
        return {"face": "multi_person_face", "audio": "multi_person_audio", "video": "multi_person_video"}.get(studio, "unknown")
    return studio if studio in {"face", "audio", "video"} else "unknown"


def project_library(raw: Any) -> dict:
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return {"available": False}
    items = [item for item in raw["items"][:100] if isinstance(item, dict)]
    total = _number(raw.get("total"))
    partial = raw.get("partial") is True
    return {
        "available": True,
        "reported_total": total if total is not None and total >= 0 else None,
        "partial": partial,
        "returned_count": len(items),
        "returned_counts": dict(Counter(_library_kind(item) for item in items)),
        "recent": [
            {"alias": f"Saved item {i}", "kind": _library_kind(item),
             "created_at": _date(item.get("created_at")),
             "status": _code(item.get("status"))}
            for i, item in enumerate(items[:20], 1)
        ],
    }


def project_spending(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {"available": False}
    credits = _numeric_fields(raw.get("credits"), ("consumed", "refunded", "purchased", "available", "reserved"))
    money = _numeric_fields(raw.get("money"), ("paid", "credit_purchases", "subscriptions", "invoices", "refunds"))
    raw_money = raw.get("money")
    currency = raw_money.get("currency") if isinstance(raw_money, dict) else None
    if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency):
        money["currency"] = currency
    window = raw.get("window") if isinstance(raw.get("window"), dict) else {}
    return {"available": bool(credits or money), "period": _code(raw.get("period")),
            "window": {"start": _date(window.get("start")), "end": _date(window.get("end"))},
            "credits": credits, "money": money}


def project_subscription(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {"available": False}
    allowed = ("plan_code", "current_plan_code", "tier_code", "status", "subscription_state",
               "interval_code", "billing_interval", "entitlement_state")
    values = {key: val for key in allowed if (val := _code(raw.get(key))) is not None}
    for key in ("current_period_start", "current_period_end", "renews_at"):
        if (val := _date(raw.get(key))) is not None:
            values[key] = val
    if isinstance(raw.get("cancel_at_period_end"), bool):
        values["cancel_at_period_end"] = raw["cancel_at_period_end"]
    pending = raw.get("pending_change")
    if isinstance(pending, dict):
        safe_pending = {k: v for k in ("target_plan_code", "change_mode", "status")
                        if (v := _code(pending.get(k))) is not None}
        if (date := _date(pending.get("effective_at"))) is not None:
            safe_pending["effective_at"] = date
        if (credits := _number(pending.get("target_total_credits"))) is not None:
            safe_pending["target_total_credits"] = credits
        values["pending_change"] = safe_pending
    return {"available": bool(values), **values}


def project_notifications(raw: Any) -> dict:
    unread = _number(raw.get("unread_count")) if isinstance(raw, dict) else None
    if unread is None or unread < 0 or int(unread) != unread:
        return {"available": False}
    return {"available": True, "unread_count": unread}


def project_stories(raw: Any) -> dict:
    if not isinstance(raw, list):
        return {"available": False}
    recent = [
        {"alias": f"Recent story {i}",
         **{key: _code(item.get(key)) for key in ("state", "workflow_state", "current_stage", "attention_state")},
         "updated_at": _date(item.get("updated_at"))}
        for i, item in enumerate(raw[:25], 1) if isinstance(item, dict)
    ]
    return {"available": True, "returned_count": len(recent), "recent": recent}


def account_answer(message: str, context: dict) -> str | None:
    """Exact, narrow intents only. Other questions go to the grounded model."""
    text = " ".join(message.lower().strip(" ?.!").split())
    account = context.get("account") or {}
    if re.fullmatch(r"(?:how many unread notifications (?:do i have|are there)|what is my unread notification count)", text):
        data = account.get("notifications") or {}
        if data.get("available"):
            return f"You currently have **{data['unread_count']} unread notifications**."
        return "I cannot retrieve your unread notification count right now."
    if re.fullmatch(r"(?:how many (?:saved items|saved creations|items in saved work) do i have|what is in my saved work|show my saved work)", text):
        data = account.get("library") or {}
        if not data.get("available"):
            return "I cannot retrieve your Saved work right now."
        count = data.get("reported_total")
        if count is not None and not data.get("partial"):
            answer = f"Saved work currently reports **{count} items**."
        else:
            answer = f"I can see **{data['returned_count']} saved items** in the current results; the full total is not confirmed."
        counts = data.get("returned_counts") or {}
        if counts:
            answer += " In the retrieved items: " + ", ".join(
                f"{n} {kind.replace('_', ' ')}" for kind, n in sorted(counts.items())
            ) + "."
        return answer
    if re.fullmatch(r"(?:how much (?:money )?have i (?:spent|paid) this month|how many credits have i (?:used|spent|consumed) this month|what is my spending this month)", text):
        data = account.get("spending") or {}
        credits, money = data.get("credits") or {}, data.get("money") or {}
        if not data.get("available"):
            return "I cannot retrieve your current-month spending summary right now."
        if re.fullmatch(r"how many credits have i (?:used|spent|consumed) this month", text):
            if credits.get("consumed") is None:
                return "The current-month credit consumption total is unavailable."
            return f"You have consumed **{credits['consumed']:,} credits** this month."
        parts = []
        if credits.get("consumed") is not None:
            parts.append(f"**{credits['consumed']} credits consumed**")
        if money.get("paid") is not None and money.get("currency"):
            parts.append(f"**{money['currency']} {money['paid']} in recorded payments**")
        return "For the current month: " + "; ".join(parts) + "." if parts else "The current-month spending totals are unavailable."
    if re.fullmatch(r"(?:show my recent stories|which of my stories need review|what is the status of my most recent story)", text):
        data = account.get("stories") or {}
        if not data.get("available"):
            return "I cannot retrieve your recent stories right now."
        recent = data.get("recent") or []
        if not recent:
            return "The recent-story service returned no stories."
        needs_review = sum(item.get("attention_state") == "awaiting_review" for item in recent)
        latest = recent[0]
        state = latest.get("attention_state") or latest.get("workflow_state") or latest.get("state") or "unknown"
        stage = latest.get("current_stage")
        return (
            f"I can see **{len(recent)} recent stories** (up to 25), of which **{needs_review} need review**. "
            f"The most recent is **{state}**" + (f" at **{stage}**." if stage else ".")
        )
    return None
