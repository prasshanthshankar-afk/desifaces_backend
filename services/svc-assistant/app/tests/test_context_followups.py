"""Conversation-level contract: the reported DEV flow must not call an LLM."""
import unittest
from uuid import uuid4
from app.context import canonical_final_jobs, ordered_live_jobs, project_safe_live_context
from app.historical_cost import HistoricalRequest, HistoricalResolution, format_cost, summarize
from app.schemas import AssistantChatIn, AssistantContextLocator
from app.service import AssistantService
from app.security import AssistantAuthContext

class Sessions:
    def __init__(self):
        self.messages=[]
    async def history(self, **kwargs):
        return list(self.messages)
    async def append(self, **kwargs):
        self.messages.append(kwargs)

class Context:
    def __init__(self):
        self.job=str(uuid4())
        self.media=str(uuid4())
        self.historical=[]
    async def resolve(self,*args,**kwargs):
        return {
            "surface":"web","screen":"media_library","live_context_available":True,
            "generation_history_available":True,
            "generation":[{"alias":"Recent video generation 1","kind":"video","status":"succeeded",
                           "updated_at":"2026-12-11T21:26:41+00:00","final_output_available":True}],
            "_generation_refs":{"Recent video generation 1":self.job},
            "pricing":{"plan":{"plan_name":"Free"},"credits":{"total_available":16025,"total_reserved":0}},
            # Deliberately different account-wide refund figure: that figure
            # cannot establish the isolated job's actual refund.
            "account":{"spending":{"available":True,"credits":{"consumed":8783,"refunded":90},"money":{"paid":0,"currency":"USD"}}},
            "allowed_actions":["check_price","generate_scene"],
        }
    async def historical_cost(self, request, **kwargs):
        self.historical.append((request,kwargs))
        if request.needs_clarification:
            return HistoricalResolution("Please identify the creation.")
        job=request.reference or (None if request.media_reference else self.job)
        media=request.media_reference or (self.media if request.reference is None else None)
        row={"id":"r","status":"committed","consume_count":1,"consumed":250,"refunded":0,"final_credits":"250","reserved_credits":250}
        return HistoricalResolution(format_cost(summarize([row]),kind="video",metric=request.metric),job,media,"video")

class LLM:
    @property
    def configured(self):
        raise AssertionError("operational questions must not call LLM")

class FollowupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sessions=Sessions()
        self.ctx=Context()
        self.service=AssistantService(sessions=self.sessions,context_resolver=self.ctx,retriever=None,llm=LLM())
        self.auth=AssistantAuthContext(user_id=uuid4(),account_id=uuid4(),token="synthetic-test-only")
        self.session=uuid4()
    async def ask(self,message):
        response=await self.service.chat(AssistantChatIn(
            session_id=self.session,message=message,
            context=AssistantContextLocator(surface="web",screen="media_library")),self.auth)
        self.assertFalse(response.policy.restricted)
        self.assertNotIn(self.ctx.job,str(response.model_dump()))
        self.assertNotIn(self.ctx.media,str(response.model_dump()))
        return response
    async def test_reported_five_turn_conversation(self):
        status=await self.ask("What is the status of my most recent video generation?")
        self.assertIn("**succeeded**",status.answer)
        self.assertEqual([a.label for a in status.suggested_actions],["Check actual charge"])
        charge=await self.ask("How much did it cost?")
        self.assertIn("**250 credits**",charge.answer)
        self.assertEqual(charge.suggested_actions,[])
        refund=await self.ask("Were any credits refunded for that generation?")
        self.assertIn("**0 credits refunded**",refund.answer)
        self.assertIn("Net charge: **250 credits**",refund.answer)
        self.assertNotIn("90",refund.answer)
        self.assertEqual(refund.suggested_actions,[])
        self.assertEqual([(r.reference,r.metric) for r,_ in self.ctx.historical],[(self.ctx.job,"charge"),(self.ctx.job,"refund")])
        for _,kwargs in self.ctx.historical:
            self.assertEqual(kwargs["account_id"],self.auth.account_id)
            self.assertEqual(kwargs["user_id"],self.auth.user_id)
        balance=await self.ask("How many credits do I have remaining?")
        self.assertIn("16025 credits available",balance.answer)
        self.assertNotIn("runway",balance.answer)
        self.assertEqual(balance.suggested_actions,[])
        month=await self.ask("How many credits have I consumed this month?")
        self.assertIn("8,783 credits",month.answer)
        self.assertNotIn("USD",month.answer)
        self.assertEqual(month.suggested_actions,[])
    async def test_saved_work_target_persists(self):
        charge=await self.ask("Check price for the previous video generation")
        self.assertIn("250 credits",charge.answer)
        refund=await self.ask("Were any credits refunded for that generation?")
        self.assertIn("0 credits refunded",refund.answer)
        self.assertEqual(self.ctx.historical[-1][0].media_reference,self.ctx.media)
    async def test_missing_target_clarifies_without_aggregate_inference(self):
        refund=await self.ask("Were any credits refunded for that generation?")
        self.assertIn("identify",refund.answer)
        self.assertNotIn("90",refund.answer)
        self.assertEqual(refund.suggested_actions,[])

