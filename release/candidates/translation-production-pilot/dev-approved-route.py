#!/usr/bin/env python3
"""Inspect the certified DEV route contract and resolve a read-only direction."""
import asyncio,hashlib,inspect,json,os
from pathlib import Path
import asyncpg
from app.services.dev_provider_translation import resolve_approved_translation_route
from desifaces_shared.v3 import translation_route_contract as contract

async def main():
    p=Path(inspect.getfile(contract))
    print("TRANSLATION_ROUTE_CONTRACT="+json.dumps({"path":str(p),"sha256":hashlib.sha256(p.read_bytes()).hexdigest()}),flush=True)
    pool=await asyncpg.create_pool(os.environ["DATABASE_URL"],min_size=1,max_size=2,
        server_settings={"default_transaction_read_only":"on","statement_timeout":"5000"})
    try:
        for source,target in (("en-US","hi-IN"),):
            try:
                route=await resolve_approved_translation_route(pool,source_locale=source,target_locale=target)
                print("DEV_APPROVED_DIRECTION="+json.dumps({"source":source,"target":target,"provider_code":route.get("provider_code"),"model_code":route.get("model_code")}))
            except Exception as e:
                # This route lookup only; does not call any external provider.
                print("DEV_APPROVED_DIRECTION_ERROR="+type(e).__name__)
                raise
    finally:await pool.close()
asyncio.run(main())
