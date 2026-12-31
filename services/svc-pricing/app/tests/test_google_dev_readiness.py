"""Offline tests: no real credentials, network, purchase, or DB connection."""
import ast
import importlib.util
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from fastapi import HTTPException

UID = UUID('00000000-0000-4000-8000-000000000001')
PACKAGE = 'ai.desifaces.app'
ENV = {'DF_GOOGLE_PLAY_IAP_DEPLOYMENT_ENV':'development', 'DF_GOOGLE_PLAY_IAP_DEV_CERTIFICATION':'1',
       'DF_GOOGLE_PLAY_IAP_DEV_TEST_USERS':str(UID)}


def load_candidate():
    # Local test fixture, no global contamination of the actual app imports.
    pkg = types.ModuleType('app.services')
    play = types.SimpleNamespace(require_google_play_iap_enabled=Mock(), configured_package_name=Mock(return_value=PACKAGE),
        google_play_acknowledge_purchases_enabled=Mock(return_value=True), ANDROID_PUBLISHER_BASE='https://mock.invalid',
        _google_json_request=AsyncMock())
    pkg.google_play_iap_service = play
    mapping = AsyncMock()
    configs = types.SimpleNamespace(settings=types.SimpleNamespace(currency_for_country=lambda c: {'US':'USD','IN':'INR'}[c]))
    modules = {'app': types.ModuleType('app'), 'app.services':pkg, 'app.config':configs,
        'app.repo':types.ModuleType('app.repo'), 'app.repo.google_play_iap_repo':types.SimpleNamespace(resolve_google_product_mapping=mapping)}
    path = Path(__file__).with_name('google_dev_readiness.py')
    if not path.exists():
        path = Path(__file__).resolve().parents[1] / 'app/services/google_dev_readiness.py'
    spec = importlib.util.spec_from_file_location('readiness_candidate', path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules): spec.loader.exec_module(mod)
    return mod, play, mapping

class Context:
    def __init__(self, value): self.value=value
    async def __aenter__(self): return self.value
    async def __aexit__(self, *_): return False

