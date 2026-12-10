#!/usr/bin/env python3
"""Isolated transaction certification. No live database, vendor or pricebook access.
The quote engine is replaced by a fixed synthetic quote; all reservation,
renewal, settlement, release, lot and ledger operations are real PostgreSQL.
"""
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4
from decimal import Decimal
from types import SimpleNamespace

DDL = """
create table pricing_credit_accounts(user_id uuid primary key,balance_credits int,reserved_credits int,updated_at timestamptz,billing_account_id uuid,settlement_mode text);
create table pricing_credit_lots(id uuid primary key,user_id uuid,billing_account_id uuid,bucket_type text,source_type text,source_ref text,plan_code_at_grant text,granted_amount numeric,remaining_amount numeric,reserved_amount numeric,granted_at timestamptz,expires_at timestamptz,status text,metadata_json jsonb,created_at timestamptz,updated_at timestamptz);
create table pricing_credit_reservations(id uuid primary key,user_id uuid,billing_account_id uuid,settlement_mode text,status text,pricebook_id uuid,country_code text,currency text,channel text,tier_code text,service_name text,service_action text,sku_code text,quote_json jsonb,reserved_credits int,estimated_money numeric,idempotency_key text,job_ref text,allocations_json jsonb,funding_summary_json jsonb,expires_at timestamptz,finalized_at timestamptz,created_at timestamptz,updated_at timestamptz,unique(user_id,idempotency_key));
create table pricing_credit_ledger_events(id uuid primary key,user_id uuid,billing_account_id uuid,settlement_mode text,reservation_id uuid,studio_job_id uuid,event_type text,credits_delta int,sku_code text,quantity numeric,unit_credits int,idempotency_key text,country_code text,currency text,money_amount numeric,channel text,service_name text,service_action text,metadata_json jsonb,created_at timestamptz,unique(user_id,idempotency_key));
"""
async def test():
    import asyncpg
    from app.services.reservations import reservation_service as r
    assert os.environ["DATABASE_URL"] == "postgresql://cert:cert@127.0.0.1:5432/cert"
    async def connect():
        c=await asyncpg.connect(os.environ["DATABASE_URL"],command_timeout=20)
        await c.set_type_codec("jsonb",schema="pg_catalog",encoder=lambda x: x if isinstance(x,str) else json.dumps(x),decoder=json.loads)
        return c
    c=await connect()
    d=await connect()
    try:
        await c.execute(DDL)
        async def quote(*args, **kwargs):
            await asyncio.sleep(.1)
            return SimpleNamespace(total_credits=3598,total_money=Decimal("0"),lines=[],variant_code="CERT",category="video",billing_mode="bill",pricebook_name="synthetic",shadow_total_credits=3598,shadow_total_money=Decimal("0"),rounding_mode="ceil",alt_currency=None,alt_total_money=None,currency="USD")
        r.quote_variant=quote
        u,j=uuid4(),str(uuid4())
        await c.execute("insert into pricing_credit_lots(id,user_id,bucket_type,granted_amount,remaining_amount,reserved_amount,granted_at,status,created_at,updated_at) values($1,$2,'purchased',10000,10000,0,now(),'active',now(),now())",uuid4(),u)
        async def balance(b,h):
            v=await r.get_balance(c,u)
            assert (v.balance_credits,v.reserved_credits,v.available_credits)==(b,h,b-h),v
        async def reserve(conn,key):
            return await r.reserve(conn,user_id=u,idempotency_key=key,variant_code="CERT",params={"service_job_id":j,"omit_studio_job_id":True},channel="service",country_code="US",currency="USD",pricing_mode="bill",billing_mode_snapshot="bill",job_ref=j,ttl_seconds=900,service_name="svc-fusion-extension")
        await balance(10000,0)
        a,b=await asyncio.gather(reserve(c,"cert-reserve"),reserve(d,"cert-reserve"))
        assert a.reservation_id==b.reservation_id
        rid=a.reservation_id
        await balance(10000,3598)
        assert await c.fetchval("select count(*) from pricing_credit_reservations")==1
        print("CONCURRENT_RESERVE=PASS",flush=True)
        old=await c.fetchval("update pricing_credit_reservations set expires_at=now()+interval '60 seconds' where id=$1 returning expires_at",rid)
        new=await r.renew_reservation(c,user_id=u,reservation_id=rid,job_ref=j)
        assert new>old
        await balance(10000,3598)
        print("RENEW=PASS",flush=True)
        async def release(res,reason):
            return await r.release(c,user_id=u,reservation_id=res,idempotency_key=None,channel="service",country_code="US",reason=reason)
        try:
            await release(rid,"expired")
        except ValueError as e:
            assert "RENEWED_NOT_EXPIRED" in str(e)
        else: raise AssertionError("stale expiry released renewed hold")
        async def commit(conn,res,key):
            return await r.finalize(conn,user_id=u,reservation_id=res,finalize_idempotency_key=key,actuals={"actual_units":"1","external_ref_type":"longform_job","external_ref_id":j},channel="service",country_code="US",billing_mode="bill",service_name="svc-fusion-extension")
        x,y=await asyncio.gather(commit(c,rid,"cert-commit"),commit(d,rid,"cert-commit"))
        assert x.status==y.status=="committed" and x.charged_credits==y.charged_credits==3598
        await balance(6402,0)
        z=await commit(c,rid,"cert-commit")
        assert z.charged_credits==3598
        assert await c.fetchval("select count(*) from pricing_credit_ledger_events where credits_delta<0")==1
        assert await c.fetchval("select sum(credits_delta) from pricing_credit_ledger_events")==-3598
        await balance(6402,0)
        print("CONCURRENT_COMMIT_AND_REPLAY=PASS",flush=True)
        f=await reserve(c,"cert-failure")
        await balance(6402,3598)
        await release(f.reservation_id,"finalization_failed")
        await release(f.reservation_id,"finalization_failed")
        await balance(6402,0)
        try:
            await commit(c,f.reservation_id,"cert-invalid")
        except ValueError as e:
            assert "INVALID_RESERVATION_STATUS" in str(e)
        else: raise AssertionError("released hold committed")
        assert await c.fetchval("select sum(credits_delta) from pricing_credit_ledger_events")==-3598
        print("FAILURE_RELEASE_AND_REJECT_COMMIT=PASS",flush=True)
        print("ISOLATED_PRICING_TRANSACTIONS=PASS",flush=True)
    finally:
        await c.close()
        await d.close()

