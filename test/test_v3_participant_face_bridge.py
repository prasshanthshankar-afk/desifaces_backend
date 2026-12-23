from __future__ import annotations

import inspect
from uuid import uuid4

from df_contracts.v3.director import PlannedParticipant


def test_face_compiler_uses_approved_visual_direction_and_explicit_gender_only():
    from app.participant_face import compile_participant_face_studio_input

    participant = PlannedParticipant(
        display_name="Ananya",
        role="daughter",
        persona={"temperament": "thoughtful", "email": "must-not-leak@example.com"},
        continuity={"hair": "shoulder-length dark hair"},
        visual_direction={"expression": "warm confident expression", "lighting": "soft window light"},
    )
    payload = compile_participant_face_studio_input(
        participant=participant,
        participant_hint={"gender": "female", "age": 35},
    )

    assert payload["subject_composition_code"] == "single_person"
    assert payload["num_variants"] == 1
    assert payload["gender"] == "female"
    assert "Ananya" in payload["user_prompt"]
    assert "warm confident expression" in payload["user_prompt"]
    assert "must-not-leak@example.com" not in payload["user_prompt"]
    assert len(payload["user_prompt"]) <= 1500


def test_face_compiler_does_not_infer_gender_from_name_role_or_locale():
    from app.participant_face import compile_participant_face_studio_input

    participant = PlannedParticipant(
        display_name="Ravi",
        role="father",
        preferred_locale="en-IN",
        persona={},
        continuity={},
        visual_direction={"portrait": "natural reference portrait"},
    )
    payload = compile_participant_face_studio_input(
        participant=participant,
        participant_hint={"city": "Chennai"},
    )

    assert "gender" not in payload
    assert "Chennai" not in payload["user_prompt"]
    assert "Do not infer ethnicity" in payload["user_prompt"]


def test_sensitive_key_filter_drops_ids_tokens_and_billing_data():
    from app.participant_face import compile_participant_face_studio_input

    participant = PlannedParticipant(
        display_name="Character A",
        persona={
            "account_id": str(uuid4()),
            "api_token": "secret-token",
            "billing_status": "pro",
            "expression": "calm",
        },
        continuity={},
        visual_direction={"expression": "calm"},
    )
    payload = compile_participant_face_studio_input(participant=participant)
    prompt = payload["user_prompt"]

    assert "secret-token" not in prompt
    assert "billing_status" not in prompt
    assert "account_id" not in prompt
    assert "Expression: calm" in prompt


def test_canonical_face_compiler_preserves_director_snake_case_visual_keys():
    from app.participant_face import compile_participant_face_studio_input

    participant = PlannedParticipant(
        display_name="Ananya",
        role="daughter",
        persona={"agency": "story-only detail that should not consume face prompt budget"},
        continuity={
            "identity": "lock the same shoulder-length silhouette",
            "wardrobe": "muted teal blouse",
        },
        visual_direction={
            "identity_type": "Distinct photorealistic recurring person.",
            "portrait_framing": "Head-and-shoulders portrait at eye level.",
            "presentation": "35-year-old woman with shoulder-length dark hair.",
            "hair_styling": "Clean side part with a small silver clip.",
            "distinguishing_cues": "Round translucent-frame glasses.",
            "rendering": "Natural skin and hair texture with no beauty filter.",
            "expression": "Attentive and thoughtful.",
            "lighting": "Soft daylight from camera left.",
        },
    )
    payload = compile_participant_face_studio_input(
        participant=participant,
        participant_hint={"gender": "female", "age": 35},
    )
    prompt = payload["user_prompt"]

    assert "Head-and-shoulders portrait at eye level" in prompt
    assert "35-year-old woman with shoulder-length dark hair" in prompt
    assert "Clean side part with a small silver clip" in prompt
    assert "Round translucent-frame glasses" in prompt
    assert "Natural skin and hair texture with no beauty filter" in prompt
    assert "lock the same shoulder-length silhouette" in prompt
    assert "story-only detail" not in prompt
    assert not prompt.endswith("...")
    assert len(prompt) <= 1500


def test_generated_face_is_candidate_until_hitl_approval():
    from app.participant_face import ParticipantFaceBinder, promote_approved_face_candidate

    bind_source = inspect.getsource(ParticipantFaceBinder.bind_generated_face)
    promote_source = inspect.getsource(promote_approved_face_candidate)

    assert "'reference_face'" in bind_source
    assert 'output_role="face_candidate"' in bind_source
    assert "primary_face_media_id" not in bind_source

    assert "face_promotion_requires_approved_stage" in promote_source
    assert "r.decision='approved'" in promote_source
    assert "o.is_active=true" in promote_source
    assert "'primary_face'" in promote_source
    assert "primary_face_media_id" in promote_source


def test_face_compiler_enforces_total_prompt_budget_with_mandatory_guard():
    from app.participant_face import compile_participant_face_studio_input

    # Separate cast members with long Director descriptions must each retain
    # the single-subject guard, target identity and explicitly selected gender.
    for name, gender in (("Jordan", "female"), ("Alex", "male")):
        other_name = "Alex" if name == "Jordan" else "Jordan"
        for length in (0, 1, 80, 160, 420, 800, 2000):
            for key_count in (1, 2, 4, 8, 12):
                keys = (
                    "identity_type", "identity_brief", "presentation",
                    "portrait_framing", "expression", "face_shape", "brows",
                    "eyes", "nose", "hair_styling", "lighting", "distinguishing_cues",
                )
                direction = {
                    key: ("natural features and realistic lighting " * 60)[:length]
                    for key in keys[:key_count]
                }
                payload = compile_participant_face_studio_input(
                    participant=PlannedParticipant(display_name=name, visual_direction=direction),
                    participant_hint={"gender": gender, "age": 35, "region_code": "US"},
                    language="en-US",
                )
                prompt = payload["user_prompt"]
                assert len(prompt) <= 1500, f"{name}: {len(prompt)} characters"
                assert prompt.startswith("SINGLE-PERSON IDENTITY PORTRAIT ONLY.")
                assert f"portrait for {name}." in prompt
                assert other_name not in prompt
                assert "Explicit user age: 35." in prompt
                assert "No other story participant may appear in the image." in prompt
                assert payload["subject_composition_code"] == "single_person"
                assert payload["num_variants"] == 1
                assert payload["gender"] == gender
                assert payload["region_code"] == "US"
                assert payload["language"] == "en-US"
                assert payload["aspect_ratio"] == "9:16"
                assert "subjects" not in payload
