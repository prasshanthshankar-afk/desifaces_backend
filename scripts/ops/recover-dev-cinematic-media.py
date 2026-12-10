#!/usr/bin/env python3
"""Recover paid provider clips locally, without invoking providers or changing billing.

Run from the pinned Git checkout on desifaces-dev. An ephemeral container uses
the current worker dependencies and the Git version of stitch_service.py.
Database queries are read-only. Original blobs and jobs are never changed.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from uuid import UUID

WORKER = "df-svc-fusion-extension-stitch-worker"


async def recover(job_id, output):
    import asyncpg
    from app.config import settings
    from app.services.stitch_service import compose_timeline
    from azure.storage.blob import BlobServiceClient
    from urllib.parse import urlparse, unquote
    from datetime import datetime, timezone

    dest = Path(output)
    storage = BlobServiceClient.from_connection_string(os.environ["AZURE_STORAGE_CONNECTION_STRING"])
    conn = await asyncpg.connect(settings.DATABASE_URL)
    try:
        async with conn.transaction(readonly=True):
            job = await conn.fetchrow(
                "select id,status,aspect_ratio,total_segments,completed_segments from public.longform_jobs where id=$1",
                UUID(job_id))
            if not job or job["status"] not in {"failed","succeeded"}:
                raise RuntimeError("TERMINAL_JOB_REQUIRED")
            rows = await conn.fetch(
                "select segment_index,status,segment_video_url from public.longform_segments where job_id=$1 order by segment_index",
                UUID(job_id))
            if len(rows)!=job["total_segments"] or any(r["status"]!="succeeded" or not r["segment_video_url"] for r in rows):
                raise RuntimeError("COMPLETE_EXISTING_SEGMENTS_REQUIRED")
    finally:
        await conn.close()
    paths=[]
    report=[]
    for i,row in enumerate(rows):
        if row["segment_index"]!=i: raise RuntimeError("NONCONTIGUOUS_SEGMENTS")
        url=urlparse(row["segment_video_url"])
        if url.scheme!="https" or url.hostname!=urlparse(storage.url).hostname:
            raise RuntimeError("UNEXPECTED_STORAGE_ACCOUNT")
        container,blob=unquote(url.path.lstrip("/")).split("/",1)
        path=dest / f"segment-{i:02d}.mp4"
        with path.open("xb") as stream:
            storage.get_blob_client(container,blob).download_blob().readinto(stream)
        probe=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",str(path)]))
        summary={"segment":i,"streams":[{k:s.get(k) for k in ("codec_type","width","height","duration","start_time","r_frame_rate","sample_rate")} for s in probe["streams"]]}
        report.append(summary)
        paths.append(str(path))
        print(json.dumps(summary),flush=True)
    (dest/"provider-timing.json").write_text(json.dumps(report,indent=2))
    final=dest/"recovered-preview.mp4"
    result=compose_timeline(paths,str(final),job_id=job_id,aspect_ratio=job["aspect_ratio"],overlay_meta={"stitch_mode":"cinematic_dialogue"})
    (dest/"composition-receipt.json").write_text(json.dumps(result,indent=2,default=str))
    print("RECOVERED_LOCAL_PREVIEW=PASS")
    print("NEW_PROVIDER_GENERATION=NO")
    print("FINANCIAL_RECORDS_CHANGED=NO")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("job_id",type=UUID)
    parser.add_argument("--inside",action="store_true")
    parser.add_argument("--output")
    args=parser.parse_args()
    os.umask(0o077)
    if args.inside:
        import asyncio
        asyncio.run(recover(str(args.job_id),args.output))
        return
    ROOT = Path(__file__).resolve().parents[2]
    STITCH = ROOT / "services/svc-fusion-extension/app/app/services/stitch_service.py"
    if socket.gethostname().split(".")[0]!="desifaces-dev":
        raise SystemExit("DEV host required")
    if subprocess.check_output(["git","-C",str(ROOT),"status","--porcelain","--untracked-files=no"]).strip():
        raise SystemExit("Dirty Git checkout")
    import tempfile
    dest=Path(tempfile.mkdtemp(prefix="cinematic-recovery-"+str(args.job_id)[:8]+"-",dir=Path.home()))
    original=json.loads(subprocess.check_output(["docker","inspect",WORKER]))[0]
    if not original["State"]["Running"]: raise SystemExit("Worker must be running")
    variables=dict(x.split("=",1) for x in original["Config"]["Env"])
    env=dict(os.environ);env.update(variables)
    cmd=["docker","run","--rm","--network","container:"+WORKER,"--entrypoint","python",
         "--mount",f"type=bind,source={STITCH},target=/app/app/services/stitch_service.py,readonly",
         "--mount",f"type=bind,source={Path(__file__).resolve()},target=/tmp/recover.py,readonly",
         "--mount",f"type=bind,source={dest},target=/recovery",
         "--user",f"{os.getuid()}:{os.getgid()}"]
    for key in variables: cmd.extend(["-e",key])
    cmd.extend([original["Image"],"/tmp/recover.py",str(args.job_id),"--inside","--output","/recovery"])
    print("RECOVERY_DIRECTORY="+str(dest),flush=True)
    rc=subprocess.run(cmd,env=env).returncode
    if rc: raise SystemExit("Local recovery failed; downloaded originals retained in "+str(dest))
    print("PREVIEW="+str(dest/"recovered-preview.mp4"))
    print("PRODUCTION_TOUCHED=NO")

if __name__=="__main__": main()
