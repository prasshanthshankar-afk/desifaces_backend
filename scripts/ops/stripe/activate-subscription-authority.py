#!/usr/bin/env python3
"""Activate a qualified pricing image and retire only the user-approved test subscriptions.

No Stripe write, credit mutation, migration or database restore. A private backup
and transactional account-specific evidence are retained on production.
"""
import argparse
import ast
import collections
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import signal
import socket
import subprocess
import tempfile

HOME=Path.home()
HERE=Path(__file__).resolve().parent
PARENT="sha256:4c726164bb2d8b8f931e11097b39a50f5fa7d13ebb685a411444c29160b742fc"
IMAGE="sha256:8bd9775135ddc65025fa1a225f2b3d7232ef31548e2449bc99018ec3c2447fc1"
DEV_IMAGE="sha256:d99402f67dfce4a519eea5d9705e3c4ccc456f7ab728333ada62b8d385ade407"
SOURCE={
    "api/routes/payments.py":"1b147dccbb215c6d1bb54072f202e990eab0c184",
    "api/routes/payment_webhooks.py":"760620018d3ca5dc9d6167bc95d12b6c18e80137",
    "services/gateways/stripe_gateway.py":"9bf8a002d12428fc60535e4f4f042e3f9e74be64",
}
QUAL=HOME/"desifaces-subscription-authority-prod-5_x0m747/qualification-receipt.json"
EXPECTED_NAME="Apple IAP Test User"
MARK="approved_test_subscription_retirement_20261219"
# Shared by the mock checks and the production probe.
EXPECTED=[("apple_iap","pro_monthly_v1",True),("stripe","pro_monthly_v1",True),("stripe","pro_yearly_v1",False)]
PROBE=r'''
import asyncio,json,hashlib
from app.db import ensure_db_pool
from app.api.routes import payments as p
from app.services.gateways.stripe_gateway import StripeGateway, StripeGatewayError
def need(ok,code):
    if not ok: raise RuntimeError(code)
def md_retired(value,kind):
    old=p._as_dict_deep_loose(value)
    need(MARK not in old,"ALREADY_RETIRED_REVIEW")
    # Preserve everything in the original metadata and move active rail keys
    # into a historical sub-object. No payment references are erased.
    keys={"provider","gateway_provider","source","gateway_subscription_id",
          "gateway_customer_id","subscription_state","entitlement_state",
          "pending_change","pending_change_effective","price_id","latest_invoice_status",
          "current_period_start","current_period_end","cycle_key"}
    new={k:v for k,v in old.items() if k not in keys}
    new.update({"source":"manual",MARK:{"kind":kind,"previous_metadata":old,
      "reason":"Owner-confirmed test subscriptions; original credit lots and access preserved"}})
    return json.dumps(new,default=str)
def fp(v):
    return hashlib.sha256(json.dumps(v,default=str,sort_keys=True).encode()).hexdigest()
ACTIVE="""(subscription_state IN ('trialing','active','past_due','unpaid','paused','incomplete')
            OR entitlement_state IN ('active','grace')
            OR (cancel_at_period_end AND subscription_state NOT IN ('canceled','incomplete_expired')))"""
KEEP=["core.users","public.pricing_credit_accounts","public.pricing_credit_lots",
      "public.pricing_credit_ledger_events","public.pricing_credit_reservations",
      "public.payment_wallet_orders","public.payment_gateway_customers",
      "public.payment_gateway_checkout_sessions","public.apple_iap_transactions",
      "public.google_play_iap_purchases","public.pricing_plan_prices","public.pricing_credit_packs"]
AFFECTED=["public.payment_plan_subscriptions","public.billing_entitlements","public.pricing_user_entitlements"]
async def checks(conn,uid):
    rows=await conn.fetch("SELECT *,current_period_end<now() AS period_ended FROM public.payment_plan_subscriptions WHERE user_id=$1 AND "+ACTIVE+" ORDER BY gateway_provider,plan_code",uid)
    sig=sorted((r["gateway_provider"],r["plan_code"],r["period_ended"]) for r in rows)
    need(sig==EXPECTED and all(r["subscription_state"]=="active" and r["entitlement_state"]=="active" for r in rows),"TARGET_SUBSCRIPTION_SET_DRIFT")
    ent=await p.fetch_effective_billing_entitlement(conn,user_id=uid)
    need(ent is not None and ent["plan_code"]=="pro_monthly_v1" and p._entitlement_provider(ent)=="stripe","TARGET_ENTITLEMENT_DRIFT")
    need(await conn.fetchval("SELECT count(*) FROM public.billing_entitlements WHERE user_id=$1",uid)==1,"TARGET_ENTITLEMENT_NOT_UNIQUE")
    need(not await conn.fetchval("SELECT count(*) FROM public.pricing_credit_reservations WHERE user_id=$1 AND status='reserved'",uid),"TARGET_ACTIVE_RESERVATION")
    need(not await conn.fetchval("SELECT count(*) FROM public.payment_gateway_checkout_sessions WHERE user_id=$1 AND mode='subscription' AND status IN ('created','open')",uid),"TARGET_OPEN_SUBSCRIPTION_CHECKOUT")
    return rows,ent
async def verify_provider(conn,uid,rows):
    gw=StripeGateway()
    need(gw.is_enabled() and p._stripe_live(gw),"LIVE_GATEWAY_NOT_ENABLED")
    acct=await gw._request("GET","/v1/account")
    need(acct.get("id")=="acct_1TIIxvPA22bn06oY" and acct.get("charges_enabled") is True,"LIVE_ACCOUNT_DRIFT")
    for row in rows:
        if row["gateway_provider"]!="stripe":continue
        try:await gw.retrieve_subscription(str(row["gateway_subscription_id"]))
        except StripeGatewayError as e:
            need(str(e).startswith("stripe_http_404:"),"STRIPE_REFERENCE_LOOKUP_NOT_404")
        else:raise RuntimeError("STRIPE_SUBSCRIPTION_NOW_EXISTS")
    customers=await conn.fetch("SELECT gateway_customer_id,gateway_provider,is_default FROM public.payment_gateway_customers WHERE user_id=$1",uid)
    need(not customers or (len(customers)==1 and customers[0]["gateway_provider"]=="stripe" and customers[0]["is_default"]),"TARGET_CUSTOMER_MAPPING_REVIEW")
    default=str(customers[0]["gateway_customer_id"]) if customers else None
    historical={str(r["gateway_customer_id"] or "") for r in rows if r["gateway_provider"]=="stripe"}
    found=set()
    for cid in historical|({default} if default else set()):
        need(cid.startswith("cus_"),"TARGET_CUSTOMER_REFERENCE_FORMAT")
        try: remote=await gw.retrieve_customer(cid)
        except StripeGatewayError as exc:
            need(str(exc).startswith("stripe_http_404:") and cid!=default,"TARGET_DEFAULT_CUSTOMER_NOT_VERIFIED")
            continue
        need(remote.get("id")==cid and remote.get("livemode") is True and not remote.get("deleted"),"TARGET_CUSTOMER_IDENTITY_REVIEW")
        owner=str((remote.get("metadata") or {}).get("df_user_id") or "")
        need(not owner or owner==str(uid),"TARGET_CUSTOMER_OWNER_MISMATCH")
        found.add(cid)
        subs=await gw.list_customer_subscriptions(cid)
        opens=await gw.list_open_checkout_sessions(cid)
        need(isinstance(subs.get("data"),list) and not subs.get("has_more") and
             all(x.get("status") in {"canceled","incomplete_expired"} for x in subs["data"]),"TARGET_LIVE_SUBSCRIPTIONS_EXIST")
        need(isinstance(opens.get("data"),list) and not opens.get("has_more") and
             not any(x.get("mode")=="subscription" for x in opens["data"]),"TARGET_LIVE_CHECKOUT_EXISTS")
    if not default:
        need(not found,"TARGET_EXISTING_LIVE_CUSTOMER_WITHOUT_MAPPING")
        return "NO_EXISTING_MAPPING"
    need(default in found,"TARGET_DEFAULT_CUSTOMER_NOT_VERIFIED")
    return "VERIFIED_LIVE_CUSTOMER"
async def digest(conn,uid,others=False):
    tables=AFFECTED if others else KEEP
    out={}
    for tab in tables:
        sql="SELECT count(*) AS n,md5(coalesce(string_agg(h,'' ORDER BY h),'')) AS digest FROM (SELECT md5(row_to_json(t)::text) h FROM "+tab+" t"
        args=[]
        if others:
            sql+=" WHERE user_id IS DISTINCT FROM $1";args=[uid]
        rec=await conn.fetchrow(sql+") f",*args)
        out[tab]=dict(rec)
    return out
async def snapshot(conn,uid):
    rec=await p.fetch_credit_account(conn,user_id=uid)
    need(rec is not None,"TARGET_CREDIT_ACCOUNT_MISSING")
    overview=await p.fetch_pricing_account_overview(conn,user_id=uid)
    lots=p._as_dict_deep_loose(overview.get("lots_json")) if overview else {}
    need("total_spendable" in lots,"CANONICAL_LOTS_BALANCE_MISSING")
    return {"legacy_balance":str(rec["balance_credits"]),"legacy_reserved":str(rec["reserved_credits"]),
        "spendable":str(lots["total_spendable"]),
        "lots":fp(lots)}
async def main():
    pool=await ensure_db_pool()
    try:
        async with pool.acquire() as conn:
            tr=conn.transaction(isolation="serializable",readonly=(MODE=="preflight"))
            await tr.start()
            try:
                users=await conn.fetch("SELECT id FROM core.users WHERE lower(full_name)=lower($1)"+(" FOR UPDATE" if MODE!="preflight" else ""),NAME)
                need(len(users)==1,"TARGET_ACCOUNT_NOT_UNIQUE");uid=users[0]["id"]
                if MODE!="preflight":
                    await p._lock_subscription_checkout(conn,uid)
                    # Lock only the approved account's rows, no global writes.
                    for tab in AFFECTED:
                        await conn.fetch("SELECT user_id FROM "+tab+" WHERE user_id=$1 FOR UPDATE",uid)
                rows,ent=await checks(conn,uid)
                target_signature=fp([str(uid),sorted(str(r["gateway_subscription_id"]) for r in rows)])
                need(MODE=="preflight" or target_signature==SIGNATURE,"TARGET_IDENTITY_CHANGED")
                mapping=await verify_provider(conn,uid,rows)
                credit=await snapshot(conn,uid)
                if MODE=="preflight":
                    await tr.rollback()
                    print("RESULT="+json.dumps({"mode":MODE,"customer_mapping":mapping,
                          "target_subscriptions":3,"target_signature":target_signature,"spendable_credits":credit["spendable"]}),flush=True)
                    return
                before=await digest(conn,uid);other_before=await digest(conn,uid,True)
                previous=ent["metadata_json"]
                prior_count=await conn.fetchval("SELECT count(*) FROM public.payment_plan_subscriptions WHERE user_id=$1",uid)
                for row in rows:
                    submd=p._as_dict_deep_loose(row["metadata_json"])
                    need(MARK not in submd,"TARGET_ALREADY_MARKED")
                    submd[MARK]={"previous_subscription_state":row["subscription_state"],
                        "previous_entitlement_state":row["entitlement_state"],
                        "previous_cancel_at_period_end":row["cancel_at_period_end"],
                        "previous_canceled_at":str(row.get("canceled_at")) if row.get("canceled_at") else None,
                        "reason":"Owner confirmed this historical subscription was a test"}
                    result=await conn.execute("""UPDATE public.payment_plan_subscriptions
                        SET subscription_state='canceled',entitlement_state='inactive',
                            cancel_at_period_end=false,metadata_json=$3::jsonb,updated_at=now()
                        WHERE user_id=$1 AND gateway_subscription_id=$2 AND subscription_state='active'
                          AND entitlement_state='active'""",uid,row["gateway_subscription_id"],json.dumps(submd,default=str))
                    need(result=="UPDATE 1","TARGET_SUBSCRIPTION_ROW_UPDATE_COUNT")
                result=await conn.execute("""UPDATE public.billing_entitlements
                    SET source='manual',metadata_json=$2::jsonb,updated_at=now()
                    WHERE user_id=$1 AND id=$3 AND plan_code='pro_monthly_v1'""",uid,md_retired(previous,"preserve_current_plan"),ent["id"])
                need(result=="UPDATE 1","TARGET_BILLING_ENTITLEMENT_UPDATE_COUNT")
                legacy=await conn.fetch("SELECT metadata_json FROM public.pricing_user_entitlements WHERE user_id=$1",uid)
                need(len(legacy)<=1,"TARGET_LEGACY_ENTITLEMENT_NOT_UNIQUE")
                if legacy:
                    result=await conn.execute("UPDATE public.pricing_user_entitlements SET metadata_json=$2::jsonb WHERE user_id=$1",uid,md_retired(legacy[0]["metadata_json"],"preserve_current_tier"))
                    need(result=="UPDATE 1","TARGET_LEGACY_ENTITLEMENT_UPDATE_COUNT")
                row,newent,provider,sources=await p._resolve_billing_subscription(conn,user_id=uid)
                need(row is None and provider is None and not sources,"TARGET_AUTHORITY_NOT_CLEARED")
                need(newent["plan_code"]==ent["plan_code"] and newent["tier_code"]==ent["tier_code"] and
                    newent["included_credits_total"]==ent["included_credits_total"] and
                    newent["included_credits_remaining"]==ent["included_credits_remaining"],"TARGET_ENTITLEMENT_OR_CREDITS_DRIFT")
                await p._assert_new_stripe_subscription_allowed(conn,user_id=uid)
                need(await conn.fetchval("SELECT count(*) FROM public.payment_plan_subscriptions WHERE user_id=$1",uid)==prior_count,"SUBSCRIPTION_HISTORY_COUNT_DRIFT")
                need(await digest(conn,uid)==before and await digest(conn,uid,True)==other_before,"UNRELATED_OR_FINANCIAL_ROW_DRIFT")
                need(await snapshot(conn,uid)==credit,"TARGET_CREDIT_BALANCE_DRIFT")
                if MODE=="rehearse":await tr.rollback()
                else:await tr.commit()
                print("RESULT="+json.dumps({"mode":MODE,"target_subscriptions_retired":3,
                  "current_plan_preserved":ent["plan_code"],"spendable_credits":credit["spendable"],
                  "credit_rows_unchanged":True,"other_accounts_unchanged":True,
                  "checkout_guard":"PASS","customer_mapping":mapping}),flush=True)
            except BaseException:
                try:await tr.rollback()
                except Exception:pass
                raise
    finally:await pool.close()
try:asyncio.run(main())
except Exception as exc:
    message=str(exc)
    print("PROBE_BLOCKED="+(message if message.isupper() and len(message)<120 else type(exc).__name__),flush=True)
    raise SystemExit(1)
'''
def need(ok,code):
    if not ok:raise RuntimeError(code)
