from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import asyncpg
import httpx

from .account_context import (project_library, project_notifications, project_spending,
                              project_stories, project_subscription)
from .config import settings
from .historical_cost import HistoricalRequest, HistoricalResolution, resolve_cost, select_saved, valid_uuid
from .privacy import redact_sensitive_text
from .schemas import AssistantContextLocator

logger = logging.getLogger(__name__)

# IDs, customer-authored prose, media references and identity/payment fields stay
# out of model context. The Assistant receives workflow facts, not raw customer data.
_SENSITIVE_KEY_FRAGMENTS = (
    "account_id", "project_id", "story_id", "scene_id", "participant_id", "turn_id",
    "media_id", "url", "uri", "token", "secret", "password", "email", "phone",
    "address", "card", "payment_method", "customer_id", "receipt", "provider_request",
    "dob", "birth", "passport", "license", "ssn", "government_id",
)
_ALLOWED_GENERATION_KEY_FRAGMENTS = (
    "state", "status", "stage", "retry", "error_code", "failure_code", "locale",
    "gender", "voice", "credits", "cost", "amount", "currency", "duration", "progress",
)
_ALLOWED_PRICING_KEY_FRAGMENTS = (
    "plan", "tier", "credits", "cost", "amount", "currency", "price", "unit", "quantity",
    "premium", "discount", "balance", "available", "required", "afford", "reserved",
    "used", "included", "wallet", "promo", "billing", "runway", "estimate", "remaining",
    "studio", "mode", "label", "baseline", "variant", "supported", "unsupported",
    "top_line", "hero_lines", "source_sku",
)


def _safe_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_sensitive_text(value).text[:1000]
    return str(value)[:500]


def _safe_allowlisted_dict(value: Any, *, allowed_fragments: tuple[str, ...], depth: int = 0) -> Any:
    if depth > 4:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            low = key_text.lower()
            if any(fragment in low for fragment in _SENSITIVE_KEY_FRAGMENTS):
                continue
            if not any(fragment in low for fragment in allowed_fragments):
                continue
            result[key_text[:100]] = _safe_allowlisted_dict(
                item,
                allowed_fragments=allowed_fragments,
                depth=depth + 1,
            )
        return result
    if isinstance(value, (list, tuple)):
        return [
            _safe_allowlisted_dict(item, allowed_fragments=allowed_fragments, depth=depth + 1)
            for item in value[:40]
        ]
    return _safe_scalar(value)


def _safe_generation(items: list[dict] | tuple[dict, ...] | None) -> list[dict]:
    safe: list[dict] = []
    for item in list(items or ())[:50]:
        if not isinstance(item, dict):
            continue
        projected = _safe_allowlisted_dict(
            item,
            allowed_fragments=_ALLOWED_GENERATION_KEY_FRAGMENTS,
        )
        if projected:
            safe.append(projected)
    return safe


def _safe_pricing(value: Any) -> dict[str, Any]:
    projected = _safe_allowlisted_dict(value or {}, allowed_fragments=_ALLOWED_PRICING_KEY_FRAGMENTS)
    return projected if isinstance(projected, dict) else {}


def project_safe_story_context(raw: dict[str, Any], locator: AssistantContextLocator) -> dict[str, Any]:
    participant_aliases: dict[str, str] = {}
    participants = []
    for index, item in enumerate(list(raw.get("participant_context") or ())[:20], start=1):
        if not isinstance(item, dict):
            continue
        pid = str(item.get("participant_id") or "")
        alias = f"Participant {index}"
        if pid:
            participant_aliases[pid] = alias
        participants.append({
            "alias": alias,
            "kind": _safe_scalar(item.get("kind")),
            "locale": _safe_scalar(item.get("locale")),
        })

    scenes = []
    for item in list(raw.get("scene_context") or ())[:50]:
        if not isinstance(item, dict):
            continue
        scenes.append({
            "sequence": item.get("sequence"),
            "state": _safe_scalar(item.get("state")),
        })

    dialogue = []
    for item in list(raw.get("dialogue_context") or ())[:100]:
        if not isinstance(item, dict):
            continue
        speaker_id = str(item.get("speaker_participant_id") or "")
        raw_text = item.get("text")
        dialogue.append({
            "sequence": item.get("sequence"),
            "kind": _safe_scalar(item.get("kind")),
            "speaker": participant_aliases.get(
                speaker_id,
                "Narrator" if not speaker_id else "Participant",
            ),
            "locale": _safe_scalar(item.get("locale")),
            "emotion": _safe_scalar(item.get("emotion")),
            "has_text": bool(str(raw_text or "").strip()),
            "text_length": len(str(raw_text or "")) if raw_text is not None else 0,
        })

    return {
        "surface": locator.surface,
        "screen": locator.screen,
        "creation_type": _safe_scalar(raw.get("creation_type")),
        "context_scope": _safe_scalar(raw.get("context_scope")),
        "participants": participants,
        "scenes": scenes,
        "dialogue": dialogue,
        "generation": _safe_generation(raw.get("generation_context")),
        "pricing": _safe_pricing(raw.get("pricing_context")),
        "allowed_actions": [
            str(action)[:100]
            for action in list(raw.get("allowed_assistant_actions") or ())[:30]
        ],
    }


