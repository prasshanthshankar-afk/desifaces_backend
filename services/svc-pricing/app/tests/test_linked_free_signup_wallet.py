"""Unit regression tests for V3 personal prepaid Free-wallet bootstrap."""
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.services.entitlements import free_signup_bootstrap_service as svc


class LinkedFreeSignupTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.uid, self.aid = uuid4(), uuid4()
        self.member = {
            "id": self.aid, "account_code": f"user:{self.uid}",
            "account_type": "individual", "account_status": "active",
            "billing_mode": "prepaid", "role": "owner", "is_default": True,
            "has_other_members": False,
        }
        self.account = {
            "billing_account_id": self.aid, "settlement_mode": "prepaid",
            "balance_credits": 100, "reserved_credits": 0,
        }
        self.conn = AsyncMock()

    async def test_linked_solo_personal_account_is_eligible(self):
        self.conn.fetch.return_value = [self.member]
        with patch.object(svc, "_table_exists", new=AsyncMock(return_value=True)):
            self.assertEqual(await svc._linked_signup_account(
                self.conn, user_id=self.uid, account=self.account), (True, self.aid))

    async def test_personal_membership_before_credit_account_creation(self):
        self.conn.fetch.return_value = [self.member]
        with patch.object(svc, "_table_exists", new=AsyncMock(return_value=True)):
            self.assertEqual(await svc._linked_signup_account(
                self.conn, user_id=self.uid, account=None), (True, self.aid))

    async def test_shared_managed_or_mismatched_account_is_not_eligible(self):
        for changed in (
            {"has_other_members": True}, {"account_type": "business"},
            {"account_status": "inactive"}, {"role": "member"},
            {"billing_mode": "postpaid"}, {"is_default": False},
            {"account_code": "managed:other"}, {"id": uuid4()},
        ):
            with self.subTest(changed=changed):
                self.conn.fetch.return_value = [self.member | changed]
                with patch.object(svc, "_table_exists", new=AsyncMock(return_value=True)):
                    self.assertEqual(await svc._linked_signup_account(
                        self.conn, user_id=self.uid, account=self.account), (True, None))

    async def test_ambiguous_memberships_are_rejected(self):
        self.conn.fetch.return_value = [self.member, self.member | {"id": uuid4()}]
        with patch.object(svc, "_table_exists", new=AsyncMock(return_value=True)):
            self.assertEqual(await svc._linked_signup_account(
                self.conn, user_id=self.uid, account=self.account), (True, None))

    async def test_unlinked_legacy_context_keeps_legacy_path(self):
        self.conn.fetch.return_value = []
        with patch.object(svc, "_table_exists", new=AsyncMock(return_value=True)):
            self.assertEqual(await svc._linked_signup_account(
                self.conn, user_id=self.uid, account=None), (False, None))

    async def test_history_including_expired_lots_blocks_initialization(self):
        self.conn.fetchval.return_value = True
        with patch.object(svc, "_table_exists", new=AsyncMock(return_value=True)):
            self.assertTrue(await svc._linked_wallet_has_history(self.conn, user_id=self.uid))
        sql = self.conn.fetchval.await_args.args[0].lower()
        self.assertIn("pricing_credit_lots", sql)
        self.assertNotIn("status", sql)

    async def test_no_history_allows_initialization(self):
        self.conn.fetchval.return_value = False
        with patch.object(svc, "_table_exists", new=AsyncMock(return_value=True)):
            self.assertFalse(await svc._linked_wallet_has_history(self.conn, user_id=self.uid))
        self.assertGreaterEqual(self.conn.fetchval.await_count, 6)

    async def test_linked_existing_history_is_readonly(self):
        self.conn.fetchrow.return_value = {"id": self.uid, "tier": "free", "email": "test@example.invalid"}
        bill = SimpleNamespace(tier_code="free", billing_mode="free")
        with (
            patch.object(svc._ENTITLEMENTS_REPO, "get_user_entitlement", new=AsyncMock(return_value=None)),
            patch.object(svc._BILLING_ENTITLEMENTS_REPO, "get_active_by_user_id", new=AsyncMock(return_value=bill)),
            patch.object(svc, "_fetch_credit_account", new=AsyncMock(return_value=self.account)),
            patch.object(svc, "_fetch_ledger_summary", new=AsyncMock(return_value={"ledger_count":1,"credits_spent":0})),
            patch.object(svc, "_has_active_non_free_subscription", new=AsyncMock(return_value=False)),
            patch.object(svc, "_linked_signup_account", new=AsyncMock(return_value=(True,self.aid))),
            patch.object(svc, "_linked_wallet_has_history", new=AsyncMock(return_value=True)),
            patch.object(svc, "_ensure_core_user_tier_free", new=AsyncMock()) as mutate,
        ):
            r = await svc._bootstrap_free_user_pricing_locked(
                self.conn,user_id=self.uid,email=None,source="login",credits=100)
            self.assertEqual(r, {"bootstrapped":False,"reason":"existing_linked_wallet_history_preserved"})
            mutate.assert_not_awaited()
            self.conn.execute.assert_not_awaited()

    async def test_materialization_checks_canonical_lot_ledger_and_balance(self):
        from app.services.entitlements import plan_credit_reconciliation_service as reconcile
        self.conn.fetchrow.side_effect = [
            {"lot_count":1,"expected_lot_count":1},
            {"ledger_count":1,"expected_ledger_count":1},
        ]
        with (
            patch.object(svc, "_fetch_credit_account", new=AsyncMock(return_value=self.account)),
            patch.object(svc, "_linked_wallet_has_history", new=AsyncMock(return_value=False)),
            patch.object(reconcile, "reconcile_included_plan_credits", new=AsyncMock(return_value={
                "action":"granted_trueup","included_remaining":"100","included_reserved":"0","delta":"100",
            })) as writer,
        ):
            self.assertEqual(await svc._materialize_linked_signup_lot(
                self.conn,user_id=self.uid,billing_account_id=self.aid,target_credits=100,source="test"),"created")
            self.assertEqual(writer.await_args.kwargs["included_credit_cap"],100)

    async def test_wrong_canonical_lot_is_rejected(self):
        from app.services.entitlements import plan_credit_reconciliation_service as reconcile
        self.conn.fetchrow.side_effect = [
            {"lot_count":1,"expected_lot_count":0},
            {"ledger_count":1,"expected_ledger_count":1},
        ]
        with (
            patch.object(svc, "_fetch_credit_account", new=AsyncMock(return_value=self.account)),
            patch.object(svc, "_linked_wallet_has_history", new=AsyncMock(return_value=False)),
            patch.object(reconcile, "reconcile_included_plan_credits", new=AsyncMock(return_value={
                "action":"granted_trueup","included_remaining":"100","included_reserved":"0","delta":"100",
            })),
        ):
            with self.assertRaisesRegex(ValueError,"canonical_wallet_invariant_failed"):
                await svc._materialize_linked_signup_lot(
                    self.conn,user_id=self.uid,billing_account_id=self.aid,target_credits=100,source="test")
