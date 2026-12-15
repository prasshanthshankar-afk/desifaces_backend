#!/usr/bin/env python3
"""DEV platform evidence inventory. No writes to application data or provider calls."""
import json
import socket
import subprocess
from pathlib import Path
import datetime
import os

def run(*args):
    p=subprocess.run(args,capture_output=True,text=True,timeout=30)
    if p.returncode: raise RuntimeError("command failed: "+args[0])
    return p.stdout

def inspect(name):
    return json.loads(run("docker","inspect",name))[0]

def main():
    if socket.gethostname().split(".")[0]!="desifaces-dev": raise SystemExit("DEV only")
    os.umask(0o077)
    failures=[]; evidence={}
    def check(name, fn):
        try:
            value=fn()
            evidence[name]={"status":"PASS","value":value}
            print(name+"=PASS "+str(value),flush=True)
        except Exception as exc:
            failures.append(name)
            evidence[name]={"status":"FAIL","reason":str(exc)}
            print(name+"=FAIL "+str(exc),flush=True)
    services=["core","face","audio","fusion","fusion-extension","pricing","dashboard","director","commerce","music","marketing"]
    workers=["face-worker","audio-worker","fusion-worker","fusion-extension-worker","fusion-extension-stitch-worker","director-worker","translation-worker","pricing-reservation-expirer","studio-coach-refresh-worker","dashboard-worker","commerce-worker","music-worker","marketing-worker","marketing-scheduler"]
    for name in ["df-web-dev","desifaces-db","desifaces-redis"]+["df-svc-"+x for x in services+workers]:
        def state(name=name):
            c=inspect(name); st=c["State"]
            result={"image":c["Image"],"started":st["StartedAt"],"restart_count":c["RestartCount"],"health":st.get("Health",{}).get("Status","no-probe"),"restart_policy":c["HostConfig"].get("RestartPolicy",{}).get("Name"),"oom":st.get("OOMKilled")}
            if not st["Running"] or result["health"] in ("unhealthy","starting"):
                raise RuntimeError(str(result))
            return result
        check("SERVICE_"+name,state)
    # Probe from web container itself, the actual internal network path.
    def web_get(service,path):
        js="""const [key,path]=process.argv.slice(1); const base=process.env[key]; if(!base)throw Error('missing base'); fetch(new URL(path,base),{signal:AbortSignal.timeout(10000)}).then(async r=>{if(!r.ok)throw Error('HTTP '+r.status);const body=await r.json();console.log(JSON.stringify(body))}).catch(e=>{console.error(e.message);process.exit(1)})"""
        return json.loads(run("docker","exec","df-web-dev","node","-e",js,service,path))
    for key in ["CORE","FACE","AUDIO","FUSION","FUSION_EXTENSION","DIRECTOR","PRICING","DASHBOARD"]:
        check("WEB_UPSTREAM_"+key,lambda key=key: (web_get(key+"_BASE_URL","/api/health"),"JSON")[1])
    def catalog(key,path,fields):
        p=web_get(key,path)
        rows=p if isinstance(p,list) else next((p[k] for k in fields if isinstance(p.get(k),list)),[])
        if not rows: raise RuntimeError("empty catalog")
        return len(rows)
    check("FACE_COUNTRIES",lambda:catalog("FACE_BASE_URL","/api/face/config/countries?language=en",["items","countries","data"]))
    check("FACE_SUBDIVISIONS_US",lambda:catalog("FACE_BASE_URL","/api/face/config/subdivisions?country_code=US&language=en",["items","subdivisions","regions","data"]))
    check("FACE_SUBDIVISIONS_IN",lambda:catalog("FACE_BASE_URL","/api/face/config/subdivisions?country_code=IN&language=en",["items","subdivisions","regions","data"]))
    check("AUDIO_COUNTRIES",lambda:catalog("AUDIO_BASE_URL","/api/audio/catalog/countries",["items","countries","data"]))
    check("AUDIO_LOCALES",lambda:catalog("AUDIO_BASE_URL","/api/audio/catalog/locales?end_to_end_only=true&enabled_only=true",["items","locales","data"]))
    check("AUDIO_LANGUAGES_IN",lambda:catalog("AUDIO_BASE_URL","/api/audio/catalog/target-languages?country_code=IN",["items","languages","locales","data"]))
    check("AUDIO_VOICES_EN",lambda:catalog("AUDIO_BASE_URL","/api/audio/catalog/voices?locale=en-US",["items","voices","data"]))
    # Preserve only health probe command and failure codes, no raw logs or env.
    for name in ["df-svc-fusion-worker","df-svc-face"]:
        c=inspect(name)
        evidence["PROBE_"+name]={"command":c["Config"].get("Healthcheck",{}).get("Test"),"exit_codes":[x["ExitCode"] for x in c["State"].get("Health",{}).get("Log",[])]}
        print("PROBE_"+name+"="+json.dumps(evidence["PROBE_"+name]))
    out=Path.home()/("dev-platform-audit-"+datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")+".json")
    out.write_text(json.dumps(evidence,indent=2))
    print("EVIDENCE="+str(out))
    print("FAILED_CHECKS="+",".join(failures))
    print("PLATFORM_READONLY_GATE="+("FAIL" if failures else "PASS"))
    print("NEW_PROVIDER_GENERATION=NO")
    print("PRODUCTION_TOUCHED=NO")
    raise SystemExit(bool(failures))
if __name__=="__main__": main()
