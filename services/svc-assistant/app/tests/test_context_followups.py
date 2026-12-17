"""Conversation-level contract: the reported DEV flow must not call an LLM."""
import unittest
from uuid import uuid4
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
        job=request.reference or self.job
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

if __name__=="__main__": unittest.main()