def emit(k,v="PASS"):
    print(k+"="+(v if isinstance(v,str) else json.dumps(v,sort_keys=True)),flush=True)
def selftest():
    compile(PROBE,"<account retirement>","exec")
    need(len(EXPECTED)==3 and len(set(EXPECTED))==3,"EXACT_TARGET_POLICY")
    for forbidden in ("DELETE FROM","TRUNCATE","INSERT INTO","UPDATE public.pricing_credit","create_customer(","create_subscription_checkout_session("):
        need(forbidden not in PROBE,"FORBIDDEN_MUTATION")
    need("MODE==\"rehearse\":await tr.rollback()" in PROBE and "await snapshot(conn,uid)==credit" in PROBE and "await digest(conn,uid,True)==other_before" in PROBE,"TRANSACTION_SAFETY_POLICY")
    # Exercise real metadata transformation without access to provider or DB.
    from types import SimpleNamespace
    tree=ast.parse(PROBE)
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in ("need","md_retired")]
    ns={"json":json,"MARK":MARK,"p":SimpleNamespace(_as_dict_deep_loose=lambda x:dict(x))}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"<metadata tests>","exec"),ns)
    old={"gateway_provider":"stripe","gateway_subscription_id":"sub_test","source":"stripe_subscription",
         "pending_change":{"target_plan_code":"free"},"nonbilling":{"retain":True}}
    new=json.loads(ns["md_retired"](old,"preserve_current_plan"))
    need(new["source"]=="manual" and "gateway_provider" not in new and "gateway_subscription_id" not in new
        and "pending_change" not in new and new["nonbilling"]==old["nonbilling"]
        and new[MARK]["previous_metadata"]==old,"METADATA_HISTORY_TEST")
    try:ns["md_retired"](new,"repeat")
    except RuntimeError as exc:need(str(exc)=="ALREADY_RETIRED_REVIEW","REPEAT_MARKER_TEST")
    else:raise RuntimeError("REPEAT_MARKER_NOT_REJECTED")
    emit("TEST_ACCOUNT_METADATA_AND_SCOPE_TEST")
    emit("ACTIVATION_RECONCILIATION_SELF_TEST")
