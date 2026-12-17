import unittest
from uuid import UUID, uuid4
from app.historical_cost import (
    historical_request, HistoricalRequest, select_saved, summarize, format_cost,
    resolve_cost, STAGE_HITS_SQL, STAGE_REFS_SQL, DIRECT_JOB_SQL, RESERVATIONS_SQL,
)

def ledger(status="committed", charged=42, refund=0, held=80, final=None, count=1, rid=None):
    return dict(id=rid or uuid4(), status=status, reserved_credits=held,
                final_credits=str(charged) if final is None else final,
                consume_count=count, consumed=charged, refunded=refund)

class IntentTests(unittest.TestCase):
    def test_reported_reproduction(self):
        self.assertEqual(historical_request("Check price for the previous video generation", []),HistoricalRequest(kind="video"))
    def test_followup_uses_reference(self):
        ref=str(uuid4())
        history=[{"role":"user","content":"What is the status of my most recent video generation?"},
                 {"role":"assistant","content":"Your most recent video generation succeeded.","generation_ref":ref},
                 {"role":"user","content":"Check price"},{"role":"assistant","content":"Historical charge unavailable."}]
        self.assertEqual(historical_request("Check price",history),HistoricalRequest(kind="video",reference=ref))
    def test_old_sessions_without_reference(self):
        self.assertEqual(historical_request("Check price", [{"role":"user","content":"What is the status of my most recent generation?"}]), HistoricalRequest())
    def test_not_a_quote(self):
        for question in ("How much will a new video cost?", "Check price for the next video", "Estimate my video generation", "What is my spending this month?", "How many credits do I have available?", "What is the status of my latest generation?", "Check price"):
            self.assertIsNone(historical_request(question,[]),question)
    def test_historical_variants(self):
        for question in ("How much did my video cost?", "How many credits did my last video use?", "What was I charged for my previous video?"):
            self.assertEqual(historical_request(question,[]).kind,"video",question)
    def test_type_and_filter(self):
        self.assertEqual(historical_request("What did my previous group photo video cost?",[]),HistoricalRequest(kind="video",multi="group"))
    def test_unknown_older_item(self):
        self.assertTrue(historical_request("What did my second latest video cost?",[]).needs_clarification)

class ProjectionTests(unittest.TestCase):
    def test_select_authenticated_library_and_strip_prose(self):
        photo_id,video_id=uuid4(),uuid4()
        raw={"items":[{"studio":"face","source_job_id":str(photo_id)},{"studio":"video","source_job_id":str(video_id),"title":"private","preview_url":"secret","created_at":"2026-12-17"}]}
        self.assertEqual(select_saved(raw,HistoricalRequest(kind="video")),{"kind":"video","source_job_id":str(video_id),"media_id":None,"created_at":"2026-12-17"})
    def test_no_partial_or_bad_link(self):
        self.assertIsNone(select_saved({"partial":True,"items":[{"studio":"video"}]},HistoricalRequest(kind="video")))
        self.assertIsNone(select_saved({"items":[{"studio":"audio"}]},HistoricalRequest(kind="video")))
    def test_group_filter(self):
        raw={"items":[{"studio":"video","source_job_id":str(uuid4())},{"studio":"video","reuse_payload":{"conversation_kind":"group_photo_conversation"},"source_job_id":str(uuid4())}]}
        self.assertEqual(select_saved(raw,HistoricalRequest("video",multi="group"))["source_job_id"],raw["items"][1]["source_job_id"])

class SettlementTests(unittest.TestCase):
    def test_ledger_charge_not_reservation(self):
        r=summarize([ledger(charged=42,held=80)])
        self.assertEqual(r["charged"],42)
        self.assertIn("**42 credits**",format_cost(r,kind="video"))
        self.assertNotIn("80 credits",format_cost(r,kind="video"))
    def test_released_not_charged(self):
        r=summarize([ledger("released",charged=0,count=0)])
        self.assertIn("released or expired",format_cost(r,kind="video"))
        self.assertEqual(r["charged"],0)
    def test_reserved_no_charge(self):
        r=summarize([ledger("reserved",charged=0,count=0)])
        a=format_cost(r,kind="audio")
        self.assertIn("80 credits",a); self.assertIn("reserved, not yet charged",a)
    def test_refund(self):
        a=format_cost(summarize([ledger(charged=42,refund=12)]),kind="video")
        self.assertIn("Net charge: **30 credits**",a)
    def test_duplicate_parent_charges_deduped(self):
        entry=ledger(charged=42)
        self.assertEqual(summarize([entry,entry])["charged"],42)
    def test_explicit_zero(self):
        a=format_cost(summarize([ledger(charged=0)]),kind="face")
        self.assertIn("**0 credits**",a)
    def test_missing_charge_fails_closed(self):
        for entry in [ledger(count=0),ledger(final="100"),ledger(count=2),ledger(refund=43)]:
            a=format_cost(summarize([entry]),kind="video")
            self.assertIn("cannot confirm the exact total",a)
    def test_missing_records_not_zero(self):
        a=format_cost(summarize([]),kind="video")
        self.assertNotIn("0 credits",a)
        self.assertIn("cannot confirm",a)
    def test_partial_distinguished(self):
        a=format_cost(summarize([ledger()],incomplete=True),kind="video",scope="story_video")
        self.assertIn("not necessarily the full charge",a)
        self.assertIn("not image or audio",a)

class FakeConn:
    def __init__(self,responses): self.responses=responses;self.calls=[]
    async def fetch(self,sql,*args,**kw):
        self.calls.append((sql,args))
        return self.responses[sql].pop(0)

class ResolverTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_job_and_account_bound(self):
        uid,acct,job=uuid4(),uuid4(),uuid4()
        c=FakeConn({STAGE_HITS_SQL:[[]],DIRECT_JOB_SQL:[[{"studio":"fusion","created_at":"2026-12-17","reservation_id":None,"quote_id":None}]],RESERVATIONS_SQL:[[ledger(charged=123)]]})
        answer=await resolve_cost(c,user_id=uid,account_id=acct,target={"kind":"video","source_job_id":str(job)},saved=True)
        self.assertIn("123 credits",answer)
        self.assertNotIn(str(job),answer)
        self.assertEqual(c.calls[0][1][:2],(uid,acct))
        self.assertEqual(c.calls[1][1],(uid,job))
        self.assertEqual(c.calls[2][1][:2],(uid,str(acct)))
        self.assertIn(str(job),c.calls[2][1][2])
    async def test_unknown_ownership_no_pricing_lookup(self):
        c=FakeConn({STAGE_HITS_SQL:[[]],DIRECT_JOB_SQL:[[]]})
        a=await resolve_cost(c,user_id=uuid4(),account_id=uuid4(),target={"source_job_id":str(uuid4())},saved=False)
        self.assertIn("ownership",a)
        self.assertEqual(len(c.calls),2)
    async def test_v3_final_stages_dedup(self):
        wf,st1,st2=uuid4(),uuid4(),uuid4()
        same=ledger(charged=222)
        c=FakeConn({STAGE_HITS_SQL:[[{"workflow_id":wf,"stage_run_id":st1,"stage_type":"story_final","is_final":True}]],
                    STAGE_REFS_SQL:[[{"stage_run_id":st1,"stage_type":"fusion","state":"approved"},{"stage_run_id":st2,"stage_type":"fusion","state":"approved"}]],
                    RESERVATIONS_SQL:[[same],[same]]})
        a=await resolve_cost(c,user_id=uuid4(),account_id=uuid4(),target={"kind":"video","media_id":str(uuid4())},saved=True)
        self.assertIn("222 credits",a)
        self.assertIn("not image or audio",a)
        self.assertNotIn("444 credits",a)
    async def test_missing_fusion_stage_is_partial(self):
        wf,st1,st2=uuid4(),uuid4(),uuid4()
        c=FakeConn({STAGE_HITS_SQL:[[{"workflow_id":wf,"stage_run_id":st1,"stage_type":"story_final","is_final":True}]],
                    STAGE_REFS_SQL:[[{"stage_run_id":st1,"stage_type":"fusion","state":"approved"},{"stage_run_id":st2,"stage_type":"fusion","state":"approved"}]],
                    RESERVATIONS_SQL:[[ledger()],[]]})
        a=await resolve_cost(c,user_id=uuid4(),account_id=uuid4(),target={"kind":"video","media_id":str(uuid4())},saved=True)
        self.assertIn("cannot confirm the exact total",a)


class RefundFollowupTests(unittest.TestCase):
    def test_exact_browser_sequence_keeps_reference(self):
        ref=str(uuid4())
        history=[
            {"role":"user","content":"What is the status of my most recent video generation?"},
            {"role":"assistant","content":"Your latest video succeeded.","generation_ref":ref,"generation_kind":"video"},
            {"role":"user","content":"How much did it cost?"},
            {"role":"assistant","content":"The actual recorded charge was 250 credits.","generation_ref":ref,"generation_kind":"video"},
        ]
        req=historical_request("Were any credits refunded for that generation?",history)
        self.assertEqual(req,HistoricalRequest(kind="video",reference=ref,metric="refund"))
        self.assertEqual(historical_request("How much was refunded for it?",history),req)
        self.assertEqual(historical_request("Check actual charge",history),HistoricalRequest(kind="video",reference=ref))
    def test_saved_media_reference(self):
        ref,media=str(uuid4()),str(uuid4())
        history=[{"role":"assistant","content":"Cost 250 credits.","generation_ref":ref,
                  "generation_media_ref":media,"generation_kind":"video"}]
        req=historical_request("Were any credits refunded for that generation?",history)
        self.assertEqual(req,HistoricalRequest(kind="video",reference=ref,metric="refund",media_reference=media))
    def test_untracked_demonstrative_clarifies(self):
        req=historical_request("Were any credits refunded for that generation?",[])
        self.assertTrue(req.needs_clarification)
        self.assertEqual(req.metric,"refund")
    def test_account_refund_not_a_generation(self):
        for question in ("How many credits were refunded this month?","What was my total refund this month?","Can I get a refund?"):
            self.assertIsNone(historical_request(question,[]))
    def test_zero_refund_requires_matched_ledger(self):
        a=format_cost(summarize([ledger(charged=250)]),kind="video",metric="refund")
        self.assertIn("**0 credits refunded**",a)
        self.assertIn("Net charge: **250 credits**",a)
        self.assertNotIn("month",a)
    def test_positive_linked_refund(self):
        a=format_cost(summarize([ledger(charged=250,refund=80)]),kind="video",metric="refund")
        self.assertIn("**80 credits refunded**",a)
        self.assertIn("Net charge: **170 credits**",a)
    def test_missing_or_incomplete_records_never_confirm_zero(self):
        for r in (summarize([]),summarize([ledger(count=0)]),summarize([ledger()],incomplete=True)):
            a=format_cost(r,kind="video",metric="refund")
            self.assertNotIn("0 credits refunded",a)
            self.assertIn("cannot confirm",a)
    def test_released_hold_is_not_refund(self):
        a=format_cost(summarize([ledger(status="released",charged=0,count=0)]),kind="video",metric="refund")
        self.assertIn("not refunds",a)
        self.assertNotIn("Net charge:",a)

if __name__=="__main__": unittest.main()
