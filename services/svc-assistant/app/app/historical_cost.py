"""Read-only historical credit settlement, separate from forward price previews.

Only server-selected, authenticated library/job references are correlated. All
billing identifiers remain internal; the answer contains aggregate credit facts.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from uuid import UUID
from typing import Any

_PRICE = re.compile(r"\b(?:price|pricing|cost|costed|charged|charge|spent|consumed|deducted|paid|used)\b")
_REFUND = re.compile(r"\b(?:refund(?:s|ed)?|credit(?:s)? (?:back|returned)|returned credits)\b")
_REFERENCE = re.compile(r"\b(?:it|that (?:generation|creation|video|image|face|photo|audio|voice|one)|this (?:generation|creation|video|image|face|photo|audio|voice|one))\b")
_PAST = re.compile(r"\b(?:previous|prior|last|latest|most recent|completed|finished|generated|already|did|was|were|have i|my recent|my video|my generation)\b")
_FUTURE = re.compile(r"\b(?:new|next|future|will|would|estimate|preview|if i|again|regenerate|can i|going to)\b")
_GENERATION = re.compile(r"\b(?:generation|video|image|face|photo|voice|audio|tts|creation|saved work|saved item|story)\b")
_BARE = re.compile(r"^(?:check (?:the )?price|check actual charge|price|cost|how much(?: did (?:it|that) cost)?|what (?:did (?:it|that) cost|was the price)|how many credits(?: (?:did it use|were charged))?)$")
_STATUS = re.compile(r"\b(?:status|progress|ready|succeeded|completed|failed|generation)\b")
_COMMITTED = {"committed", "finalized", "charged", "completed", "invoiced"}
_RELEASED = {"released", "expired", "cancelled", "canceled"}

@dataclass(frozen=True)
class HistoricalRequest:
    kind: str | None = None
    reference: str | None = None
    multi: str | None = None
    needs_clarification: bool = False
    metric: str = "charge"
    media_reference: str | None = None

@dataclass(frozen=True)
class HistoricalResolution:
    answer: str
    reference: str | None = None
    media_reference: str | None = None
    kind: str | None = None

def _kind(text: str) -> str | None:
    if re.search(r"\b(?:video|videos|fusion)\b", text): return "video"
    if re.search(r"\b(?:voice|voices|audio|tts)\b", text): return "audio"
    if re.search(r"\b(?:face|faces|photo|photos|image|images)\b", text): return "face"
    return None

def valid_uuid(value: Any) -> str | None:
    try: return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError): return None

def _tracked_request(history: list[dict], *, metric: str, allow_latest: bool) -> HistoricalRequest | None:
    # Only assistant-owned session fields may identify a prior generation.
    # Skip account-only followups and bare action labels, but stop at a new,
    # untracked generation reference rather than silently reusing an older one.
    for row in reversed(history):
        if not isinstance(row, dict): continue
        content = str(row.get("content") or "").lower()
        if row.get("role") == "assistant":
            ref = valid_uuid(row.get("generation_ref"))
            media = valid_uuid(row.get("generation_media_ref"))
            kind = row.get("generation_kind")
            kind = kind if kind in {"video","audio","face"} else _kind(content)
            if (ref or media):
                return HistoricalRequest(kind=kind, reference=ref, metric=metric, media_reference=media)
        elif row.get("role") == "user":
            if _BARE.fullmatch(content.strip(" ?.!")) or _REFERENCE.search(content) and (_REFUND.search(content) or _PRICE.search(content)):
                continue
            if _GENERATION.search(content) and (_PAST.search(content) or _STATUS.search(content)):
                return HistoricalRequest(kind=_kind(content), metric=metric) if allow_latest else None
            # Other account-only questions may interrupt the discussion but
            # must not become an implicit generation target.
            if re.search(r"\b(?:credits?|balance|plan|subscription|spending|notification)\b", content) and not _GENERATION.search(content):
                continue
            break
    return None

def historical_request(message: str, history: list[dict]) -> HistoricalRequest | None:
    text = " ".join(message.lower().strip(" ?.!,").split())
    if _FUTURE.search(text): return None
    if re.search(r"\b(?:this month|last month|today|yesterday|this week|last week|total spending|all my)\b", text):
        # A period summary is not evidence for a specific creation. Explicit
        # job + period questions require clarification, not aggregate inference.
        if _REFUND.search(text) and (_REFERENCE.search(text) or _GENERATION.search(text)):
            return HistoricalRequest(needs_clarification=True, metric="refund")
        return None
    metric = "refund" if _REFUND.search(text) else "charge"
    bare = bool(_BARE.fullmatch(text))
    refers_to_prior = bool(_REFERENCE.search(text))
    latest_explicit = bool(re.search(r"\b(?:previous|prior|last|latest|most recent)\b",text))
    if bare or (refers_to_prior and not latest_explicit and (_REFUND.search(text) or _PRICE.search(text) or re.search(r"\b(?:how much|how many credits)\b",text))):
        request = _tracked_request(history,metric=metric,allow_latest=bare and not refers_to_prior)
        if request is not None:
            return request
        return HistoricalRequest(needs_clarification=True,metric=metric) if refers_to_prior else None
    if metric=="refund" and not _GENERATION.search(text):
        # A short "any refunds?" may refer to the preceding generation only
        # if a precise target was retained, never to arbitrary monthly totals.
        if re.fullmatch(r"(?:any refunds?|were there any refunds?|was i refunded|did i get (?:a refund|credits back)|how much was refunded)",text):
            return _tracked_request(history,metric=metric,allow_latest=False)
        return None
    if not (_GENERATION.search(text) and (_PAST.search(text) or metric=="refund") and (_PRICE.search(text) or metric=="refund" or re.search(r"\b(?:how many credits|how much)\b", text))):
        return None
    if re.search(r"\b(?:second|third|fourth|before that|number \d+|on \d{1,2}|\d{4}-\d{2}-\d{2})\b", text) or re.search(r'["“”]', text):
        return HistoricalRequest(needs_clarification=True,metric=metric)
    multi = "group" if re.search(r"\bgroup[- ]photo\b", text) else "multi" if re.search(r"\bmulti[- ]person\b", text) else None
    return HistoricalRequest(kind=_kind(text),multi=multi,metric=metric)

def select_saved(raw: Any, request: HistoricalRequest) -> dict | None:
    if not isinstance(raw, dict) or raw.get("partial") is True or not isinstance(raw.get("items"), list):
        return None
    for item in raw["items"]:
        if not isinstance(item, dict): continue
        kind = str(item.get("studio") or "").lower()
        if kind == "fusion": kind = "video"
        if request.kind and kind != request.kind: continue
        reuse = item.get("reuse_payload") if isinstance(item.get("reuse_payload"), dict) else {}
        group = str(reuse.get("conversation_kind") or item.get("asset_class") or "").lower()
        if request.multi == "group" and "group" not in group: continue
        if request.multi == "multi" and "multi_person" not in group: continue
        if kind not in {"video","audio","face"}: continue
        # Never expose titles/URLs/customer prose to the model or answer.
        return {"kind": kind, "source_job_id": valid_uuid(item.get("source_job_id")),
                "media_id": valid_uuid(item.get("media_asset_id")),
                "created_at": item.get("created_at")}
    return None

def _date(value: Any) -> str:
    try:
        d = datetime.fromisoformat(str(value).replace("Z","+00:00"))
        if d.tzinfo: d = d.astimezone(timezone.utc)
        return d.strftime("%b %d, %Y")
    except (TypeError, ValueError): return ""

# All stage ownership comes from canonical workflows, not from chat input.
# A story-final media ID expands only to its own video/final stages, never to
# another story or to unrelated Face/Audio charges.
STAGE_HITS_SQL = """
select distinct w.workflow_id, s.stage_run_id, s.stage_type,
       ($3::uuid is not null and (w.final_media_id=$3 or s.stage_type='story_final')) as is_final
