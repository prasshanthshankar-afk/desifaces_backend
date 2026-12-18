#!/usr/bin/env python3
"""Director-only checkpoint connection policy. Never change database-wide/role
settings. Only remove an explicit read-only client option that contradicts
the already working DEV Director's write contract. Probe uses SELECT only."""
import json
import re
from urllib.parse import urlsplit, urlunsplit, unquote_plus, quote_plus

ROLES=("df-svc-director","df-svc-director-worker")
MODEL="DF_DIRECTOR_LLM_MODEL"
KEY="OPENAI_API_KEY"
ENV_KEYS={MODEL,KEY,"PGOPTIONS","DATABASE_URL"}
# libpq PostgreSQL startup options: -c name=value, -cname=value,
# --name=value. Preserve all unrelated option bytes, including escaping.
READ_ONLY=re.compile(r"(?<!\S)(?:-c\s*default_transaction_read_only|--default[-_]transaction[-_]read[-_]only)=(?:on|true|yes|1)(?=\s|$)",re.I)

def require(ok,code):
    if not ok:raise RuntimeError(code)

def strip_read_only(options):
    if not options:return options
    # Accept only exact self-contained option tokens. Reject unknown syntax.
    amended=READ_ONLY.sub("",options)
    if re.search(r"default[-_]transaction[-_]read[-_]only",amended,re.I):
        # An explicit false setting is safe; other spellings need review.
        safe=re.sub(r"(?<!\S)(?:-c\s*default_transaction_read_only|--default[-_]transaction[-_]read[-_]only)=(?:off|false|no|0)(?=\s|$)","",amended,flags=re.I)
        require(not re.search(r"default[-_]transaction[-_]read[-_]only",safe,re.I),"UNRECOGNIZED_READ_ONLY_CLIENT_OPTION")
    return amended.strip() if amended!=options else options

def strip_url_read_only(url):
    u=urlsplit(url)
    require(u.scheme in ("postgres","postgresql") and u.hostname and u.username and u.path=="/desifaces","DIRECTOR_DATABASE_URL_AUTHORITY")
    args=[];changed=False
    for item in u.query.split("&"):
        key,eq,val=item.partition("=")
        if unquote_plus(key)=="options" and eq:
            decoded=unquote_plus(val);next_value=strip_read_only(decoded)
            if next_value!=decoded:
                changed=True
                if next_value:args.append(key+"="+quote_plus(next_value))
                continue
        args.append(item)
    return urlunsplit((u.scheme,u.netloc,u.path,"&".join(args),u.fragment)) if changed else url

def connection_delta(env):
    delta={}
    old=env.get("PGOPTIONS","")
    new=strip_read_only(old)
    if new!=old:delta["PGOPTIONS"]=new
    old=env["DATABASE_URL"];new=strip_url_read_only(old)
    if new!=old:delta["DATABASE_URL"]=new
    return delta

