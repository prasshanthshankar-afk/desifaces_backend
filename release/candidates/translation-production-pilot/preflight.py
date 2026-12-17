#!/usr/bin/env python3
"""Read-only host compatibility gate for a production-pilot candidate.

No service replacement, provider calls, database writes, or secret output.
"""
import hashlib
import json
import subprocess
from pathlib import Path
import sys
import socket

ROOT=Path(__file__).resolve().parent
HOST=socket.gethostname().split(".")[0]
DEV=HOST=="desifaces-dev"
PROD=HOST=="desifaces-clean-os-20261110"
if not (DEV or PROD):
    raise SystemExit("UNRECOGNIZED_HOST")
D=["docker"] if DEV else ["sudo","-n","docker"]
def run(*args, data=None, required=True):
    p=subprocess.run(args,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode and required:
        raise RuntimeError(f"COMMAND_FAILED:{args[0]}:{p.returncode}")
    return p.stdout if p.returncode==0 else None
def inspect(n):
    return json.loads(run(*D,"inspect",n))[0]
def env(n):
    return dict(x.split("=",1) for x in inspect(n)["Config"].get("Env",[]) if "=" in x)
keys=("OPENAI_API_KEY","AZURE_OPENAI_KEY","SARVAM_API_KEY","AZURE_TRANSLATOR_KEY",
      "AZURE_TRANSLATOR_REGION","GOOGLE_CLOUD_TRANSLATION_API_KEY",
      "AZURE_STORAGE_CONNECTION_STRING","DF_NOTIFICATIONS_BEARER","SVC_TO_SVC_BEARER")
def print_config(names):
    es={n:env(n) for n in names}
    for key in keys:
        authorities=[n for n,e in es.items() if e.get(key,"").strip()]
        variants=len({es[n][key] for n in authorities})
        print("CONFIG_PRESENCE="+json.dumps({"key":key,"services":authorities,"distinct_nonempty_values":variants}))
def db_inventory(name):
    q="""
BEGIN READ ONLY;
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '8s';
SELECT table_schema||'.'||table_name
FROM information_schema.tables
WHERE table_type='BASE TABLE'
AND (table_name ILIKE '%translation%' OR table_name ILIKE '%locale%')
ORDER BY 1;
ROLLBACK;
"""
    command=[*D,"exec","-i",name,"sh","-c",
             'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"']
    tables=run(*command,data=q.encode()).decode().splitlines()
    print("TRANSLATION_SCHEMA_TABLES="+json.dumps(tables))
    # Catalog/provider metadata count only; no customer row or content.
    count_sql=["BEGIN READ ONLY;","SET LOCAL lock_timeout = '2s';",
               "SET LOCAL statement_timeout = '8s';"]
    import re
    for t in tables:
        if not re.fullmatch(r"[a-z_][a-z_0-9]*\.[a-z_][a-z_0-9]*",t):
            raise RuntimeError("UNEXPECTED_TABLE_NAME")
        if any(k in t for k in ("route","provider","locale","direction","catalog")) and not any(k in t for k in ("batch","turn","job","audit","event","request","history","user")):
            count_sql.append(f"SELECT '{t}', count(*) FROM {t};")
    count_sql.append("ROLLBACK;")
    print("TRANSLATION_CONFIGURATION_COUNTS="+json.dumps(run(*command,data="\n".join(count_sql).encode()).decode().splitlines()))
if DEV:
    subprocess.run([sys.executable,str(ROOT/"test_policy.py")],check=True)
    expected=json.loads((ROOT/"baseline-sha256.json").read_text())
    mismatch=[]
    for n in ("df-svc-audio","df-svc-translation-worker"):
        for rel,checksum in expected.items():
            b=run(*D,"exec",n,"cat","/app/app/"+rel,required=False)
            actual=hashlib.sha256(b).hexdigest() if b is not None else None
            ok=actual==checksum
            print("EXACT_RUNTIME_BASELINE="+json.dumps({"service":n,"file":rel,"match":ok,"actual_sha256":actual}))
            if not ok:mismatch.append((n,rel))
    print_config(["df-svc-audio","df-svc-translation-worker","df-svc-director"])
    db_inventory("desifaces-db")
    if mismatch:
        print("CANDIDATE_BASELINE_PARITY=FAIL")
        sys.exit(1)
    print("CANDIDATE_BASELINE_PARITY=PASS")
else:
    plan=Path.home()/"desifaces-prod-app-staging-jih_z0hd/candidate-manifest.json"
    manifest=json.loads(plan.read_text())
    routes=manifest["production_routes"]
    for n,cid in manifest["production_container_ids"].items():
        if inspect(n)["Id"]!=cid:
            raise RuntimeError("PRODUCTION_CONTAINER_DRIFT:"+n)
    print_config(sorted(set(routes.values())))
    db_inventory("df-pg-recovery-stage")
    # Identify actual Piku endpoint signatures without sending a user request.
    assistant=routes.get("assistant")
    if assistant:
        code="""import urllib.request,json
try:
 d=json.load(urllib.request.urlopen('http://127.0.0.1:8012/openapi.json',timeout=5))
 print(json.dumps({k:sorted(v) for k,v in d.get('paths',{}).items()}))
except Exception: print('UNAVAILABLE')
"""
        evidence=run(*D,"exec",assistant,"python","-c",code,required=False)
        print("PIKU_OPENAPI_PATHS="+(evidence.decode().strip() if evidence else "UNAVAILABLE"))
    # Avoid ingesting or echoing nginx credentials/config. Extract only
    # canonical vhosts and upstream authorities from the full effective config.
    config=run("sudo","-n","nginx","-T",required=False)
    if config:
        import re
        for line in config.decode(errors="replace").splitlines():
            if re.search(r"server_name\s+.*(?:web|api)\.desifaces\.ai",line):
                print("NGINX_VHOST="+",".join(re.findall(r"(?:web|api)\.desifaces\.ai",line)))
            elif re.search(r"^\s*proxy_pass\s+https?://",line):
                from urllib.parse import urlsplit
                value=line.strip().split()[1].rstrip(";")
                try:
                    u=urlsplit(value)
                    if u.hostname and re.fullmatch(r"[A-Za-z0-9_.-]+",u.hostname):
                        print("NGINX_UPSTREAM_AUTHORITY="+u.hostname+(":"+str(u.port) if u.port else ""))
                except ValueError:pass
    else:
        print("NGINX_EFFECTIVE_CONFIG=UNAVAILABLE")
    print("PRODUCTION_DEPLOYMENT=NOT_STARTED")
print("PROVIDER_CALLS=NO")
print("LIVE_DATABASE_MODIFIED=NO")
