#!/usr/bin/env python3
"""Export public routing and explicitly allowlisted non-secret settings only."""
import json, re, socket, subprocess
from urllib.parse import urlsplit

if socket.gethostname().split(".")[0]!="desifaces-dev":
    raise SystemExit("DEV_REQUIRED")
CODE=r"""
import asyncio,asyncpg,hashlib,inspect,json,os
from pathlib import Path
from desifaces_shared.v3 import translation_route_contract as contract
from app.services.dev_provider_translation import resolve_approved_translation_route

async def main():
    sha=hashlib.sha256(Path(inspect.getfile(contract)).read_bytes()).hexdigest()
    assert sha=='86fc461d93c45d288199f9738f1ebc897fd40e8a07e11c0837d1b6a07819cb8e'
    pool=await asyncpg.create_pool(os.environ['DATABASE_URL'],min_size=1,max_size=2,
        server_settings={'default_transaction_read_only':'on','statement_timeout':'5000'})
    try:
        row=await resolve_approved_translation_route(pool,source_locale='en-US',target_locale='hi-IN')
        assert row['provider_code']=='sarvam' and row['model_code']=='mayura:v1'
        route={'source_locale':'en-US','target_locale':'hi-IN','provider':row['provider_code'],
               'model':row['model_code'],'provider_source_code':row['provider_source_code'],
               'provider_target_code':row['provider_target_code'],'approved':True,'enabled':True}
        print(json.dumps({'contract_sha256':sha,'route':route}))
    finally:await pool.close()
asyncio.run(main())
"""
r=subprocess.run(["docker","exec","-i","df-svc-audio","python","-c",CODE],capture_output=True,check=True,timeout=30)
export=json.loads(r.stdout.decode().strip().splitlines()[-1])

# No tokens, DSNs, customer data, paths containing credentials, or pricing
# values are exported. This allowlist is for operational settings alone.
wanted={
    "df-svc-audio-worker":("AUDIO_STUDIO_TYPE",),
    "df-svc-fusion":("DF_OMNIHUMAN_SPEAKER_MASK_STRATEGY","HEYGEN_SUBMIT_PATH","SYNC_API_BASE_URL"),
    "df-svc-fusion-worker":("DF_OMNIHUMAN_SPEAKER_MASK_STRATEGY","HEYGEN_SUBMIT_PATH","SYNC_API_BASE_URL"),
    "df-web-dev":("NODE_OPTIONS",),
}
safe={}
for n,keys in wanted.items():
    cfg=json.loads(subprocess.check_output(["docker","inspect",n]))[0]
    e=dict(x.split("=",1) for x in cfg["Config"].get("Env",[]) if "=" in x)
    s={}
    for k in keys:
        v=e.get(k,"")
        if not v:continue
        ok=False
        if k=="AUDIO_STUDIO_TYPE":ok=bool(re.fullmatch(r"[A-Za-z0-9_-]{1,24}",v))
        elif k=="DF_OMNIHUMAN_SPEAKER_MASK_STRATEGY":ok=bool(re.fullmatch(r"[A-Za-z0-9_-]{1,40}",v))
        elif k=="HEYGEN_SUBMIT_PATH":ok=bool(re.fullmatch(r"/[A-Za-z0-9/_-]{1,80}",v))
        elif k=="SYNC_API_BASE_URL":
            u=urlsplit(v)
            ok=u.scheme=="https" and u.hostname in ("api.sync.so","api.sync.software","sync.so") and not u.username and not u.password and not u.query and not u.fragment and u.port in (None,443)
        elif k=="NODE_OPTIONS":ok=bool(re.fullmatch(r"--max-old-space-size(?:=| )\d{3,5}",v))
        if ok:s[k]=v
    safe[n]=s
export["operational_settings"]=safe
print(json.dumps(export))