# No DDL, job claim, application lifespan, provider calls or writes. Inspect the
# same pool constructors used by app.worker and the HTTP API.
PROBE=r"""
import asyncio,json
from app.db import open_business_pool,open_checkpoint_pool,close_pools
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

SQL = '''SELECT current_setting('transaction_read_only')='off' AS transaction_writable,
 current_setting('default_transaction_read_only')='off' AS default_writable,
 NOT pg_is_in_recovery() AS primary,
 current_database()='desifaces' AS database_match,
 host(inet_server_addr()) AS server_ip,
 (SELECT source FROM pg_settings WHERE name='default_transaction_read_only') AS setting_source'''
TABLES=('checkpoint_migrations','checkpoints','checkpoint_blobs','checkpoint_writes')
async def main():
    try:
        business = await open_business_pool()
        checkpoint = await open_checkpoint_pool()
        async with business.acquire() as c:
            b=dict(await c.fetchrow(SQL))
            b['queue_access']=bool(await c.fetchval("SELECT has_table_privilege(current_user,'public.v3_director_runs','SELECT') AND has_table_privilege(current_user,'public.v3_director_runs','UPDATE') AND has_table_privilege(current_user,'public.v3_director_runs','INSERT')"))
        async with checkpoint.connection() as c:
            async with c.cursor() as cur:
                await cur.execute(SQL)
                p=dict(await cur.fetchone())
                await cur.execute("SELECT has_schema_privilege(current_user,current_schema(),'CREATE') AS allowed")
                p['schema_create']=bool((await cur.fetchone())['allowed'])
                tables={}
                for name in TABLES:
                    await cur.execute("SELECT to_regclass(%s) IS NOT NULL AS present",(name,))
                    present=bool((await cur.fetchone())['present'])
                    writable=False
                    if present:
                        await cur.execute("SELECT has_table_privilege(current_user,%s,'SELECT') AND has_table_privilege(current_user,%s,'INSERT') AND has_table_privilege(current_user,%s,'UPDATE') AND has_table_privilege(current_user,%s,'DELETE') AS allowed",(name,)*4)
                        writable=bool((await cur.fetchone())['allowed'])
                    tables[name]={'present':present,'writable':writable}
                p['tables']=tables
                p['migrations_match']=False
                if tables['checkpoint_migrations']['present']:
                    await cur.execute("SELECT v FROM checkpoint_migrations ORDER BY v")
                    versions=[r['v'] for r in await cur.fetchall()]
                    p['migrations_match']=versions==list(range(len(AsyncPostgresSaver.MIGRATIONS)))
        print(json.dumps({'business':b,'checkpoint':p}))
    finally:
        await close_pools()
asyncio.run(main())
"""

def is_ready(result,ip=None):
    for role in ("business","checkpoint"):
        p=result[role]
        if not all(p.get(k) is True for k in ("transaction_writable","default_writable","primary","database_match")):return False
        if ip is not None and p.get("server_ip")!=ip:return False
    p=result["checkpoint"]
    return (result["business"].get("queue_access") is True and p.get("schema_create") is True
            and p.get("migrations_match") is True
            and set(p.get("tables",{}))=={"checkpoint_migrations","checkpoints","checkpoint_blobs","checkpoint_writes"}
            and all(x.get("present") is True and x.get("writable") is True for x in p["tables"].values()))

def public_result(result):
    # No address, username, connection strings, checkpoint payloads or secrets.
    return {n:{k:v for k,v in p.items() if k!="server_ip"} for n,p in result.items()}
def self_test():
    assert strip_read_only("-c default_transaction_read_only=on -c statement_timeout=5000")=="-c statement_timeout=5000"
    assert strip_read_only("-cdefault_transaction_read_only=true")==""
    assert strip_read_only("--default-transaction-read-only=yes -c x=y")=="-c x=y"
    assert strip_read_only("-c default_transaction_read_only=off")=="-c default_transaction_read_only=off"
    assert strip_read_only("-c statement_timeout=5000")=="-c statement_timeout=5000"
    before="postgresql://user:pass@desifaces-db:5432/desifaces?sslmode=require&options=-c+default_transaction_read_only%3Don+-c+statement_timeout%3D5000"
    assert strip_url_read_only(before)=="postgresql://user:pass@desifaces-db:5432/desifaces?sslmode=require&options=-c+statement_timeout%3D5000"
    assert connection_delta({"DATABASE_URL":"postgresql://u:p@desifaces-db/desifaces","PGOPTIONS":"-c default_transaction_read_only=on"})=={"PGOPTIONS":""}
    try:strip_read_only("-c default_transaction_read_only=maybe")
    except RuntimeError:pass
    else:raise AssertionError("unknown setting accepted")
    compile(PROBE,"checkpoint_probe","exec")
    print("DIRECTOR_CHECKPOINT_CONTRACT_TESTS=PASS",flush=True)
if __name__=="__main__":self_test()
