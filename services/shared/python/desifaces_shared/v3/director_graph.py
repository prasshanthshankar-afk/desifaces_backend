from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from df_contracts.v3.director import CreativeBrief, CreativeCritique, CreativeStoryPlan, DirectorRunState
from df_contracts.v3.story import StoryGraph
from desifaces_shared.v3.creation_context import build_creation_context, build_story_workspace
from desifaces_shared.v3.translation_route_contract import (
    TranslationRouteRejected,
    resolve_approved_translation_route,
)


class CreativeRetriever(Protocol):
    async def retrieve(self, *, brief: CreativeBrief, state: dict[str, Any]) -> dict[str, Any]: ...


class CreativePlanner(Protocol):
    async def plan(
        self,
        *,
        brief: CreativeBrief,
        retrieved_context: dict[str, Any],
        current_plan: CreativeStoryPlan | None = None,
        revision_feedback: str | None = None,
    ) -> CreativeStoryPlan: ...


class CreativeCritic(Protocol):
    async def critique(
        self,
        *,
        brief: CreativeBrief,
        plan: CreativeStoryPlan,
        retrieved_context: dict[str, Any],
    ) -> CreativeCritique: ...


class CreativeCompiler(Protocol):
    async def compile(
        self,
        *,
        brief: CreativeBrief,
        plan: CreativeStoryPlan,
        retrieved_context: dict[str, Any],
    ) -> StoryGraph: ...


class DirectorState(TypedDict, total=False):
    run_id: str
    thread_id: str
    account_id: str
    owner_user_id: str
    phase: str
    brief: dict[str, Any]
    retrieved_context: dict[str, Any]
    retrieved_context_refs: list[str]
    plan: dict[str, Any]
    critique: dict[str, Any]
    revision_count: int
    review_approved: bool
    review_feedback: str
    approved_localized_turns: list[dict[str, str]]
    approved_target_locale: str
    approved_speaker_genders: dict[str, str]
    story_graph: dict[str, Any]
    workspace: dict[str, Any]
    assistant_context: dict[str, Any]
    errors: list[str]


@dataclass(frozen=True)
class CreativeDirectorRuntime:
    retriever: CreativeRetriever
    planner: CreativePlanner
    critic: CreativeCritic
    compiler: CreativeCompiler
    require_human_review: bool = True
    max_revisions: int = 3
    # When false, the first structured plan goes directly to the mandatory
    # human-review gate. This keeps interactive Studio creation to one LLM call
    # per user action while preserving the optional critic path for deeper review.
    blocking_critic: bool = True
    localization_pool: Any | None = None