def _safe_live_job(item: dict[str, Any], index: int) -> dict[str, Any]:
    studio = str(item.get("studio") or "generation").strip().lower()[:40]
    people_mode = str(item.get("people_mode") or "single_or_unspecified")[:40]
    if studio in {"longform", "fusion", "video"}:
        kind = "video"
    elif studio in {"tts", "audio", "voice"}:
        kind = "audio"
    elif studio in {"face", "image", "photo"}:
        kind = "face"
    else:
        kind = "generation"
    descriptor = "multi-person " if people_mode == "multi_person" else ""
    return {
        "alias": f"Recent {descriptor}{kind} generation {index}",
        "kind": kind,
        "people_mode": people_mode,
        "status": _safe_scalar(item.get("status")),
        "stage": _safe_scalar(item.get("stage")),
        "failure_code": _safe_scalar(item.get("failure_code")),
        "retryable": bool(item.get("retryable")),
        "progress": _safe_scalar(item.get("progress")),
        "created_at": _safe_scalar(item.get("created_at")),
        "updated_at": _safe_scalar(item.get("updated_at")),
        "final_output_available": bool(item.get("final_output_available")),
    }


def _job_timestamp(item: dict[str, Any]) -> float:
    try:
        stamp = datetime.fromisoformat(str(item.get("updated_at") or item.get("created_at") or "").replace("Z","+00:00"))
        if stamp.tzinfo is None: stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0.0

def canonical_final_jobs(home: dict[str, Any], library: Any) -> list[dict[str, Any]]:
    """Include the same authenticated canonical finals visible in Saved work.

    These are customer-visible final media, not provider segment jobs. The
    media reference remains private and is re-authorized by the billing query.
    Prefer the richer library record to a duplicate dashboard home card.
    """
    raw = library.get("items") if isinstance(library,dict) else None
    items = list(raw or ()) if isinstance(raw,list) else []
    carousel=home.get("video_carousel") if isinstance(home,dict) else None
    items.extend(carousel if isinstance(carousel,list) else [])
    seen=set(); out=[]
    for item in items:
        if not isinstance(item,dict) or item.get("canonical_final") is not True: continue
        media=valid_uuid(item.get("media_asset_id"))
        if not media or media in seen: continue
        if item.get("library_id") != f"v3-final:{media}": continue
        if item.get("display_scope") != "final_outputs" or item.get("output_role") != "final": continue
        state=str(item.get("status") or "").lower()
        if state not in {"ready","completed","succeeded","success"} or not _job_timestamp(item): continue
        reuse=item.get("reuse_payload") if isinstance(item.get("reuse_payload"),dict) else {}
        mode=str(reuse.get("conversation_kind") or item.get("asset_class") or "").lower()
        seen.add(media)
        out.append({
            "source_job_id":valid_uuid(item.get("source_job_id")),
            "source_media_id":media, "studio":"video", "status":state,
            "people_mode":"multi_person" if "multi_person" in mode or "group" in mode else "single_or_unspecified",
            "created_at":item.get("created_at"),"updated_at":item.get("created_at"),
            "final_output_available":True,
        })
    return out