def account_probe(a,cid,mode,root,signature=None):
    code="MODE="+repr(mode)+"\nNAME="+repr(EXPECTED_NAME)+"\nMARK="+repr(MARK)+"\nEXPECTED="+repr(EXPECTED)+"\nSIGNATURE="+repr(signature)+"\n"+PROBE
    cp=subprocess.run([*a["D"],"exec","-i",cid,"python","-"],input=code.encode(),capture_output=True,timeout=240)
    (root/("private-"+mode+".log")).write_bytes(cp.stdout+b"\n"+cp.stderr)
    blocked=[x for x in cp.stdout.decode(errors="replace").splitlines() if x.startswith("PROBE_BLOCKED=")]
    if cp.returncode:
        if blocked:print(blocked[-1],flush=True)
        raise RuntimeError("ACCOUNT_"+mode.upper()+"_FAILED")
    found=[x for x in cp.stdout.decode().splitlines() if x.startswith("RESULT=")]
    need(len(found)==1,"ACCOUNT_PROBE_RESULT_MISSING")
    out=json.loads(found[0].split("=",1)[1]);need(out["mode"]==mode,"ACCOUNT_PROBE_MODE")
    emit("TARGET_"+mode.upper(),{k:v for k,v in out.items() if k!="target_signature"})
    return out
