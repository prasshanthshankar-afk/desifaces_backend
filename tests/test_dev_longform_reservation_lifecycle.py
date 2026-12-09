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
        self.fetchrow = AsyncMock(side_effect=[self.row,self.parent])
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
        return await self.renew(conn,user_id=self.user,reservation_id=self.rid,job_ref=str(self.job),longform=True)
    def conn(self,**kwargs):
        return Connection(self.now,self.rid,self.job,**kwargs)
    async def test_extend_same_hold(self):
        conn=self.conn(age=1800)
        self.assertGreater(await self.call(conn),self.now)
        conn.fetchval.assert_awaited_once()
        self.assertEqual(conn.fetchval.await_args.args[1:3],(self.rid,self.user))
    async def test_healthy_no_write(self):
        conn=self.conn(ttl=800)
        self.assertEqual(await self.call(conn),conn.row["expires_at"])
        conn.fetchval.assert_not_awaited()
    async def test_released_expired_terminal_and_limit(self):
        for kwargs in (dict(status="released"),dict(ttl=-1),dict(parent="failed"),dict(age=7200)):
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

if __name__=="__main__": unittest.main()