def ordered_live_jobs(studio_jobs, longform_jobs, canonical_finals=()):
    rows=[x for x in [*(canonical_finals or []),*(longform_jobs or []),*(studio_jobs or [])] if isinstance(x,dict)]
    rows.sort(key=_job_timestamp,reverse=True)
    # Preserve the newest record of every media kind even when a burst of
    # other generations fills the usual recent-history window.
    selected=rows[:20]
    kinds={_safe_live_job(x,0)["kind"] for x in selected}
    for row in rows[20:]:
        kind=_safe_live_job(row,0)["kind"]
        if kind not in kinds:
            selected.append(row)
            kinds.add(kind)
    return selected

def project_safe_live_context(
    home: dict[str, Any],
    studio_jobs: list[dict[str, Any]] | None,
    longform_jobs: list[dict[str, Any]] | None,
    locator: AssistantContextLocator,
    *, canonical_finals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project account-wide safe state.

    The current screen is a conversational hint only. It is deliberately not a
    data-access boundary: an authenticated user can ask about credits, pricing,
    Face, Audio or Video state from any surface.
    """
    recent_final_videos: list[dict[str, Any]] = []
    for index, item in enumerate(list(home.get("video_carousel") or ())[:8], start=1):
        if not isinstance(item, dict):
            continue
        recent_final_videos.append({
            "alias": f"Recent final video {index}",
            "kind": "video",
            "status": _safe_scalar(item.get("status") or "ready"),
            "created_at": _safe_scalar(item.get("created_at")),
            "final_output_available": True,
        })

    all_jobs = ordered_live_jobs(studio_jobs,longform_jobs,canonical_finals)
    generation = [
        _safe_live_job(item, index)
        for index, item in enumerate(all_jobs, start=1)
    ]

    return {
        "surface": locator.surface,
        "screen": locator.screen,
        "context_scope": "live_user_application_state",
        "context_policy": "account_wide_screen_is_hint",
        "live_context_available": bool(home or generation),
        "generation_history_available": studio_jobs is not None and longform_jobs is not None,
        "dashboard": {
            "recent_face_count": len(list(home.get("face_carousel") or ())[:50]),
            "recent_final_video_count": len(recent_final_videos),
            "recent_final_videos": recent_final_videos,
        },
        "generation": generation,
        "pricing": {
            "plan": _safe_pricing(home.get("plan")),
            "credits": _safe_pricing(home.get("credits")),
            "summary": _safe_pricing(home.get("pricing_summary")),
            "runway": _safe_pricing(home.get("runway_summary")),
        },
        "allowed_actions": ["check_price"],
    }


class ContextResolver:
    def __init__(self, client: httpx.AsyncClient, pool: asyncpg.Pool) -> None:
        self._client = client
        self._pool = pool

    async def _fetch_dashboard_home(self, *, token: str) -> dict[str, Any]:
        try:
            response = await self._client.get(
                f"{settings.DF_DASHBOARD_BASE_URL}/api/dashboard/home",
                headers={"Authorization": f"Bearer {token}"},
            )
            if response.status_code in {401, 403}:
                response.raise_for_status()
            if response.status_code >= 400:
                return {}
            raw = response.json()
            return raw if isinstance(raw, dict) else {}
        except (httpx.HTTPError, ValueError):
            return {}

    async def _fetch_optional_json(self, url: str, *, token: str, params: dict | None = None) -> Any:
        try:
            response = await self._client.get(url, params=params, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("assistant_optional_context_unavailable error_type=%s", type(exc).__name__)
            return None

    async def _fetch_recent_studio_jobs(self, user_id: UUID) -> list[dict[str, Any]] | None:
        query = r"""
        select
            j->>'id' as source_job_id,
            coalesce(j->>'studio_type', j->>'studio', j->>'service', j->>'job_type', j->>'kind', '') as studio,
            coalesce(j->>'status', j->>'state', '') as status,
            coalesce(j->>'stage', j->>'current_stage', '') as stage,
            coalesce(j->>'failure_code', j->>'error_code', '') as failure_code,
            coalesce(j->>'progress', j->>'progress_percent', '') as progress,
            coalesce(j->>'created_at', '') as created_at,
            coalesce(j->>'updated_at', '') as updated_at,
            case
                when lower(j::text) ~ '(multi[_ -]?person|multiperson|multi[_ -]?face|couple|group)'
                then 'multi_person'
                else 'single_or_unspecified'
            end as people_mode,
            case
                when lower(coalesce(j->>'retryable', 'false')) = 'true' then true
                else false
            end as retryable,
            false as final_output_available
        from (
            select to_jsonb(sj) as j
            from public.studio_jobs sj
            where sj.user_id = $1
              and coalesce(sj.payload_json #>> '{provider_options,billing_context,billing_parent_job_id}', '') = ''
              and coalesce(sj.payload_json #>> '{tags,billing_context,billing_parent_job_id}', '') = ''
              and coalesce(sj.payload_json #>> '{billing_context,billing_parent_job_id}', '') = ''
              and coalesce(sj.payload_json #>> '{pricing,parent_job_id}', '') = ''
            order by coalesce(sj.updated_at, sj.created_at) desc
            limit 30
        ) recent
        """
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(query, user_id)
            return [dict(row) for row in rows]
        except Exception as exc:
            logger.warning("assistant_generation_history_unavailable error_type=%s", type(exc).__name__)
            return None

    async def _fetch_recent_longform_jobs(self, user_id: UUID) -> list[dict[str, Any]] | None:
        query = r"""
        select
            j->>'id' as source_job_id,
            'longform'::text as studio,
            coalesce(j->>'status', j->>'state', j->>'job_status', '') as status,
            coalesce(j->>'stage', j->>'current_stage', j->>'phase', '') as stage,
            coalesce(j->>'failure_code', j->>'error_code', '') as failure_code,
            coalesce(j->>'progress', j->>'progress_percent', '') as progress,
            coalesce(j->>'created_at', '') as created_at,
            coalesce(j->>'updated_at', j->>'completed_at', '') as updated_at,
            case
                when lower(j::text) ~ '(multi[_ -]?person|multiperson|multi[_ -]?face|couple|group)'
                then 'multi_person'
                else 'single_or_unspecified'
            end as people_mode,
            case
                when lower(coalesce(j->>'retryable', 'false')) = 'true' then true
                else false
            end as retryable,
            (
                coalesce(j->>'final_video_url', '') <> ''
                or coalesce(j->>'final_storage_path', '') <> ''
            ) as final_output_available
        from (
            select to_jsonb(lj) as j
            from public.longform_jobs lj
            where lj.user_id = $1
            order by coalesce(lj.updated_at, lj.created_at) desc
            limit 20
        ) recent
        """
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(query, user_id)
            return [dict(row) for row in rows]
        except Exception as exc:
            logger.warning("assistant_generation_history_unavailable error_type=%s", type(exc).__name__)
            return None

    async def _fetch_story_context(
        self,
        locator: AssistantContextLocator,
        *,
        token: str,
    ) -> dict[str, Any]:
        if locator.story_id is None:
            return {}
        url = f"{settings.DF_DIRECTOR_BASE_URL}/api/director/stories/{locator.story_id}/assistant-context"
        params = {}
        if locator.scene_id is not None:
            params["scene_id"] = str(locator.scene_id)
        if locator.participant_id is not None:
            params["participant_id"] = str(locator.participant_id)
        try:
            response = await self._client.get(
                url, params=params, headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.RequestError:
            return {"context_status": "unavailable"}
        if response.status_code == 404:
            return {"context_status": "not_found"}
        if response.status_code in {401, 403}:
            response.raise_for_status()
        if response.status_code >= 400:
            return {"context_status": "unavailable"}
        try:
            raw = response.json()
        except ValueError:
            return {"context_status": "unavailable"}
        if not isinstance(raw, dict):
            return {"context_status": "unavailable"}
        return {"context_status": "available", **project_safe_story_context(raw, locator)}

    async def resolve(
        self,
        locator: AssistantContextLocator,
        *,
        token: str,
        user_id: UUID,
    ) -> dict[str, Any]:
        home_task = self._fetch_dashboard_home(token=token)
        studio_task = self._fetch_recent_studio_jobs(user_id)
        longform_task = self._fetch_recent_longform_jobs(user_id)
        story_task = self._fetch_story_context(locator, token=token)

        optional_sources = (
            (f"{settings.DF_DASHBOARD_BASE_URL}/api/dashboard/library", {"type": "all", "limit": 100, "offset": 0}),
            (f"{settings.DF_PRICING_BASE_URL}/api/pricing/me/spending/summary", {"period": "month"}),
            (f"{settings.DF_PRICING_BASE_URL}/api/payments/subscriptions/current", None),
            (f"{settings.DF_CORE_BASE_URL}/api/notifications/unread-count", None),
            (f"{settings.DF_DIRECTOR_BASE_URL}/api/director/stories/recent", {"limit": 25}),
        )
        home, studio_jobs, longform_jobs, story, library, spending, subscription, notifications, stories = await asyncio.gather(
            home_task, studio_task, longform_task, story_task,
            *(self._fetch_optional_json(url, token=token, params=params) for url, params in optional_sources),
        )
        finals = canonical_final_jobs(home,library)
        live = project_safe_live_context(home, studio_jobs, longform_jobs, locator,canonical_finals=finals)
        # Private references are consumed by AssistantService and removed
        # before constructing model context or returning an API response.
        raw_jobs = ordered_live_jobs(studio_jobs,longform_jobs,finals)
        live["_generation_refs"] = {
            view["alias"]: ref
            for view, raw in zip(live["generation"], raw_jobs)
            if (ref := valid_uuid(raw.get("source_job_id")))
        }
        live["_generation_media_refs"] = {
            view["alias"]: ref
            for view, raw in zip(live["generation"], raw_jobs)
            if (ref := valid_uuid(raw.get("source_media_id")))
        }
        live["account"] = {
            "library": project_library(library),
            "spending": project_spending(spending),
            "subscription": project_subscription(subscription),
            "notifications": project_notifications(notifications),
            "stories": project_stories(stories),
        }

        if not story:
            return live

        # Merge Story-specific state into the account-wide live context. Account
        # pricing and cross-studio status remain available even while the user is
        # inside a Story stage.
        merged = dict(live)
        merged["creation_type"] = story.get("creation_type")
        merged["participants"] = story.get("participants", [])
        merged["scenes"] = story.get("scenes", [])
        merged["dialogue"] = story.get("dialogue", [])
        merged["current_creation_generation"] = story.get("generation", [])
        merged["current_creation_pricing"] = story.get("pricing", {})
        merged["story_context_status"] = story.get("context_status")
        merged["allowed_actions"] = list(dict.fromkeys([
            *list(live.get("allowed_actions") or ()),
            *list(story.get("allowed_actions") or ()),
        ]))[:30]
        merged["live_context_available"] = bool(
            live.get("live_context_available")
            or story.get("participants")
            or story.get("scenes")
            or story.get("generation")
        )
        return merged

    async def historical_cost(self, request: HistoricalRequest, *, token: str,
                              user_id: UUID, account_id: UUID) -> HistoricalResolution:
        if request.needs_clarification:
            return HistoricalResolution("Which saved creation should I check? Please tell me its media type and identify it in Saved work.")
        saved = not bool(request.reference or request.media_reference)
        if saved:
            raw = await self._fetch_optional_json(
                f"{settings.DF_DASHBOARD_BASE_URL}/api/dashboard/library",
                token=token, params={"type": request.kind or "all", "limit": 100, "offset": 0},
            )
            target = select_saved(raw, request)
            if not target:
                return HistoricalResolution("I cannot identify a matching saved creation from your current library, so I cannot confirm its historical billing records.")
        else:
            target = {"kind": request.kind or "generation", "source_job_id": request.reference,
                      "media_id": request.media_reference}
        try:
            async with self._pool.acquire() as conn:
                async with conn.transaction(readonly=True, isolation="repeatable_read"):
                    await conn.execute("set local statement_timeout = '6s'")
                    answer = await resolve_cost(conn, user_id=user_id, account_id=account_id,
                                                target=target, saved=saved, metric=request.metric)
                    return HistoricalResolution(answer, valid_uuid(target.get("source_job_id")),
                                                valid_uuid(target.get("media_id")), target.get("kind"))
        except Exception as exc:
            logger.warning("assistant_historical_cost_unavailable error_type=%s", type(exc).__name__)
            return HistoricalResolution("I identified the creation, but its historical billing records are unavailable right now. I cannot confirm its charge or refund from your account balance or a new price preview.")
