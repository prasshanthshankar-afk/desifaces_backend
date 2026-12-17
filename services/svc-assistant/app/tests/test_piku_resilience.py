from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx

from app.account_context import (
    account_answer, project_library, project_notifications, project_spending,
    project_stories, project_subscription,
)
from app.context import ContextResolver, project_safe_live_context
from app.schemas import AssistantChatIn, AssistantContextLocator
from app.service import AssistantService, operational_credit_answer, operational_generation_answer


class MemorySessions:
    def __init__(self):
        self.messages = []

    async def history(self, **kwargs):
        return self.messages

    async def append(self, **kwargs):
        self.messages.append(kwargs)


class FakeContext:
    async def resolve(self, locator, *, token, user_id):
        return {
            "surface": locator.surface, "screen": locator.screen,
            "live_context_available": True,
            "generation_history_available": True,
            "generation": [{"kind": "video", "status": "completed", "final_output_available": True}],
            "pricing": {"credits": {"total_available": 123, "total_reserved": 0}},
        }


class NeverRetrieve:
    async def retrieve(self, *_):
        raise AssertionError("model-independent request should not retrieve knowledge")


class UnconfiguredModel:
    configured = False

    async def answer(self, **kwargs):
        raise AssertionError("unconfigured model should never be called")


def _chat(message, model=None, retriever=None):
    sessions = MemorySessions()
    service = AssistantService(sessions=sessions, context_resolver=FakeContext(),
                               retriever=retriever or NeverRetrieve(), llm=model or UnconfiguredModel())
    auth = SimpleNamespace(account_id=uuid4(), user_id=uuid4(), token="synthetic")
    body = AssistantChatIn(message=message, context=AssistantContextLocator(surface="web", screen="media_library"))
    return asyncio.run(service.chat(body, auth)), sessions, auth


def test_generation_and_credits_are_independent_of_model():
    answer, sessions, auth = _chat("What is the status of my most recent generation?")
    assert "**completed**" in answer.answer
    assert "Final video: **available**" in answer.answer
    assert all(item["account_id"] == auth.account_id and item["user_id"] == auth.user_id for item in sessions.messages)
    answer, _, _ = _chat("How many credits do I have available?")
    assert "**123 credits available**" in answer.answer


def test_unconfigured_model_is_honest_about_general_question():
    answer, _, _ = _chat("How should I structure a multilingual conversation?")
    assert "conversational service is unavailable" in answer.answer
    assert not answer.sources


def test_failing_model_is_honest_without_exposing_provider_exception():
    class BrokenModel:
        configured = True

        async def answer(self, **kwargs):
            raise RuntimeError("synthetic private provider message")

    class NoKnowledge:
        async def retrieve(self, query):
            return []

    answer, _, _ = _chat("How should I structure a multilingual conversation?", BrokenModel(), NoKnowledge())
    assert "conversational service is unavailable" in answer.answer
    assert "synthetic private provider message" not in answer.answer


def test_generation_history_failure_is_not_empty_history_or_false_latest():
    locator = AssistantContextLocator(screen="media_library")
    context = project_safe_live_context({}, None, [{"studio": "longform", "status": "complete"}], locator)
    answer = operational_generation_answer("What is the status of my most recent generation?", context)
    assert "cannot confirm" in answer and "unavailable" in answer


def test_other_account_intents_do_not_get_current_credit_balance():
    context = {"pricing": {"credits": {"total_available": 123}}}
    for message in ("How many saved videos do I have?", "How much did I spend this month?",
                    "What does the Pro plan cost?", "How many unread notifications do I have?"):
        assert operational_credit_answer(message, context) is None


def test_context_projection_does_not_pass_raw_customer_records():
    raw = {"items": [{"studio": "video", "asset_class": "group_video", "title": "PRIVATE TITLE",
                      "user_id": "PRIVATE ID", "video_url": "https://private.invalid?secret=private"}],
           "total": 150}
    library = project_library(raw)
    assert library["reported_total"] == 150 and library["returned_count"] == 1
    assert library["returned_counts"] == {"group_video": 1}
    assert "PRIVATE" not in str(library) and "private.invalid" not in str(library)
    spending = project_spending({"credits": {"consumed": 25}, "money": {"paid": 9.99, "currency": "USD", "receipt": "PRIVATE"}})
    assert spending["money"] == {"paid": 9.99, "currency": "USD"}
    assert project_notifications(None) == {"available": False}
    assert project_notifications({"unread_count": 0, "items": [{"body": "PRIVATE"}]}) == {"available": True, "unread_count": 0}
    assert project_stories(None) == {"available": False}
    assert project_stories([])["returned_count"] == 0
    assert "PRIVATE" not in str(project_subscription({"plan_code": "pro_monthly", "email": "PRIVATE"}))


def test_account_answers_distinguish_partial_and_zero_from_unavailable():
    partial = project_library({"items": [], "total": 0, "partial": True})
    answer = account_answer("What is in my saved work?", {"account": {"library": partial}})
    assert "full total is not confirmed" in answer
    assert "cannot retrieve" in account_answer("How many unread notifications do I have?", {"account": {}})
    assert "**0 unread notifications**" in account_answer("How many unread notifications do I have?", {"account": {"notifications": project_notifications({"unread_count": 0})}})


def test_optional_context_uses_authenticated_get_only_and_handles_403():
    async def run():
        seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(403)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            resolver = ContextResolver(client, None)
            result = await resolver._fetch_optional_json("http://synthetic/api/dashboard/library", token="test-token")
            assert result is None
        assert seen[0].method == "GET" and seen[0].headers["authorization"] == "Bearer test-token"
    asyncio.run(run())


def test_explicit_story_forbidden_still_fails_closed():
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(403))) as client:
            resolver = ContextResolver(client, None)
            locator = AssistantContextLocator(screen="story", story_id=uuid4())
            try:
                await resolver._fetch_story_context(locator, token="test-token")
            except httpx.HTTPStatusError as exc:
                assert exc.response.status_code == 403
            else:
                raise AssertionError("forbidden story context must not be returned")
    asyncio.run(run())


def test_chat_endpoint_does_not_gate_operational_answers_on_llm_configuration():
    # Directly exercise the endpoint with authenticated synthetic context and no
    # external DB/Redis/model. FastAPI's Depends is separately unchanged.
    from app.main import app, chat

    service = AssistantService(sessions=MemorySessions(), context_resolver=FakeContext(),
                               retriever=NeverRetrieve(), llm=UnconfiguredModel())
    had_service = hasattr(app.state, "service")
    previous = getattr(app.state, "service", None)
    had_llm = hasattr(app.state, "llm")
    previous_llm = getattr(app.state, "llm", None)
    try:
        app.state.service = service
        app.state.llm = UnconfiguredModel()
        auth = SimpleNamespace(account_id=uuid4(), user_id=uuid4(), token="synthetic")
        body = AssistantChatIn(message="What is the status of my most recent generation?",
                               context=AssistantContextLocator(surface="web", screen="media_library"))
        result = asyncio.run(chat(body, auth))
        assert "**completed**" in result.answer
    finally:
        if had_service:
            app.state.service = previous
        else:
            del app.state.service
        if had_llm:
            app.state.llm = previous_llm
        else:
            del app.state.llm