from public.v3_studio_workflows w
join public.v3_studio_stage_runs s on s.workflow_id=w.workflow_id
where w.owner_user_id=$1 and w.account_id=$2 and (
    ($3::uuid is not null and (
      w.final_media_id=$3 and s.stage_type in ('fusion','story_final')
      or exists (select 1 from public.v3_studio_stage_outputs o
          where o.stage_run_id=s.stage_run_id and o.media_id=$3)
      or exists (select 1 from public.v3_studio_stage_attempts a
          where a.stage_run_id=s.stage_run_id and a.media_id=$3)))
    or ($4::uuid is not null and (
      s.generation_job_id=$4 or s.generation_request_id=$4 or s.stage_run_id=$4
      or exists (select 1 from public.v3_studio_stage_attempts a
         where a.stage_run_id=s.stage_run_id and (a.provider_job_ref=($4::uuid)::text
          or a.generation_job_id=$4 or a.generation_id=$4))))
)
limit 101
"""
STAGE_REFS_SQL = """
select s.stage_run_id, s.stage_type, s.state,
       s.generation_job_id, s.generation_request_id,
       a.attempt_id, a.generation_id, a.generation_job_id as attempt_job_id,
       a.provider_job_ref, a.pricing_quote_id
from public.v3_studio_stage_runs s
join public.v3_studio_workflows w on w.workflow_id=s.workflow_id
left join public.v3_studio_stage_attempts a on a.stage_run_id=s.stage_run_id
where w.owner_user_id=$1 and w.account_id=$2 and w.workflow_id=$3
and (case when $4::boolean then s.stage_type in ('fusion','story_final')
          else s.stage_run_id=any($5::uuid[]) end)