class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.m, self.play, self.mapping = load_candidate()
        self.env = patch.dict(os.environ, ENV, clear=True); self.env.start(); self.addCleanup(self.env.stop)
        self.conn = types.SimpleNamespace(transaction=Mock(return_value=Context(None)))
        self.pool = types.SimpleNamespace(acquire=Mock(return_value=Context(self.conn)))

    def fixture(self, sku, region='US'):
        currency = 'USD' if region=='US' else 'INR'
        base, plan = self.m.SUB_PRODUCTS.get(sku, ('', ''))
        n = self.m.CREDIT_PRODUCTS.get(sku)
        self.mapping.return_value = dict(google_product_id=sku, base_plan_id=base, currency=currency,
            country_code=region, is_active=True, internal_plan_code=plan, credits=n,
            internal_pack_code=f'PACK_{currency}_{n}')
        product = dict(packageName=PACKAGE, productId=sku)
        if base:
            product['basePlans']=[dict(basePlanId=base, state='ACTIVE', autoRenewingBasePlanType={},
                regionalConfigs=[dict(regionCode=region,newSubscriberAvailability=True,price=dict(currencyCode=currency))])]
        else:
            product['purchaseOptions']=[dict(state='ACTIVE',buyOption={},regionalPricingAndAvailabilityConfigs=[
                dict(regionCode=region,availability='AVAILABLE',price=dict(currencyCode=currency))])]
        self.play._google_json_request.return_value = product
        return base

    async def run_product(self, sku, base='', country='US', user=UID):
        return await self.m.check_dev_payment_readiness(self.pool,user_id=user,country_code=country,product_id=sku,base_plan=base)

    async def assert_reject(self, detail, sku, **kwargs):
        with self.assertRaises(HTTPException) as ctx: await self.run_product(sku, **kwargs)
        self.assertEqual(ctx.exception.detail, detail)

    async def test_all_seven_both_regions(self):
        for region in ('US','IN'):
            for sku in [*self.m.CREDIT_PRODUCTS,*self.m.SUB_PRODUCTS]:
                base = self.fixture(sku,region)
                r=await self.run_product(sku,base,country=region)
                self.assertTrue(r['test_purchase_only']); self.assertFalse(r['settlement_verified'])
                self.assertEqual(r['google_product_id'],sku)
                self.assertEqual(r['base_plan_id'],base)
                self.conn.transaction.assert_called_with(readonly=True)
                self.assertEqual(self.play._google_json_request.call_args.args[0],'GET')
        self.assertEqual(self.play._google_json_request.await_count,14)

    async def test_production_denied_even_with_allowlist(self):
        os.environ['DF_GOOGLE_PLAY_IAP_DEPLOYMENT_ENV']='production'
        await self.assert_reject('google_dev_certification_unavailable','ai.desifaces.credits.1000')
        self.pool.acquire.assert_not_called(); self.play._google_json_request.assert_not_called()

    async def test_not_enabled_denied(self):
        os.environ.pop('DF_GOOGLE_PLAY_IAP_DEV_CERTIFICATION')
        await self.assert_reject('google_dev_certification_unavailable','ai.desifaces.credits.1000')

    async def test_wrong_user_before_db_or_api(self):
        await self.assert_reject('google_dev_certification_test_account_required','ai.desifaces.credits.1000',user=UUID(int=0))
        self.pool.acquire.assert_not_called(); self.play._google_json_request.assert_not_called()

    async def test_invalid_allowlist(self):
        os.environ['DF_GOOGLE_PLAY_IAP_DEV_TEST_USERS']='not-a-uuid'
        await self.assert_reject('google_dev_test_allowlist_invalid','ai.desifaces.credits.1000')

    async def test_disabled_verifier(self):
        self.play.require_google_play_iap_enabled.side_effect=HTTPException(503,'google_play_iap_disabled')
        await self.assert_reject('google_play_iap_disabled','ai.desifaces.credits.1000')
        self.play._google_json_request.assert_not_called()

    async def test_wrong_package(self):
        self.play.configured_package_name.return_value='other.app'
        await self.assert_reject('google_dev_package_mismatch','ai.desifaces.credits.1000')

    async def test_finalization_disabled(self):
        self.play.google_play_acknowledge_purchases_enabled.return_value=False
        await self.assert_reject('google_dev_purchase_finalization_disabled','ai.desifaces.credits.1000')

    async def test_wrong_id_or_region(self):
        await self.assert_reject('google_dev_product_not_canonical','../other')
        await self.assert_reject('google_dev_unsupported_test_region','ai.desifaces.credits.1000',country='GB')
        await self.assert_reject('google_dev_base_plan_mismatch','ai.desifaces.pro.monthly',base='yearly')
        self.pool.acquire.assert_not_called()

    async def test_mapping_wrong_credits(self):
        sku='ai.desifaces.credits.1000'; self.fixture(sku); self.mapping.return_value['credits']=5000
        await self.assert_reject('google_dev_catalog_mapping_mismatch',sku)
        self.play._google_json_request.assert_not_called()

    async def test_mapping_wrong_base_plan(self):
        sku='ai.desifaces.pro.monthly'; self.fixture(sku); self.mapping.return_value['base_plan_id']='yearly'
        await self.assert_reject('google_dev_catalog_mapping_mismatch',sku,base='monthly')

    async def test_api_401_propagates(self):
        sku='ai.desifaces.credits.1000'; self.fixture(sku)
        self.play._google_json_request.side_effect=HTTPException(502,'google_play_api_error:401')
        await self.assert_reject('google_play_api_error:401',sku)

    async def test_nonmatching_google_product(self):
        sku='ai.desifaces.credits.1000'; self.fixture(sku)
        self.play._google_json_request.return_value['productId']='other'
        await self.assert_reject('google_dev_catalog_identity_mismatch',sku)

    async def test_inactive_or_duplicate_option(self):
        sku='ai.desifaces.credits.1000'; self.fixture(sku)
        options=self.play._google_json_request.return_value['purchaseOptions']; options[0]['state']='INACTIVE'
        await self.assert_reject('google_dev_catalog_exact_active_option_missing',sku)
        options[0]['state']='ACTIVE'; options.append(dict(options[0]))
        await self.assert_reject('google_dev_catalog_exact_active_option_missing',sku)

    async def test_wrong_currency_or_region(self):
        sku='ai.desifaces.pro.monthly'; base=self.fixture(sku)
        cfg=self.play._google_json_request.return_value['basePlans'][0]['regionalConfigs'][0]; cfg['price']['currencyCode']='INR'
        await self.assert_reject('google_dev_catalog_exact_active_option_missing',sku,base=base)

class Wiring(unittest.TestCase):
    def _source(self, filename, directory):
        p=Path(__file__).with_name(filename)
        if not p.exists(): p=Path(__file__).resolve().parents[1]/'app'/directory/filename
        return ast.parse(p.read_text())
    def test_readonly_route_uses_existing_jwt_verifier_not_country_bootstrap(self):
        tree=self._source('payments.py','api/routes')
        route=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='google_dev_readiness')
        body=ast.unparse(route)
        self.assertIn('verify_customer_identity(',body); self.assertIn('transaction(readonly=True)',body)
        self.assertIn('require_dev_certification_user(uid)',body); self.assertIn('SELECT country_code, is_active',body)
        self.assertNotIn('AuthDep',body); self.assertNotIn('UPDATE ',body)
    def test_both_payment_confirmations_use_certification_allowlist_before_provider_call(self):
        tree=self._source('google_play_iap_service.py','services')
        for name,first_call in [('confirm_credit_purchase','_verified_product_payload('),('confirm_subscription_purchase','_verified_subscription_payload(')]:
            fn=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name==name)
            body=ast.unparse(fn)
            self.assertLess(body.index('require_dev_certification_user(user_id)'),body.index(first_call))
            self.assertIn('require_purchase_environment(',body); self.assertIn('require_purchase_owner(',body)

if __name__=='__main__': unittest.main()