def build_creative_director_graph(runtime: CreativeDirectorRuntime, *, checkpointer=None):
    """Compile the shared LangGraph creative orchestration graph.

    Graph checkpoints are orchestration memory. Canonical StoryGraph persistence
    remains the business system of record and is written only by ``compiler``.
    Authenticated account/user identity is explicit graph state so resume/poll
    never depends on out-of-band request context.
    """

    async def retrieve_context(state: DirectorState) -> DirectorState:
        brief = CreativeBrief.model_validate(state["brief"])
        context = await runtime.retriever.retrieve(brief=brief, state=dict(state))
        refs = [str(x) for x in context.get("refs", ())]
        return {
            "phase": DirectorRunState.RETRIEVING.value,
            "retrieved_context": context,
            "retrieved_context_refs": refs,
        }

    async def plan_story(state: DirectorState) -> DirectorState:
        brief = CreativeBrief.model_validate(state["brief"])
        plan = await runtime.planner.plan(
            brief=brief,
            retrieved_context=dict(state.get("retrieved_context") or {}),
        )
        return {
            "phase": DirectorRunState.PLANNING.value,
            "plan": plan.model_dump(mode="json"),
            "revision_count": int(state.get("revision_count") or 0),
        }

    async def critique_story(state: DirectorState) -> DirectorState:
        brief = CreativeBrief.model_validate(state["brief"])
        plan = CreativeStoryPlan.model_validate(state["plan"])
        critique = await runtime.critic.critique(
            brief=brief,
            plan=plan,
            retrieved_context=dict(state.get("retrieved_context") or {}),
        )
        return {
            "phase": DirectorRunState.CRITIQUING.value,
            "critique": critique.model_dump(mode="json"),
        }

    async def revise_story(state: DirectorState) -> DirectorState:
        brief = CreativeBrief.model_validate(state["brief"])
        plan = CreativeStoryPlan.model_validate(state["plan"])
        critique_raw = state.get("critique")
        critique = (
            CreativeCritique.model_validate(critique_raw)
            if critique_raw
            else None
        )
        feedback = state.get("review_feedback") or (
            "\n".join(critique.revision_instructions or critique.issues)
            if critique is not None
            else ""
        )
        revised = await runtime.planner.plan(
            brief=brief,
            retrieved_context=dict(state.get("retrieved_context") or {}),
            current_plan=plan,
            revision_feedback=feedback or "Improve the plan while preserving the user's intent.",
        )
        return {
            "phase": DirectorRunState.PLANNING.value,
            "plan": revised.model_dump(mode="json"),
            "revision_count": int(state.get("revision_count") or 0) + 1,
            "review_feedback": "",
            # A prior critique belongs to the prior plan. Do not surface stale
            # critique content beside a newly revised fast-path plan.
            "critique": {},
        }

    async def human_review(state: DirectorState) -> DirectorState:
        route_brief = CreativeBrief.model_validate(state["brief"])
        constraints = route_brief.constraints or {}

        source = str(
            constraints.get("source_dialogue_locale")
            or route_brief.locale or ""
        ).strip()
        target = str(
            constraints.get("requested_output_locale") or ""
        ).strip()

        if target and not source:
            raise ValueError(
                "localization_source_locale_required"
            )

        if target and target.casefold() != source.casefold():
            if runtime.localization_pool is None:
                raise ValueError(
                    "translation_capability_resolver_unavailable"
                )

            try:
                await resolve_approved_translation_route(
                    runtime.localization_pool,
                    source_locale=source,
                    target_locale=target,
                )
            except TranslationRouteRejected as exc:
                raise ValueError(
                    "translation_direction_not_approved"
                ) from exc
        payload = {
            "type": "creative_plan_review",
            "run_id": state.get("run_id"),
            "thread_id": state.get("thread_id"),
            "plan": state.get("plan"),
            "critique": state.get("critique") or None,
            "revision_count": int(state.get("revision_count") or 0),
        }
        # Additive source-version metadata for localization review.
        # The fingerprint is generated server-side from the saved plan.
        # This does not authorize a locale/provider or alter the
        # existing Hindi review/approval decision.
        review_brief = CreativeBrief.model_validate(state["brief"])
        review_constraints = review_brief.constraints or {}
        review_target = str(
            review_constraints.get("requested_output_locale") or ""
        ).strip()
        review_source = str(
            review_constraints.get("source_dialogue_locale")
            or review_brief.locale
            or ""
        ).strip()

        if (review_source and review_target
                and review_source.casefold() != review_target.casefold()):
            from .localization_contract import (
                canonical_turns_from_plan,
                source_fingerprint,
            )

            review_plan = CreativeStoryPlan.model_validate(
                state["plan"]
            )
            review_turns = canonical_turns_from_plan(review_plan)

            payload["source_locale"] = review_source
            payload["target_locale"] = review_target
            payload["source_fingerprint"] = source_fingerprint(
                review_source, review_turns
            )

        response = interrupt(payload)

        # Verify approval against the checkpointed source plan.
        # Legacy Hindi approvals may omit the fingerprint.
        # Any supplied fingerprint must match exactly.
        expected_fingerprint = payload.get("source_fingerprint")

        if expected_fingerprint is not None:
            approval_requested = (
                bool(response.get("approved"))
                if isinstance(response, dict)
                else bool(response)
            )

            if approval_requested:
                supplied_fingerprint = (
                    response.get("source_fingerprint")
                    if isinstance(response, dict)
                    else None
                )

                if supplied_fingerprint is None:
                    if payload.get("target_locale") != "hi-IN":
                        raise ValueError(
                            "localization_source_fingerprint_required"
                        )
                elif (
                    not isinstance(supplied_fingerprint, str)
                    or supplied_fingerprint != expected_fingerprint
                ):
                    raise ValueError(
                        "localization_source_fingerprint_mismatch"
                    )
        approved = bool((response or {}).get("approved")) if isinstance(response, dict) else bool(response)
        feedback = str((response or {}).get("feedback") or "") if isinstance(response, dict) else ""
        brief = CreativeBrief.model_validate(state["brief"])
        requested_locale = str(brief.constraints.get("requested_output_locale") or "")
        source_locale = str(
            brief.constraints.get("source_dialogue_locale")
            or brief.locale or ""
        ).strip()
        requires_localization = bool(
            requested_locale
            and requested_locale.casefold()
            != source_locale.casefold()
        )
        localized = (response or {}).get("localized_turns") if isinstance(response, dict) else None
        target_locale = str((response or {}).get("target_locale") or "") if isinstance(response, dict) else ""
        if approved and requires_localization:
            plan = CreativeStoryPlan.model_validate(state["plan"])
            expected = [
                (str(scene.sequence) + ":" + str(turn.sequence), str(turn.speaker_ref), turn.text)
                for scene in plan.scenes for turn in scene.dialogue
                if str(turn.kind.value if hasattr(turn.kind, "value") else turn.kind) == "speech"
            ]
            if (target_locale != requested_locale or not isinstance(localized, list)
                or len(localized) != len(expected)):
                raise ValueError("hindi_hitl_dialogue_required")
            for item, (turn_key, speaker, original) in zip(localized, expected):
                if not isinstance(item, dict) or item.get("turn_id") != turn_key or item.get("speaker") != speaker or item.get("source_text") != original or not isinstance(item.get("text"), str) or not item["text"].strip():
                    raise ValueError("hindi_hitl_dialogue_mismatch")
        genders = (response or {}).get("speaker_genders") if isinstance(response, dict) else None
        if approved and genders is not None:
            plan = CreativeStoryPlan.model_validate(state["plan"])
            speakers = {str(t.speaker_ref) for scene in plan.scenes for t in scene.dialogue if str(getattr(t.kind, "value", t.kind)) == "speech"}
            if not isinstance(genders, dict) or set(genders) != speakers or any(v not in ("female", "male") for v in genders.values()):
                raise ValueError("invalid_confirmed_speaker_genders")
        return {
            "phase": DirectorRunState.AWAITING_REVIEW.value,
            "approved_speaker_genders": genders if approved and genders else {},
            "review_approved": approved,
            "review_feedback": feedback,
            "approved_localized_turns": localized if approved and requires_localization else [],
            "approved_target_locale": target_locale if approved and requires_localization else "",
        }

    async def compile_story(state: DirectorState) -> DirectorState:
        brief = CreativeBrief.model_validate(state["brief"])
        plan = CreativeStoryPlan.model_validate(state["plan"])

        # Fail closed for every source/target language pair.
        # Locale eligibility is resolved separately from DB masterdata.
        constraints = brief.constraints or {}
        source_locale = str(
            constraints.get("source_dialogue_locale")
            or brief.locale or ""
        ).strip()
        target_locale = str(
            constraints.get("requested_output_locale") or ""
        ).strip()

        if target_locale:
            if not source_locale:
                raise ValueError("localization_source_locale_required")

            if source_locale.casefold() != target_locale.casefold():
                if (
                    state.get("review_approved") is not True
                    or state.get("approved_target_locale") != target_locale
                    or not state.get("approved_localized_turns")
                ):
                    raise ValueError(
                        "localization_approval_required_before_compile"
                    )

        graph = await runtime.compiler.compile(
            brief=brief,
            plan=plan,
            retrieved_context={
                **dict(state.get("retrieved_context") or {}),
                "_approved_speaker_genders": dict(state.get("approved_speaker_genders") or {}) if state.get("review_approved") is True else {},
                "_approved_hitl_localization": {
                    "target_locale": state.get("approved_target_locale"),
                    "turns": list(state.get("approved_localized_turns") or []),
                } if state.get("approved_target_locale") else None,
            },
        )
        workspace = build_story_workspace(
            graph,
            revision=max(1, int(state.get("revision_count") or 0) + 1),
            director_state=DirectorRunState.READY,
            actions=("edit_story", "generate_faces", "generate_audio", "generate_scene", "ask_assistant"),
        )
        assistant_context = build_creation_context(
            graph,
            retrieved_context_refs=tuple(state.get("retrieved_context_refs") or ()),
            allowed_assistant_actions=(
                "explain_creation",
                "edit_story",
                "edit_participant",
                "edit_dialogue",
                "generate_faces",
                "generate_audio",
                "generate_scene",
                "check_price",
            ),
        )
        return {
            "phase": DirectorRunState.READY.value,
            "story_graph": graph.model_dump(mode="json"),
            "workspace": workspace.model_dump(mode="json"),
            "assistant_context": assistant_context.model_dump(mode="json"),
        }

    def _requires_localization_hitl(
        state: DirectorState
    ) -> bool:
        brief = state.get("brief") or {}
        constraints = brief.get("constraints") or {}

        source = str(
            constraints.get("source_dialogue_locale")
            or brief.get("locale") or ""
        ).strip()
        target = str(
            constraints.get("requested_output_locale") or ""
        ).strip()

        return bool(
            target
            and target.casefold() != source.casefold()
        )

    def after_plan(state: DirectorState) -> str:
        if _requires_localization_hitl(state):
            return "review"
        if runtime.blocking_critic:
            return "critique"
        return "review" if runtime.require_human_review else "compile"

    def after_critique(state: DirectorState) -> str:
        if _requires_localization_hitl(state):
            return "review"
        critique = CreativeCritique.model_validate(state["critique"])
        revisions = int(state.get("revision_count") or 0)
        if not critique.ready and revisions < runtime.max_revisions:
            return "revise"
        return "review" if runtime.require_human_review else "compile"

    def after_review(state: DirectorState) -> str:
        if bool(state.get("review_approved")):
            return "compile"
        return "revise"

    builder = StateGraph(DirectorState)
    builder.add_node("retrieve", retrieve_context)
    builder.add_node("plan", plan_story)
    builder.add_node("critique", critique_story)
    builder.add_node("revise", revise_story)
    builder.add_node("review", human_review)
    builder.add_node("compile", compile_story)

    builder.add_edge(START, "retrieve")
    builder.add_edge("retrieve", "plan")
    builder.add_conditional_edges(
        "plan",
        after_plan,
        {"critique": "critique", "review": "review", "compile": "compile"},
    )
    builder.add_conditional_edges(
        "critique",
        after_critique,
        {"revise": "revise", "review": "review", "compile": "compile"},
    )
    builder.add_conditional_edges(
        "revise",
        after_plan,
        {"critique": "critique", "review": "review", "compile": "compile"},
    )
    builder.add_conditional_edges("review", after_review, {"compile": "compile", "revise": "revise"})
    builder.add_edge("compile", END)

    return builder.compile(checkpointer=checkpointer)
