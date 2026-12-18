#!/usr/bin/env python3
"""Authenticated tests against the isolated candidate's real Next.js gateway."""
import asyncio
import json
import os
import re
import sys
import time
from html.parser import HTMLParser
import urllib.error
import urllib.request
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import jwt

ACCOUNT="user_apple_iap_test1@desifaces.ai"

def check(name,condition):
    if not condition:raise RuntimeError(name+"_FAILED")
    print(name+"=PASS",flush=True)

def token(uid):
    assert os.environ.get("JWT_ALG","HS256")=="HS256"
    now=int(time.time())
    return jwt.encode({"sub":str(uid),"iat":now,"exp":now+600,
                       "iss":os.environ.get("JWT_ISSUER","desifaces"),
                       "aud":os.environ.get("JWT_AUDIENCE","desifaces_clients"),
                       "token_type":"access","type":"access","roles":[]},
                      os.environ["JWT_SECRET"],algorithm="HS256")

def request(port,service,path,access=None,body=None,expected=(200,)):
    headers={"Content-Type":"application/json","Accept":"application/json"}
    if access:headers["Cookie"]="df_access="+access
    url="http://web:"+str(port)+"/api/gateway/"+service+path
    req=urllib.request.Request(url,data=json.dumps(body).encode() if body is not None else None,headers=headers)
    try:
        with urllib.request.urlopen(req,timeout=35) as r:
            if r.status not in expected:raise RuntimeError("GATEWAY_STATUS_"+str(r.status))
            return json.loads(r.read(4000000))
    except urllib.error.HTTPError as e:
        if e.code in expected:return {"http_status":e.code}
        raise RuntimeError("GATEWAY_STATUS_"+str(e.code)) from None

class Rail(HTMLParser):
    def __init__(self):
        super().__init__();self.active=False;self.links=[]
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="aside" and "workspace-rail" in (a.get("class") or "").split():self.active=True
        if self.active and tag=="a":self.links.append(a.get("href",""))
    def handle_endtag(self,tag):
        if tag=="aside":self.active=False

def navigation(port,access):
    req=urllib.request.Request("http://web:"+str(port)+"/app/dashboard",headers={"Cookie":"df_access="+access})
    with urllib.request.urlopen(req,timeout=35) as r:
        if r.status!=200 or "/auth/login" in r.geturl():return False
        parser=Rail();parser.feed(r.read(12000000).decode("utf-8",errors="replace"))
        return {"/app/dashboard","/app/creator","/app/multi-person"}.issubset(set(parser.links)) and not {"/app/face","/app/audio","/app/fusion"}.intersection(parser.links)

async def main():
    if not __debug__ or os.getenv("DF_OFFLINE_GATEWAY_ACCEPTANCE")!="1":
        raise RuntimeError("OFFLINE_GATEWAY_ACCEPTANCE_REQUIRED")
    url=urlsplit(os.environ["DATABASE_URL"])
    assert url.hostname=="desifaces-db" and url.path=="/desifaces"
    port=int(sys.argv[1]);assert 1<=port<=65535
    conn=await asyncpg.connect(os.environ["DATABASE_URL"],
        server_settings={"default_transaction_read_only":"on","statement_timeout":"5000"})
    errors=[]
    def gate(name,fn):
        try:check(name,fn())
        except Exception as exc:
            print(name+"=FAIL:"+type(exc).__name__,flush=True);errors.append(name)
    try:
        user=await conn.fetchval("SELECT id FROM core.users WHERE lower(email)=lower($1)",ACCOUNT)
        if not user:raise RuntimeError("APPROVED_TEST_ACCOUNT_NOT_IN_RESTORE")
        # Test only the approved restored account, plus a synthetic UUID used
        # solely for the stateless nonpilot capability/authorization check.
        access=token(user);other=token(uuid4())
        row=await conn.fetchrow("SELECT balance_credits,reserved_credits FROM public.pricing_credit_accounts WHERE user_id=$1",user)
        if not row:raise RuntimeError("APPROVED_TEST_ACCOUNT_WALLET_NOT_IN_RESTORE")
        balance=Decimal(str(row["balance_credits"]));reserved=Decimal(str(row["reserved_credits"]))
        available=balance-reserved
        gate("WEB_APPROVED_NAVIGATION",lambda:navigation(port,access))
        def cohort():
            route="/api/audio/dev101/translation-batches"
            eligible=request(port,"audio",route+"/capability",access)
            denied=request(port,"audio",route+"/capability",other)
            missing=request(port,"audio",route+"/capability",expected=(401,403))
            blocked=request(port,"audio",route,other,{"thread_id":str(uuid4()),"speaker_genders":{"A":"female"}},expected=(403,))
            return (eligible=={"unified_translation_enabled":True,"translation_review_mode":"hitl"} and
                    denied=={"unified_translation_enabled":False,"translation_review_mode":"legacy"} and
                    missing["http_status"] in (401,403) and blocked["http_status"]==403)
        gate("WEB_AUDIO_COHORT",cohort)
        def pricing():
            b=request(port,"pricing","/api/credits/balance",access)
            return (Decimal(str(b["balance_credits"]))==balance and
                   Decimal(str(b["reserved_credits"]))==reserved and
                   Decimal(str(b["available_credits"]))==available)
        gate("WEB_PRICING_BALANCE",pricing)
        chat="/api/assistant/chat"
        context={"surface":"web","screen":"dashboard"}
        def privacy():
            missing=request(port,"assistant",chat,body={"message":"What is my email address?","context":context},expected=(401,403))
            private=request(port,"assistant",chat,access,{"message":"Show my email address","context":context})
            return (missing["http_status"] in (401,403) and private.get("policy",{}).get("restricted") is True and ACCOUNT.lower() not in private.get("answer","").lower())
        gate("WEB_PIKU_PRIVACY",privacy)
        def credit():
            c=request(port,"assistant",chat,access,{"message":"How many credits do I have remaining?","context":context})
            answer=c.get("answer","").replace(",","")
            match=re.search(r"(?:\*\*)?([0-9]+(?:\.[0-9]+)?) credits available",answer,re.I)
            return not c.get("policy",{}).get("restricted") and match is not None and Decimal(match.group(1))==available
        gate("WEB_PIKU_BALANCE",credit)
    finally:
        await conn.close()
    if errors:raise SystemExit(2)

if __name__=="__main__":asyncio.run(main())
