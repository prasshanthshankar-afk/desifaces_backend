#!/usr/bin/env python3
"""Prepare the DEV-only isolated Stripe certification environment.

Never accesses production credentials or production DB. No charge, checkout,
customer, subscription, webhook or entitlement is created by this script.
A dedicated empty Stripe sandbox is required; repeat runs reuse tagged objects.
"""
import argparse
import getpass
import hashlib
import json
import os
import re
import runpy
import socket
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MARKER = "desifaces-billing-certification-v1"
RETURN_URL = "https://dev-app.desifaces.ai/app/billing"
ACCOUNT = "acct_1TIIxvPA22bn06oY"
VERSION = "2025-03-31.basil"
CRED_NAME = "stripe-billing-certification-sandbox.json"
PACKS = {
    ("PACK_USD_1000", "USD"): (999, 1000),
    ("PACK_USD_5000", "USD"): (3999, 5000),
    ("PACK_USD_15000", "USD"): (9999, 15000),
    ("PACK_INR_1000", "INR"): (99900, 1000),
    ("PACK_INR_5000", "INR"): (399900, 5000),
    ("PACK_INR_15000", "INR"): (999900, 15000),
}

def must(ok, reason):
    if not ok:
        raise RuntimeError(reason)

def emit(key, value="PASS"):
    print(key + "=" + (value if isinstance(value, str) else json.dumps(value, sort_keys=True)), flush=True)