class CanonicalFinalTests(unittest.TestCase):
    def test_canonical_final_newer_than_legacy_job_and_deduped(self):
        media=str(uuid4())
        candidate={"library_id":f"v3-final:{media}","media_asset_id":media,
                   "canonical_final":True,"display_scope":"final_outputs","output_role":"final",
                   "created_at":"2026-12-17T12:00:00+00:00","status":"ready",
                   "preview_url":"https://example.invalid/secret","title":"private title"}
        legacy={"studio":"video","status":"succeeded","updated_at":"2026-12-11T21:26:41+00:00"}
        home={"video_carousel":[candidate]}
        library={"items":[candidate,dict(candidate,canonical_final=False)]}
        finals=canonical_final_jobs(home,library)
        self.assertEqual(len(finals),1)
        self.assertEqual(finals[0]["source_media_id"],media)
        self.assertEqual(ordered_live_jobs([], [legacy], finals)[0]["source_media_id"],media)
        context=project_safe_live_context(home,[],[legacy],AssistantContextLocator(surface="web",screen="media_library"),canonical_finals=finals)
        self.assertEqual(context["generation"][0]["status"],"ready")
        self.assertTrue(context["generation"][0]["final_output_available"])
        self.assertNotIn(media,str(context))
        self.assertNotIn("private title",str(context))
        self.assertNotIn("example.invalid",str(context))
    def test_internal_or_noncanonical_results_excluded(self):
        media=str(uuid4())
        item={"library_id":f"v3-final:{media}","media_asset_id":media,"canonical_final":True,
              "display_scope":"final_outputs","output_role":"preview","created_at":"2026-12-17","status":"ready"}
        self.assertEqual(canonical_final_jobs({},{"items":[item]}),[])
    def test_latest_kind_not_dropped_after_many_faces(self):
        rows=[{"studio":"face","updated_at":"2026-12-17"} for _ in range(30)]
        video={"studio":"video","updated_at":"2026-12-11"}
        self.assertIn(video,ordered_live_jobs(rows,[video]))

class CanonicalFollowupTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = FollowupTests.asyncSetUp
    ask = FollowupTests.ask
    async def test_canonical_media_only_reference(self):
        async def canonical_context(*args,**kwargs):
            return {"surface":"web","screen":"media_library","generation_history_available":True,
                    "generation":[{"alias":"Final video","kind":"video","status":"ready","final_output_available":True}],
                    "_generation_media_refs":{"Final video":self.ctx.media},"allowed_actions":["check_price"]}
        self.ctx.resolve=canonical_context
        status=await self.ask("What is the status of my latest video?")
        self.assertIn("**ready**",status.answer)
        self.assertEqual([x.label for x in status.suggested_actions],["Check actual charge"])
        answer=await self.ask("How much did it cost?")
        self.assertIn("250 credits",answer.answer)
        self.assertEqual(self.ctx.historical[-1][0].media_reference,self.ctx.media)
        self.assertIsNone(self.ctx.historical[-1][0].reference)
        await self.ask("Were any credits refunded for that generation?")
        self.assertEqual(self.ctx.historical[-1][0].media_reference,self.ctx.media)

if __name__=="__main__": unittest.main()