def activate(dev_receipt):
    need(socket.gethostname().split(".")[0]=="desifaces-clean-os-20261110","WRONG_HOST")
    need(os.environ.get("DF_PROD_TEST_SUBSCRIPTIONS_RETIRE_APPROVED")=="confirmed","OWNER_APPROVAL_REQUIRED")
    a=runpy.run_path(str(HERE/"activate-production-stripe.py"))
    a["clone_spec"].__globals__["IMAGE"]=IMAGE
    a["verify_source"].__globals__["SOURCE"]=SOURCE
    j=a["readj"](a["JOURNAL"]);prod=a["readj"](QUAL);dev=a["readj"](dev_receipt)
    need(prod["image"]==IMAGE and dev["image"]==DEV_IMAGE and prod["source_blobs"]==dev["source_blobs"]==SOURCE
         and prod["boundary_tests"]==dev["boundary_tests"]=="PASS" and prod["parent_image"]==PARENT,"QUALIFIED_IMAGE_OR_SOURCE_DRIFT")
    old=a["inspect"](a["PRICING"]);oldid=old["Id"]
    ids={n:r["id"] for n,r in j["new"].items()}|j["data_ids"]
    need(j["phase"]=="ACTIVE" and len(ids)==29 and ids==a["live_set"]() and old["Image"]==PARENT and prod["parent_container"]==oldid,"ACTIVE_RELEASE_DRIFT")
    need(a["inspect"](IMAGE)["Id"]==IMAGE,"CANDIDATE_IMAGE_MISSING")
    spec,port,restart=a["clone_spec"](old,j["network"],{})
    need(a["env_of"](old)==dict(x.split("=",1) for x in spec["Env"]),"PRICING_ENV_DRIFT")
    original=a["run"]("sudo","-n","cat",a["NGINX"])
    target=a["run"]("sudo","-n","readlink","-f",a["NGINX"]).decode().strip()
    need(target==j["nginx_real_path"] and a["sha"](original)==j["active_ingress_sha256"],"INGRESS_DRIFT")
    maint,_=a["make_ingress"](original.decode(),port)
    root=Path(tempfile.mkdtemp(prefix="desifaces-subscription-authority-activation-",dir=HOME))
    emit("ACTIVATION_DIRECTORY",str(root))
    original_path=root/"original.conf";original_path.write_bytes(original)
    maint_path=root/"maintenance.conf";maint_path.write_text(maint)
    (root/"original-release-journal.json").write_bytes(a["JOURNAL"].read_bytes())
    # No mutation or interruption if the approved account/customer does not pass.
    pre=account_probe(a,oldid,"preflight",root)
    a["wait_routes"]();a["fresh_guard"]()
    backup=a["backup"](root);need(a["live_set"]()==ids,"BASELINE_CHANGED_AFTER_BACKUP")
    nonce=secrets.token_hex(8)
    newname="df-subscription-next-"+nonce;oldname="df-subscription-rollback-"+nonce
    state={"phase":"BACKED_UP","backup_sha256":backup,"old_id":oldid,"old_name":oldname,"new_id":None,"target":EXPECTED_NAME,"image":IMAGE}
    def save(phase):
        state["phase"]=phase;a["writej"](root/"activation-receipt.json",state)
    save("BACKED_UP")
    new=None;maintenance=False;attempted=False
    try:
        new=a["create"](newname,spec);state["new_id"]=new;save("STAGED")
        nc=a["inspect"](new);need(nc["Image"]==IMAGE and not nc["State"]["Running"],"STAGING_IDENTITY")
        pids=a["nginx_workers"]();maintenance=True;save("ENTERING_MAINTENANCE")
        a["install_ingress"](maint_path,target,nonce);a["wait_routes"](True);a["drain"](pids);a["wait_routes"](True);a["fresh_guard"]()
        fin=a["fingerprint"]()
        need(a["live_set"]()==ids,"LIVE_SET_DRIFT")
        a["docker"]("stop","--time","25",oldid,timeout=55)
        a["docker"]("rename",oldid,oldname);a["docker"]("rename",new,a["PRICING"]);a["docker"]("start",new)
        a["wait_pricing"](new,port);a["verify_source"](new)
        need(a["env_of"](a["inspect"](new))==a["env_of"](old),"PAYMENT_CONFIG_CHANGED")
        need(a["fingerprint"]()==fin,"FINANCIAL_DRIFT_AT_STARTUP")
        rehearsal=account_probe(a,new,"rehearse",root,pre["target_signature"])
        need(rehearsal["spendable_credits"]==pre["spendable_credits"],"CREDIT_DRIFT_BEFORE_ACTIVATION")
        need(a["fingerprint"]()==fin,"REHEARSAL_NOT_ROLLED_BACK")
        expected=dict(ids);expected[a["PRICING"]]=new
        need(a["live_set"]()==expected,"CANONICAL_SET_DRIFT")
        policy=restart.get("Name") or "no"
        if policy=="on-failure" and restart.get("MaximumRetryCount"):policy+=":"+str(restart["MaximumRetryCount"])
        a["docker"]("update","--restart",policy,new)
        # Persist the new runtime identity before account transaction; original
        # receipt remains a historical record, not rewritten.
        j["new"][a["PRICING"]]["id"]=new
        j["subscription_authority_activation"]={"receipt":str(root/"activation-receipt.json"),"image":IMAGE,"previous_pricing_id":oldid}
        a["writej"](a["JOURNAL"],j)
        save("ACCOUNT_TRANSACTION_PENDING");attempted=True
        result=account_probe(a,new,"apply",root,pre["target_signature"])
        state["account_result"]=result;save("ACCOUNT_TRANSACTION_COMMITTED")
        a["install_ingress"](original_path,target,nonce);a["wait_routes"]()
        need(a["live_set"]()==expected,"FINAL_CANONICAL_SET_DRIFT")
        need(a["status_http"]("https://api.desifaces.ai/pricing/api/payments/overview",host="api.desifaces.ai") in {"401","403"},"PUBLIC_AUTH_REJECTION")
        save("ACTIVE")
        emit("SUBSCRIPTION_AUTHORITY_ACTIVATION");emit("PRODUCTION_RUNNING_CONTAINER_COUNT","29")
        emit("ACTIVATION_RECEIPT",str(root/"activation-receipt.json"));emit("STRIPE_WRITE_OR_PAYMENT","NO")
    except BaseException:
        errors=[]
        # Account commit may have succeeded even if SSH/docker output was lost.
        # Never revert live DB or undo financial history. Keep qualified pricing
        # after transaction attempt, restore traffic, and require receipt review.
        if not attempted:
            try:
                if new:
                    if a["inspect"](new)["State"]["Running"]:a["docker"]("stop","--time","10",new)
                    a["docker"]("rm",new)
                prev=a["inspect"](oldid)
                if prev["Name"]!="/"+a["PRICING"]:a["docker"]("rename",oldid,a["PRICING"])
                if not a["inspect"](oldid)["State"]["Running"]:a["docker"]("start",oldid)
                a["wait_pricing"](oldid,port);need(a["live_set"]()==ids,"ROLLBACK_SET")
                a["writej"](a["JOURNAL"],a["readj"](root/"original-release-journal.json"))
            except Exception:errors.append("ORIGINAL_PRICING_RECOVERY")
        if maintenance:
            try:a["install_ingress"](original_path,target,nonce);a["wait_routes"]()
            except Exception:errors.append("INGRESS_RECOVERY")
        state["errors"]=errors
        save("REVIEW_ACCOUNT_TRANSACTION" if attempted else ("ROLLBACK_REVIEW" if errors else "ROLLED_BACK"))
        emit("RECOVERY_RECEIPT",str(root/"activation-receipt.json"))
        emit("ROLLBACK",errors or ("REVIEW_ACCOUNT_TRANSACTION" if attempted else "PASS"))
        raise
def main():
    os.umask(0o077)
    p=argparse.ArgumentParser();p.add_argument("--self-test",action="store_true");p.add_argument("--apply",action="store_true");p.add_argument("--dev-receipt",type=Path)
    args=p.parse_args();selftest()
    if args.self_test:return
    need(args.apply and args.dev_receipt,"EXPLICIT_APPLY_REQUIRED")
    def interrupted(*_):raise RuntimeError("INTERRUPTED")
    signal.signal(signal.SIGTERM,interrupted);signal.signal(signal.SIGHUP,interrupted)
    with (HOME/".desifaces-stripe-cutover.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);activate(args.dev_receipt)
if __name__=="__main__":
    try:main()
    except Exception as e:
        s=str(e);emit("ACTIVATION_BLOCKED",s if re.fullmatch("[A-Z0-9_:./-]+",s) else type(e).__name__);raise SystemExit(1)