def secure_file(path, obj):
    fd, temp = tempfile.mkstemp(prefix=".sandbox-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fp:
            json.dump(obj, fp, sort_keys=True)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

def read_secure(path):
    s = path.lstat()
    must(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and not s.st_mode & 0o077,
         "SANDBOX_SECRET_PERMISSIONS")
    return json.loads(path.read_text())

def key_valid(key):
    return isinstance(key, str) and re.fullmatch(r"(sk|rk)_test_[A-Za-z0-9_]+", key)

def account_valid(account, dev_account):
    return isinstance(account, str) and re.fullmatch(r"acct_[A-Za-z0-9]+", account) and account not in (ACCOUNT, dev_account)

class Stripe:
    def __init__(self, key, flatten):
        must(key_valid(key), "TEST_SECRET_REQUIRED")
        self.key = key
        self.flatten = flatten

    def request(self, path, params=None, *, write=False):
        # Catalog and portal are the only permitted writes here.
        must(path in ("/v1/products", "/v1/prices", "/v1/billing_portal/configurations")
             or (not write and (path in ("/v1/account", "/v1/webhook_endpoints", "/v1/customers",
                                          "/v1/subscriptions", "/v1/checkout/sessions")
                  or re.fullmatch(r"/v1/billing_portal/configurations/bpc_[A-Za-z0-9]+", path))),
             "PROVIDER_PATH_NOT_ALLOWED")
        params = params or {}
        serial = urllib.parse.urlencode(self.flatten(params)).encode()
        headers = {"Authorization": "Bearer " + self.key, "Stripe-Version": VERSION}
        if write:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Idempotency-Key"] = MARKER + "-" + hashlib.sha256(path.encode() + b"\0" + serial).hexdigest()
        url = "https://api.stripe.com" + path
        if not write and serial:
            url += "?" + serial.decode()
        req = urllib.request.Request(url, data=serial if write else None, headers=headers, method="POST" if write else "GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as ex:
            # Do not display API error bodies: they can include private details.
            raise RuntimeError("STRIPE_HTTP_" + str(ex.code) + ":" + path) from None

    def pages(self, path, params=None):
        params = dict(params or {})
        params["limit"] = 100
        out = []
        for _ in range(20):
            page = self.request(path, params)
            must(isinstance(page.get("data"), list), "STRIPE_LIST_RESPONSE")
            rows = page["data"]
            out.extend(rows)
            if page.get("has_more") is False:
                return out
            must(page.get("has_more") is True and rows and rows[-1].get("id"), "STRIPE_LIST_CURSOR")
            params["starting_after"] = rows[-1]["id"]
        raise RuntimeError("STRIPE_LIST_PAGE_LIMIT")

def tagged(rows, field, allowed, prefix):
    found = {}
    for row in rows:
        meta = row.get("metadata") or {}
        code = meta.get(field)
        must(row.get("livemode") is False and meta.get("desifaces_release") == MARKER
             and code in allowed and code not in found and re.fullmatch(prefix + r"[A-Za-z0-9]+", row.get("id", "")),
             "SANDBOX_UNEXPECTED_OBJECT:" + field)
        found[code] = row
    return found

def mirror_catalog(client, provider):
    approved = {(code, currency): (amount, interval, None)
                for (code, currency), (amount, _, interval) in provider["EXPECTED_PRICES"].items()}
    approved.update({key: (amount, None, credits) for key, (amount, credits) in PACKS.items()})
    expected = {code + ":" + cur: (code, cur, a, interval, credits)
                for (code, cur), (a, interval, credits) in approved.items()}
    must(len(expected) == 14, "CATALOG_COUNT")
    # Inspect entire dedicated sandbox before first write, including prior partial runs.
    for path in ("/v1/webhook_endpoints", "/v1/customers", "/v1/subscriptions", "/v1/checkout/sessions"):
        must(not client.pages(path, {"status": "all"} if path == "/v1/subscriptions" else {}),
             "SANDBOX_NOT_EMPTY:" + path)
    products = tagged(client.pages("/v1/products"), "catalog_key", expected, "prod_")
    prices = tagged(client.pages("/v1/prices"), "catalog_key", expected, "price_")
    purposes = {"management", "acknowledged_plan_change"}
    portals = tagged(client.pages("/v1/billing_portal/configurations"), "purpose", purposes, "bpc_")
    def validate_product(p, code):
        must(p.get("livemode") is False and p.get("active") is True and
             (p.get("metadata") or {}).get("catalog_key") == code and
             (p.get("metadata") or {}).get("desifaces_release") == MARKER and
             re.fullmatch(r"prod_[A-Za-z0-9]+", p.get("id", "")), "SANDBOX_PRODUCT_MISMATCH:" + code)
    def validate_price(p, code, prod, currency, amount, interval):
        recurring = p.get("recurring")
        must(p.get("livemode") is False and p.get("active") is True and p.get("product") == prod
             and p.get("currency") == currency.lower() and p.get("unit_amount") == amount
             and p.get("type") == ("recurring" if interval else "one_time")
             and ((not interval and recurring is None) or (interval and isinstance(recurring, dict)
                   and recurring.get("interval") == interval and recurring.get("interval_count") == 1))
             and (p.get("metadata") or {}).get("catalog_key") == code and
             (p.get("metadata") or {}).get("desifaces_release") == MARKER
             and re.fullmatch(r"price_[A-Za-z0-9]+", p.get("id", "")), "SANDBOX_PRICE_MISMATCH:" + code)
    for key, p in products.items():
        validate_product(p, key)
    for key, p in prices.items():
        must(key in products, "SANDBOX_PRICE_PRODUCT_MISSING")
        _, currency, amount, interval, _ = expected[key]
        validate_price(p, key, products[key]["id"], currency, amount, interval)
    mapping = {}
    for key, (code, currency, amount, interval, credits) in sorted(expected.items()):
        meta = {"desifaces_release": MARKER, "catalog_key": key}
        if key not in products:
            products[key] = client.request("/v1/products", {"name": "desifaces certification " + code + " " + currency,
                         "metadata": meta}, write=True)
        p = products[key]
        validate_product(p, key)
        if key not in prices:
            payload = {"product": p["id"], "currency": currency.lower(), "unit_amount": amount, "metadata": meta}
            if interval:
                payload["recurring"] = {"interval": interval}
            prices[key] = client.request("/v1/prices", payload, write=True)
        v = prices[key]
        validate_price(v, key, p["id"], currency, amount, interval)
        mapping[key] = {"code": code, "currency": currency, "amount_minor": amount, "interval": interval,
                        "credits": credits, "product_id": p["id"], "price_id": v["id"]}
    groups = [{"product": row["product_id"], "prices": [row["price_id"]]}
              for row in mapping.values() if row["interval"]]
    portal_ids = {}
    for purpose in ("management", "acknowledged_plan_change"):
        wanted = provider["config_payload"](purpose, groups)
        wanted["default_return_url"] = RETURN_URL
        wanted["metadata"]["desifaces_release"] = MARKER
        wanted["login_page"] = {"enabled": False}
        if purpose not in portals:
            portals[purpose] = client.request("/v1/billing_portal/configurations", wanted, write=True)
        ident = portals[purpose].get("id", "")
        must(re.fullmatch(r"bpc_[A-Za-z0-9]+", ident), "SANDBOX_PORTAL_ID")
        actual = client.request("/v1/billing_portal/configurations/" + ident,
                 {"expand": ["features.subscription_update.products"]} if purpose != "management" else {})
        must(actual.get("livemode") is False and actual.get("active") is True and actual.get("id") == ident
             and actual.get("object") == "billing_portal.configuration" and actual.get("metadata", {}).get("desifaces_release") == MARKER
             and actual.get("metadata", {}).get("purpose") == purpose and actual.get("default_return_url") == RETURN_URL
             and (actual.get("login_page") or {}).get("enabled") is False and type(actual.get("is_default")) is bool
             and (purpose == "management" or actual["is_default"] is False), "SANDBOX_PORTAL_IDENTITY")
        for feature, target in wanted["features"].items():
            got = actual.get("features", {}).get(feature, {})
            must(got.get("enabled") == target["enabled"], "SANDBOX_PORTAL_FEATURE:" + feature)
            if feature == "subscription_cancel":
                must(got.get("mode") == "at_period_end" and got.get("proration_behavior") == "none", "SANDBOX_PORTAL_CANCEL")
            if feature == "subscription_update" and target["enabled"]:
                must(got.get("default_allowed_updates") == ["price"] and got.get("proration_behavior") == "always_invoice"
                     and not (got.get("schedule_at_period_end") or {}).get("conditions"), "SANDBOX_PORTAL_UPGRADE")
                provider["verify_price_set"](got, target)
        portal_ids[purpose] = ident
    must(len(set(portal_ids.values())) == 2, "SANDBOX_PORTAL_DUPLICATE")
    return mapping, portal_ids

def self_test():
    import copy
    provider = runpy.run_path(str(HERE / "prepare-stripe-provider-config.py"))
    class Fake:
        def __init__(self):
            self.rows = {"/v1/products": [], "/v1/prices": [], "/v1/billing_portal/configurations": []}
            self.writes = 0
        def pages(self, path, params=None):
            return copy.deepcopy(self.rows.get(path, []))
        def request(self, path, params=None, *, write=False):
            if write:
                self.writes += 1
                prefix = {"products": "prod_", "prices": "price_", "configurations": "bpc_"}[path.rsplit("/",1)[-1]]
                result = dict(copy.deepcopy(params), id=prefix+str(self.writes), livemode=False, active=True)
                if prefix == "price_":
                    result["type"] = "recurring" if "recurring" in result else "one_time"
                    if result.get("recurring"):
                        result["recurring"]["interval_count"] = 1
                    else:
                        result["recurring"] = None
                if prefix == "bpc_":
                    result["is_default"] = not self.rows[path]
                    result["object"] = "billing_portal.configuration"
                self.rows[path].append(result)
                return copy.deepcopy(result)
            return copy.deepcopy(next(x for x in self.rows["/v1/billing_portal/configurations"] if x["id"] == path.rsplit("/",1)[-1]))
    assert key_valid("sk_test_example") and not key_valid("sk_live_example")
    assert not account_valid(ACCOUNT, "acct_dev") and not account_valid("acct_dev", "acct_dev")
    fake = Fake()
    original = mirror_catalog(fake, provider)
    assert len(original[0]) == 14 and fake.writes == 30
    assert mirror_catalog(fake, provider) == original and fake.writes == 30
    fake.rows["/v1/prices"][0]["unit_amount"] += 1
    try:
        mirror_catalog(fake, provider)
    except RuntimeError as e:
        assert str(e).startswith("SANDBOX_PRICE_MISMATCH")
    else:
        raise AssertionError("price drift not rejected")
    assert fake.writes == 30
    emit("SANDBOX_CATALOG_IDEMPOTENCY_AND_MODE_SELF_TEST")

def main(source, sha):
    must(socket.gethostname().split(".")[0] == "desifaces-dev", "WRONG_DEV_HOST")
    must(re.fullmatch(r"[a-f0-9]{40}", sha), "GIT_COMMIT_REQUIRED")
    q = runpy.run_path(str(HERE / "qualify-production-stripe.py"))
    provider = runpy.run_path(str(HERE / "prepare-stripe-provider-config.py"))
    d = ["docker"]
    current = json.loads(q["command"](*d, "inspect", "df-svc-pricing"))[0]
    must(current["State"]["Running"], "DEV_PRICING_NOT_RUNNING")
    q["verify_runtime"](d, "df-svc-pricing", current)
    root = Path(tempfile.mkdtemp(prefix="desifaces-stripe-sandbox-certification-", dir=Path.home()))
    emit("SANDBOX_CERTIFICATION_DIRECTORY", str(root))
    image, hashes = q["build_and_test"](d, current, source, root, HERE / "test_stripe_boundary.py")
    # Read the existing DEV account ID without exposing its secret outside the container.
    probe = """from app.config import settings
import json,urllib.request
key=settings.STRIPE_SECRET_KEY
assert key.startswith(("sk_test_","rk_test_")), "DEV_STRIPE_NOT_TEST"
request=urllib.request.Request("https://api.stripe.com/v1/account",headers={"Authorization":"Bearer "+key,"Stripe-Version":"2025-03-31.basil"})
with urllib.request.urlopen(request,timeout=20) as response:
    print(json.dumps({"account":json.load(response)["id"]}))
"""
    result = q["command"](*d, "exec", "-i", "df-svc-pricing", "python", "-", data=probe.encode(), timeout=40)
    dev_account = json.loads(result.decode().strip().splitlines()[-1])["account"]
    must(re.fullmatch(r"acct_[A-Za-z0-9]+", dev_account), "EXISTING_DEV_ACCOUNT_UNKNOWN")
    directory = Path.home() / ".desifaces-secrets"
    directory.mkdir(mode=0o700, exist_ok=True)
    st = directory.lstat()
    must(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077, "SECRET_DIRECTORY_PERMISSIONS")
    path = directory / CRED_NAME
    if path.exists():
        cred = read_secure(path)
        must(cred.get("purpose") == MARKER, "SANDBOX_CREDENTIAL_PURPOSE")
    else:
        print("Use the NEW empty Stripe sandbox only, not the existing DEV or live account.", flush=True)
        cred = {"purpose": MARKER, "account_id": input("Sandbox account ID (acct_...): ").strip(),
                "secret_key": getpass.getpass("Sandbox test secret/restricted key (hidden): ").strip()}
    account = cred["account_id"]
    must(account_valid(account, dev_account), "SANDBOX_MUST_BE_DISTINCT_FROM_LIVE_AND_DEV")
    client = Stripe(cred["secret_key"], provider["flatten"])
    actual = client.request("/v1/account")
    must(actual.get("id") == account, "SANDBOX_ACCOUNT_ID_MISMATCH")
    emit("DISTINCT_TEST_SANDBOX_IDENTITY")
    if not path.exists():
        secure_file(path, cred)
    mapping, portal_ids = mirror_catalog(client, provider)
    must(json.loads(q["command"](*d, "inspect", "df-svc-pricing"))[0]["Id"] == current["Id"], "DEV_PRICING_IDENTITY_CHANGED")
    receipt = {"git_sha": sha, "candidate_image": image, "source_blobs": hashes,
               "sandbox_account": account, "catalog": mapping, "portals": portal_ids,
               "sandbox_end_to_end": "NOT_RUN", "activation_allowed": False}
    secure_file(root / "sandbox-preparation-receipt.json", receipt)
    emit("SANDBOX_CATALOG_PRICE_COUNT", len(mapping))
    emit("SANDBOX_SEPARATE_PORTAL_CONFIGURATIONS", len(portal_ids))
    emit("SANDBOX_PREPARATION_RECEIPT", str(root / "sandbox-preparation-receipt.json"))
    emit("DEV_LIVE_PRICING_MODIFIED", "NO")
    emit("PRODUCTION_MODIFIED", "NO")
    emit("CHECKOUT_OR_PAYMENT_CREATED", "NO")
    emit("SANDBOX_END_TO_END", "NOT_RUN")
    emit("LIVE_GATEWAY_ACTIVATION", "NOT_PERFORMED")

if __name__ == "__main__":
    os.umask(0o077)
    args = argparse.ArgumentParser()
    args.add_argument("source", nargs="?", type=Path)
    args.add_argument("sha", nargs="?")
    args.add_argument("--self-test", action="store_true")
    a = args.parse_args()
    try:
        if a.self_test:
            self_test()
        else:
            must(a.source is not None and a.sha is not None, "SOURCE_AND_SHA_REQUIRED")
            main(a.source.resolve(), a.sha)
    except Exception as exc:
        # Runtime errors in this file are sanitized; never expose raw credentials or API response bodies.
        emit("SANDBOX_PREPARATION_BLOCKED", str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__)
        raise SystemExit(1)
