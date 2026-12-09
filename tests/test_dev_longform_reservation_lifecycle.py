import ast
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
path = ROOT / "services/svc-pricing/app/app/services/reservations/reservation_service.py"
tree = ast.parse(path.read_text())
fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "renew_reservation")

class Tx:
    async def __aenter__(self): return self
    async def __aexit__(self, *args): return False

class Connection:
    def __init__(self, now, rid, job, status="reserved", ttl=60, parent="running", age=0):
        self.row = dict(status=status, expires_at=now+timedelta(seconds=ttl), job_ref=str(job))
        self.parent = dict(status=parent, created_at=now-timedelta(seconds=age))
        self.fetchrow = AsyncMock(return_value=self.row)
        self.fetchval = AsyncMock(return_value=now+timedelta(seconds=900))
    def transaction(self): return Tx()

class LeaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.job, self.user, self.rid = uuid4(),uuid4(),uuid4()
        ns = dict(datetime=datetime,timedelta=timedelta,UUID=UUID,asyncpg=SimpleNamespace(Connection=object),
                  settings=SimpleNamespace(MAX_RESERVATION_TTL_S=3600),_now=lambda:self.now)
        exec(compile(ast.Module(body=[fn],type_ignores=[]),str(path),"exec"),ns)
        self.renew=ns["renew_reservation"]
    async def call(self,conn):
        return await self.renew(conn,user_id=self.user,reservation_id=self.rid,job_ref=str(self.job))
    def conn(self,**kwargs):
        return Connection(self.now,self.rid,self.job,**kwargs)
    async def test_extend_same_hold(self):
        conn=self.conn(age=1800)
        self.assertGreater(await self.call(conn),self.now)
        conn.fetchrow.assert_awaited_once()
        conn.fetchval.assert_awaited_once()
        self.assertEqual(conn.fetchval.await_args.args[1:3],(self.rid,self.user))
    async def test_healthy_no_write(self):
        conn=self.conn(ttl=800)
        self.assertEqual(await self.call(conn),conn.row["expires_at"])
        conn.fetchval.assert_not_awaited()
    async def test_released_expired(self):
        for kwargs in (dict(status="released"),dict(ttl=-1)):
            conn=self.conn(**kwargs)
            with self.assertRaises(ValueError): await self.call(conn)
            conn.fetchval.assert_not_awaited()
    async def test_wrong_job(self):
        conn=self.conn()
        conn.row["job_ref"]=str(uuid4())
        with self.assertRaisesRegex(ValueError,"JOB_MISMATCH"): await self.call(conn)
        conn.fetchval.assert_not_awaited()
    def test_worker_and_expirer_contract(self):
        for name in ("longform_worker.py","stitch_worker.py"):
            source=(ROOT / "services/svc-fusion-extension/app/app/workers" / name).read_text()
            self.assertIn("async with maintain_parent_leases(",source)
        source=(ROOT/"services/svc-pricing/app/app/workers/reservation_expirer.py").read_text()
        self.assertIn('await release(',source)
        self.assertIn('reason="expired"',source)
        self.assertIn("PRICING_RESERVATION_RENEWED_NOT_EXPIRED",source)

class OwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_extension_owns_execution_validation(self):
        import logging
        from unittest.mock import MagicMock
        from contextlib import asynccontextmanager
        p = ROOT / "services/svc-fusion-extension/app/app/services/longform_reservation_lease.py"
        nodes = [n for n in ast.parse(p.read_text()).body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in {"_pricing","renew_parent"}]
        now = datetime.now(timezone.utc)
        job = uuid4()
        row = dict(user_id=uuid4(), status="running", created_at=now-timedelta(minutes=30),tags={"pricing":{"enabled":True,"state":"reserved","reservation_id":str(uuid4())}})
        conn = SimpleNamespace(fetchrow=AsyncMock(return_value=row))
        @asynccontextmanager
        async def acquire(): yield conn
        pool = SimpleNamespace(acquire=acquire)
        client = SimpleNamespace(enabled=True,renew=AsyncMock(return_value=SimpleNamespace(status="reserved")))
        factory = SimpleNamespace(from_env=lambda **kw:client)
        ns = dict(datetime=datetime,timedelta=timedelta,timezone=timezone,UUID=UUID,logger=logging.getLogger("test"),SvcPricingClient=factory,PricingRenewRequest=SimpleNamespace)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),str(p),"exec"),ns)
        self.assertTrue(await ns["renew_parent"](job,pool))
        client.renew.assert_awaited_once()
        client.renew.reset_mock()
        row["status"]="failed"
        self.assertFalse(await ns["renew_parent"](job,pool))
        row["status"]="running"
        row["created_at"]=now-timedelta(hours=2)
        self.assertFalse(await ns["renew_parent"](job,pool))
        client.renew.assert_not_awaited()
        self.assertNotIn("longform_jobs", ast.get_source_segment(path.read_text(),fn))

class HeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_independent_loop_survives_blocking_media(self):
        import asyncio
        import threading
        import time
        import os
        import logging
        from contextlib import asynccontextmanager
        from unittest.mock import patch
        heartbeat_path = ROOT / "services/svc-fusion-extension/app/app/services/longform_reservation_lease.py"
        tree = ast.parse(heartbeat_path.read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "maintain_parent_leases")
        ticks = []
        async def independent(ids, stop):
            while not stop.is_set():
                ticks.append(threading.get_ident())
                await asyncio.sleep(0.01)
        ns = dict(asyncio=asyncio, threading=threading, os=os, asynccontextmanager=asynccontextmanager,
                  _independent_heartbeat=independent, logger=logging.getLogger("test"))
        exec(compile(ast.Module(body=[fn],type_ignores=[]),str(heartbeat_path),"exec"),ns)
        with patch.dict(os.environ, {"DF_LONGFORM_RESERVATION_LEASE_ENABLED":"true"}):
            async with ns["maintain_parent_leases"](["job"],None):
                time.sleep(0.20)
        self.assertGreater(len(ticks), 5)
        self.assertNotEqual(ticks[0], threading.get_ident())
        count = len(ticks)
        await asyncio.sleep(0.05)
        self.assertEqual(len(ticks), count)

if __name__=="__main__": unittest.main()
