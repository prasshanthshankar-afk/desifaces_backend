"""Strict authenticated Director checkpoint binding for unified translation.

The Audio service must never infer source text, speaker order, or source
fingerprint from a browser payload. This module verifies Director's own
authenticated response and exposes an immutable SourceTurn snapshot.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.services.unified_translation_engine import SourceTurn, TranslationRejected


@dataclass(frozen=True)
class DirectorSnapshot:
    thread_id: str
    fingerprint: str
    source_locale: str
    target_locale: str
    turns: tuple[SourceTurn, ...]
    transcript: str
    scene_context: str


def parse_director_snapshot(
    *, requested_thread_id: str, payload: dict,
    speaker_genders: dict[str, str],
) -> DirectorSnapshot:
    if not isinstance(payload, dict) or payload.get("thread_id") != requested_thread_id:
        raise TranslationRejected("director_thread_mismatch")
    if str(payload.get("state") or "").lower() != "awaiting_review":
        raise TranslationRejected("director_not_awaiting_review")
    interrupt = payload.get("interrupt")
    if not isinstance(interrupt, dict):
        raise TranslationRejected("director_checkpoint_missing")
    fingerprint = interrupt.get("source_fingerprint")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise TranslationRejected("director_source_fingerprint_missing")
    source = str(interrupt.get("source_locale") or "").strip()
    target = str(interrupt.get("target_locale") or "").strip()
    if not source or not target or source.casefold() in ("auto", target.casefold()):
        raise TranslationRejected("invalid_translation_direction")

    plan = interrupt.get("plan")
    scenes = plan.get("scenes") if isinstance(plan, dict) else None
    if not isinstance(scenes, list):
        raise TranslationRejected("director_plan_missing")
    if not isinstance(speaker_genders, dict):
        raise TranslationRejected("speaker_genders_required")
    turns: list[SourceTurn] = []
    for scene in scenes:
        if not isinstance(scene, dict) or not isinstance(scene.get("dialogue"), list):
            raise TranslationRejected("director_scene_invalid")
        seq = scene.get("sequence")
        if type(seq) is not int or seq < 0:
            raise TranslationRejected("director_scene_sequence_invalid")
        for item in scene["dialogue"]:
            if not isinstance(item, dict):
                raise TranslationRejected("director_dialogue_invalid")
            if str(item.get("kind") or "speech") != "speech":
                continue
            number = item.get("sequence")
            speaker = item.get("speaker_ref")
            text = item.get("text")
            if (type(number) is not int or number < 0
                or not isinstance(speaker, str) or not speaker.strip()
                or not isinstance(text, str) or not text.strip()
                or len(text) > 1000):
                raise TranslationRejected("director_dialogue_invalid")
            gender = speaker_genders.get(speaker)
            if gender not in ("male", "female"):
                raise TranslationRejected("speaker_gender_missing")
            turns.append(SourceTurn(f"{seq}:{number}", speaker, text, gender))
    if not 1 <= len(turns) <= 12 or sum(len(t.text) for t in turns) > 6000:
        raise TranslationRejected("director_dialogue_limits_exceeded")
    if len(set(t.turn_id for t in turns)) != len(turns):
        raise TranslationRejected("director_duplicate_turn_id")
    if set(speaker_genders) != set(t.speaker for t in turns):
        raise TranslationRejected("speaker_genders_unexpected")
    transcript = "\n".join(f"{turn.speaker}: {turn.text}" for turn in turns)
    return DirectorSnapshot(
        thread_id=requested_thread_id, fingerprint=fingerprint,
        source_locale=source, target_locale=target,
        turns=tuple(turns), transcript=transcript,
        scene_context=str(plan.get("summary") or "")[:4000],
    )
