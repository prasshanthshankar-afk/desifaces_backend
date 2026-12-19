#!/usr/bin/env python3
"""Provision a private prospective Stripe credential file, without activation.

Requires an interactive SSH terminal on the production host. The credentials
are read from the terminal with echo disabled; neither Git nor Docker metadata
nor the production service configuration is changed.
"""
import getpass
import json
import os
import re
import runpy
import socket
import stat
import sys
import tempfile
import time
from pathlib import Path

AUDIT = Path(__file__).with_name("audit-production-stripe.py")


def checked_secret(prompt, pattern, optional=False):
    value = getpass.getpass(prompt).strip()
    if optional and not value:
        return ""
    if not re.fullmatch(pattern, value):
        raise RuntimeError("INVALID_CREDENTIAL_FORMAT")
    return value


def stage_private(values):
    root = Path.home() / ".desifaces-secrets"
    root.mkdir(mode=0o700, exist_ok=True)
    st = root.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise RuntimeError("PRIVATE_DIRECTORY_PERMISSIONS_INVALID")
    fd, name = tempfile.mkstemp(prefix="stripe-live-candidate-", suffix=".json", dir=root)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(values, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return name


def main():
    if socket.gethostname().split(".")[0] != "desifaces-clean-os-20261110":
        raise RuntimeError("WRONG_HOST")
    # A real terminal is required: do not let getpass fall back to echoed input.
    if not sys.stdin.isatty() or not os.isatty(sys.stderr.fileno()):
        raise RuntimeError("INTERACTIVE_SSH_TTY_REQUIRED")
    os.umask(0o077)
    a = runpy.run_path(str(AUDIT))
    journal = json.loads(a["JOURNAL"].read_text())
    if journal["phase"] != "ACTIVE":
        raise RuntimeError("ACTIVATION_NOT_ACTIVE")
    service = a["inspect"](a["PRICING"])
    if service["Id"] != journal["new"][a["PRICING"]]["id"] or not service["State"]["Running"]:
        raise RuntimeError("PRICING_IDENTITY_DRIFT")
    for name, expected in journal["data_ids"].items():
        if a["inspect"](name)["Id"] != expected:
            raise RuntimeError("DATA_IDENTITY_DRIFT")
    if a["DB"] not in journal["data_ids"]:
        raise RuntimeError("DATABASE_IDENTITY_DRIFT")
    # Read the canonical DB catalog before asking for any key.
    snapshot = json.loads(a["run"](a["DOCKER"] + ["exec","-i",a["DB"],"sh","-ec",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'], a["SQL"]).strip())
    if not snapshot["plans"] or not snapshot["packs"]:
        raise RuntimeError("EMPTY_CATALOG")
    if len(snapshot["stripe_customers"])+len(snapshot["stripe_subscriptions"]) >= 1000:
        raise RuntimeError("REFERENCE_COUNT_REVIEW")
    print("PRODUCTION_ACTIVATION_AND_DATA_IDENTITIES=PASS", flush=True)
    print("Enter live credentials from the existing desifaces Stripe account, not a sandbox.", flush=True)
    expected_account = input("Stripe account ID (acct_..., from Dashboard): ").strip()
    if not re.fullmatch(r"acct_[A-Za-z0-9]+", expected_account):
        raise RuntimeError("INVALID_ACCOUNT_ID")
    secret = checked_secret("Live restricted/secret key (hidden): ", r"(?:rk|sk)_live_[A-Za-z0-9_]+")
    publishable = checked_secret("Live publishable key (hidden): ", r"pk_live_[A-Za-z0-9_]+")
    # The signing secret is optional at this stage; never create a destination
    # pointing to an unqualified payment handler just to obtain its secret.
    webhook = checked_secret("Existing production webhook signing secret (hidden; Enter if missing): ",
                             r"whsec_[A-Za-z0-9_]+", optional=True)
    values = {"STRIPE_SECRET_KEY":secret,"STRIPE_PUBLISHABLE_KEY":publishable,
              "STRIPE_WEBHOOK_SECRET":webhook}
    # Send the prospective configuration to a one-shot in-container Python process
    # via stdin (not environment/CLI arguments). Overrides affect only that process.
    probe = a["PROBE"].replace("from app.config import settings\n",
        "from app.config import settings\n"
        + "for _k, _v in candidate.items(): setattr(settings, _k, _v)\n", 1)
    code = ("import json\nsnapshot = json.loads(" + repr(json.dumps(snapshot)) + ")\n"
            + "candidate = json.loads(" + repr(json.dumps(values)) + ")\n" + probe)
    output = a["run"](a["DOCKER"]+["exec","-i",a["PRICING"],"python","-"],code,timeout=900)
    # Parse only known result keys and redact candidate secrets defensively.
    rows = {}
    for line in output.splitlines():
        key, sep, payload = line.partition("=")
        if not sep or key not in {"EFFECTIVE_PAYMENT_CONFIG","RUNTIME_GIT_BLOB","STRIPE_ACCOUNT",
           "CATALOG_PRICE","EXISTING_STRIPE_CUSTOMERS","EXISTING_STRIPE_SUBSCRIPTIONS",
           "PRODUCTION_STRIPE_WEBHOOK_ENDPOINTS","WEBHOOK_SIGNING_SECRET_MATCH"}:
            continue
        obj = json.loads(payload)
        rows.setdefault(key,[]).append(obj)
        sanitized = key+"="+json.dumps(obj,sort_keys=True)
        for value in values.values():
            if value:
                sanitized = sanitized.replace(value,"[REDACTED]")
        print(sanitized,flush=True)
    account = rows.get("STRIPE_ACCOUNT",[{}])[0]
    if account.get("status") != "OK" or account.get("id") != expected_account:
        raise RuntimeError("STRIPE_ACCOUNT_VALIDATION_FAILED")
    if not account.get("charges_enabled"):
        raise RuntimeError("STRIPE_ACCOUNT_NOT_CHARGE_ENABLED")
    price_rows = rows.get("CATALOG_PRICE",[])
    expected_count = len(snapshot["plans"])+len(snapshot["packs"])
    if len(price_rows) != expected_count:
        raise RuntimeError("INCOMPLETE_CATALOG_RESULT")
    mismatches = [r["code"]+":"+r["currency"] for r in price_rows if not r.get("match_live")]
    # Keep a verified account's credentials privately even when the existing
    # catalog requires reconciliation. The gateway stays disabled regardless.
    name = stage_private({"account_id":expected_account,"validated_at_epoch":int(time.time()),
                          "environment":values,"activation_allowed":False})
    print("PRIVATE_CREDENTIAL_CANDIDATE="+name,flush=True)
    print("CATALOG_PRICE_MISMATCHES="+json.dumps(mismatches),flush=True)
    print("LIVE_PRICE_VALIDATION="+("PASS" if not mismatches else "RECONCILIATION_REQUIRED"),flush=True)
    print("GATEWAY_ENABLEMENT=NOT_PERFORMED")
    print("PRODUCTION_DATABASE_MODIFIED=NO")
    print("PRODUCTION_CONTAINERS_REPLACED=NO")
    print("PAYMENT_CREATED=NO")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        assert callable(stage_private)
        assert re.fullmatch(r"(?:rk|sk)_live_[A-Za-z0-9_]+","rk_live_testfixture")
        assert not re.fullmatch(r"(?:rk|sk)_live_[A-Za-z0-9_]+","sk_test_testfixture")
        a=runpy.run_path(str(AUDIT))
        compile(a["PROBE"],"<audit-probe>","exec")
        assert a["PROBE"].count("from app.config import settings\n")==1
        print("STAGING_SELF_TEST=PASS")
    else:
        try:
            main()
        except (KeyboardInterrupt, EOFError):
            print("STAGING_CANCELLED",file=sys.stderr)
            sys.exit(1)
        except Exception as exc:
            # Never print exceptions containing potentially sensitive values.
            print("STAGING_FAILED="+type(exc).__name__,file=sys.stderr)
            if isinstance(exc,RuntimeError):
                print(str(exc),file=sys.stderr)
            sys.exit(1)