def host():
    assert socket.gethostname().split(".")[0]=="desifaces-dev"
    root=Path(__file__).resolve().parents[2]
    name="df-pricing-cert-"+uuid4().hex[:10]
    def run(*args):
        return subprocess.check_output(args,text=True).strip()
    pg=run("docker","inspect","desifaces-db","--format","{{.Image}}")
    image=run("docker","inspect","df-svc-pricing","--format","{{.Image}}")
    src=root/"services/svc-pricing/app/app/services/reservations/reservation_service.py"
    try:
        run("docker","run","-d","--pull=never","--network","none","--name",name,"-e","POSTGRES_USER=cert","-e","POSTGRES_PASSWORD=cert","-e","POSTGRES_DB=cert",pg)
        for _ in range(60):
            if subprocess.run(["docker","exec",name,"pg_isready","-h","127.0.0.1","-U","cert","-d","cert"],stdout=subprocess.DEVNULL).returncode==0: break
            time.sleep(1)
        else: raise RuntimeError("isolated postgres not ready")
        subprocess.run(["docker","run","--rm","--pull=never","--network","container:"+name,"-e","DATABASE_URL=postgresql://cert:cert@127.0.0.1:5432/cert","-v",str(src)+":/app/app/services/reservations/reservation_service.py:ro","-v",str(Path(__file__).resolve())+":/tmp/cert.py:ro","--entrypoint","python",image,"/tmp/cert.py","--inside"],check=True)
    finally:
        subprocess.run(["docker","rm","-fv",name],stdout=subprocess.DEVNULL,check=False)
    print("LIVE_FINANCIAL_RECORDS_CHANGED=NO")
    print("NEW_PROVIDER_GENERATION=NO")
    print("PRODUCTION_TOUCHED=NO")
if __name__=="__main__":
    if sys.argv[1:]==["--inside"]:
        asyncio.run(test())
    else:
        host()