limit 501
"""
DIRECT_JOB_SQL = """
select j->>'id' as source_job_id,
       coalesce(j->>'studio_type',j->>'studio',j->>'job_type','video') as studio,
       j->>'created_at' as created_at,
       coalesce(j #>> '{payload_json,pricing,reservation_id}',
                j #>> '{meta_json,pricing,reservation_id}',
                j #>> '{tags,pricing,reservation_id}',
                j->>'reservation_id') as reservation_id,
       coalesce(j #>> '{payload_json,pricing,quote_id}',
                j #>> '{meta_json,pricing,quote_id}',
                j #>> '{tags,pricing,quote_id}') as quote_id
from (
    select to_jsonb(s) as j from public.studio_jobs s where s.user_id=$1 and s.id=$2
    union all
    select to_jsonb(l) || '{"studio_type":"video"}'::jsonb as j
      from public.longform_jobs l where l.user_id=$1 and l.id=$2
) owned
"""
# Match exact refs (including documented service prefixes), never timestamp,
# fuzzy string, current balance, estimated credits or a raw user-supplied ID.
RESERVATIONS_SQL = """
select r.id, r.status, r.reserved_credits,
       coalesce(r.quote_json->>'final_charged_credits',
                r.quote_json #>> '{finalize,final_charged_credits}') as final_credits,
       (select count(*) from public.pricing_credit_ledger_events l
        where l.user_id=r.user_id
          and (to_jsonb(l)->>'billing_account_id' is null or to_jsonb(l)->>'billing_account_id'=$2::text)
          and coalesce(to_jsonb(l)->>'reservation_id', l.metadata_json->>'reservation_id')=r.id::text
          and l.event_type='consume' and l.credits_delta<=0) as consume_count,
       (select coalesce(sum(-l.credits_delta),0) from public.pricing_credit_ledger_events l
        where l.user_id=r.user_id
          and (to_jsonb(l)->>'billing_account_id' is null or to_jsonb(l)->>'billing_account_id'=$2::text)
          and coalesce(to_jsonb(l)->>'reservation_id', l.metadata_json->>'reservation_id')=r.id::text
          and l.event_type='consume' and l.credits_delta<=0) as consumed,
       (select coalesce(sum(l.credits_delta),0) from public.pricing_credit_ledger_events l
        where l.user_id=r.user_id
          and (to_jsonb(l)->>'billing_account_id' is null or to_jsonb(l)->>'billing_account_id'=$2::text)
          and coalesce(to_jsonb(l)->>'reservation_id', l.metadata_json->>'reservation_id')=r.id::text
          and l.event_type='refund' and l.credits_delta>0) as refunded
from public.pricing_credit_reservations r
where r.user_id=$1
  and (to_jsonb(r)->>'billing_account_id' is null or to_jsonb(r)->>'billing_account_id'=$2::text)
  and (r.job_ref=any($3::text[]) or r.quote_json->>'quote_id'=any($4::text[])
       or r.id=any($5::uuid[]))
limit 501
"""

def _int(value: Any) -> int | None:
    if isinstance(value, bool): return None
    try:
        n = int(value)
        return n if n >= 0 and str(value).strip() == str(n) else None
    except (TypeError, ValueError, OverflowError): return None

def _prefix_refs(values: set[str]) -> list[str]:
    prefixes = ("", "svc-face:", "svc-audio:", "svc-fusion:",
                "svc-fusion-extension:", "svc-fusion-extension:v3-scene:")
    return sorted({p + v for v in values for p in prefixes})

def _quote(value: Any) -> str | None:
    return str(value) if isinstance(value,(str,UUID)) and re.fullmatch(r"[A-Za-z0-9:_-]{1,160}",str(value)) else None

async def _reservations(conn, user_id, account_id, refs, quotes=(), reservation_ids=()):
    if not refs and not quotes and not reservation_ids: return []
    rows = await conn.fetch(RESERVATIONS_SQL, user_id, str(account_id), _prefix_refs(set(refs)),
                            list(quotes), [UUID(i) for i in reservation_ids], timeout=6)
    if len(rows)>500: raise ValueError("billing correlation limit")
    return rows

def summarize(rows: list[dict], *, incomplete=False) -> dict:
    result = {"charged":0, "refunded":0, "reserved":0, "released":0, "committed":0,
              "incomplete":incomplete, "found":bool(rows)}
    seen = set()
    for row in rows:
        key = str(row["id"])
        if key in seen: continue
        seen.add(key)
        status = str(row.get("status") or "").lower()
        count = _int(row.get("consume_count"))
        consumed = _int(row.get("consumed"))
        refunded = _int(row.get("refunded"))
        final = _int(row.get("final_credits"))
        if count is None or consumed is None or refunded is None:
            result["incomplete"]=True; continue
        if status in _COMMITTED:
            # A committed quote is not an estimate. Reconcile it to the
            # settlement ledger; fail closed if a committed charge is missing.
            if count != 1 or (final is not None and final != consumed) or refunded>consumed:
                result["incomplete"]=True; continue
            result["committed"]+=1
            result["charged"]+=consumed
            result["refunded"]+=refunded
        elif status=="reserved" and count==0 and refunded==0:
            held=_int(row.get("reserved_credits"))
            if held is None: result["incomplete"]=True
            else: result["reserved"]+=held
        elif status in _RELEASED and count==0 and refunded==0:
            result["released"]+=1
        else:
            result["incomplete"]=True
    return result

def format_cost(result: dict, *, kind: str, date: str="", saved: bool=False, scope: str="generation", metric: str="charge") -> str:
    name = {"video":"video","audio":"audio","face":"image"}.get(kind,"creation")
    subject = f"your most recent saved {name}" if saved else f"that {name} generation"
    if date: subject += f" ({date})"
    if metric=="refund":
        if not result["found"]:
            answer=f"I could not link {subject} to its billing records, so I cannot confirm whether credits were refunded."
        elif result["incomplete"]:
            answer=f"The billing linkage for {subject} is incomplete, so I cannot confirm the total refunded."
            if result["refunded"]:
                answer+=f" Verified linked refunds: **{result['refunded']:,} credits** (not necessarily the full refund)."
        elif result["refunded"]:
            answer=f"Yes. The billing records for {subject} show **{result['refunded']:,} credits refunded**."
        else:
            answer=f"No credit refund is recorded against the matched billing records for {subject} (**0 credits refunded**)."
        if result["found"] and not result["incomplete"] and result["committed"]:
            answer+=f" Recorded charge: **{result['charged']:,} credits**. Net charge: **{result['charged']-result['refunded']:,} credits**."
        if result["released"]:
            answer+=" Released or expired reservations are not refunds of consumed credits."
        if result["reserved"]:
            answer+=f" **{result['reserved']:,} credits** remain reserved, not consumed."
        if scope=="story_video": answer+=" This covers the linked video-generation stages and billed attempts, not image or audio creation."
        elif scope=="stage": answer+=" This covers the linked generation stage, including any billed attempts."
        return answer
    if not result["found"]:
        return f"I found {subject}, but could not link it to a pricing-ledger settlement. I cannot confirm the historical charge; a new price preview would not answer this."
    if result["incomplete"]:
        answer=f"I found billing records for {subject}, but the settlement correlation is incomplete. I cannot confirm the exact total."
        if result["committed"]: answer+=f" Verified charges on the matched records: **{result['charged']:,} credits** (not necessarily the full charge)."
    elif result["committed"]:
        answer=f"The actual recorded charge for {subject} was **{result['charged']:,} credits**."
    elif result["reserved"]:
        answer=f"No settled charge is recorded for {subject} yet."
    else:
        answer=f"The matched reservations for {subject} were released or expired; no consumption was recorded against them."
    if result["refunded"]:
        answer+=f" Linked refunds: **{result['refunded']:,} credits**."
        if not result["incomplete"] and result["committed"]:
            answer+=f" Net charge: **{result['charged']-result['refunded']:,} credits**."
    if result["reserved"]:
        answer+=f" **{result['reserved']:,} credits** are currently reserved, not yet charged."
    if scope=="story_video": answer+=" This covers the linked video-generation stages and billed attempts, not image or audio creation."
    elif scope=="stage": answer+=" This covers the linked generation stage, including any billed attempts."
    return answer

async def resolve_cost(conn, *, user_id: UUID, account_id: UUID, target: dict, saved: bool, metric: str="charge") -> str:
    kind=target.get("kind") or "generation"
    media=valid_uuid(target.get("media_id"))
    source=valid_uuid(target.get("source_job_id"))
    date=_date(target.get("created_at"))
    if not (media or source):
        return f"I found the saved {kind}, but its generation reference is not available to verify its billing records."
    hits=await conn.fetch(STAGE_HITS_SQL,user_id,account_id,UUID(media) if media else None,UUID(source) if source else None,timeout=6)
    if len(hits)>100 or len({h["workflow_id"] for h in hits})>1:
        return "I found more than one possible generation linkage and cannot confirm which billing records belong to this creation."
    rows=[]; incomplete=False; scope="generation"
    if hits:
        final=any(h["is_final"] for h in hits)
        scope="story_video" if final else "stage"
        if final: kind="video"
        data=await conn.fetch(STAGE_REFS_SQL,user_id,account_id,hits[0]["workflow_id"],final,
                              list({h["stage_run_id"] for h in hits}),timeout=6)
        if len(data)>500: raise ValueError("generation correlation limit")
        stages={}
        for r in data:
            stage=stages.setdefault(r["stage_run_id"], {"refs":set(),"quotes":set(),"type":r["stage_type"],"state":r["state"]})
            for k in ("stage_run_id","generation_job_id","generation_request_id","attempt_id","generation_id","attempt_job_id","provider_job_ref"):
                if value:=valid_uuid(r.get(k)): stage["refs"].add(value)
            if q:=_quote(r.get("pricing_quote_id")): stage["quotes"].add(q)
        if not stages or len(stages)>50: raise ValueError("stage correlation limit")
        for stage in stages.values():
            matched=await _reservations(conn,user_id,account_id,stage["refs"],stage["quotes"])
            rows.extend(matched)
            # Final stitches and reused/skipped stages may be unbilled; do not
            # infer a zero-cost generated video from missing fusion records.
            if not matched and stage["type"]!="story_final" and stage["state"]!="skipped": incomplete=True
    elif source:
        owned=await conn.fetch(DIRECT_JOB_SQL,user_id,UUID(source),timeout=6)
        if len(owned)!=1:
            return "I could not verify the generation's ownership and pricing linkage."
        job=owned[0]
        kind=_kind(str(job["studio"])) or kind
        date=date or _date(job["created_at"])
        rid=valid_uuid(job["reservation_id"])
        quote=_quote(job["quote_id"])
        rows=await _reservations(conn,user_id,account_id,{source},[quote] if quote else [],[rid] if rid else [])
    return format_cost(summarize(rows,incomplete=incomplete),kind=kind,date=date,saved=saved,scope=scope,metric=metric)
