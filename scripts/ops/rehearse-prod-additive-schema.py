#!/usr/bin/env python3
"""Rehearse only the audited additive schema on an offline production restore.
Never modify the live database or replace a production service.
"""
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

D = ["sudo", "-n", "docker"]
LIVE = "df-pg-recovery-stage"
BASE = Path.home() / "desifaces-prod-baseline-20261216T181928Z"
OLD = Path.home() / "desifaces-prod-rehearsal-20261216T211117Z-c4ee116070"
HOST = "desifaces-clean-os-20261110"
USER = "desifaces_admin"
DB = "desifaces"
TABLES = {
    "control_plane_admin_audit", "dev101_translation_attempts",
    "dev101_translation_batches", "dev101_translation_human_edits",
    "dev101_translation_turns", "developer_api_keys", "developer_api_usage",
    "v3_story_language_turns", "v3_story_language_versions",
}
INDEXES = {
    "dev101_translation_batches_owner_idx", "dev101_translation_turns_state_idx",
    "ix_control_plane_admin_audit_time", "ix_developer_api_keys_status",
    "ix_developer_api_keys_user", "ix_developer_api_usage_key_time",
    "ix_developer_api_usage_user_time", "ix_v3_story_language_versions_account",
    "uq_media_v3_scene_stitch_attempt", "uq_v3_studio_stage_one_active_attempt",
}
SEQ = {"control_plane_admin_audit_id_seq", "developer_api_usage_id_seq"}
HEADER = re.compile(r"^-- Name: (.*?); Type: (.*?); Schema: (.*?); Owner: .*?$", re.M)
EXPECTED_PROD_ONLY = {
    ("COMMENT", "public", "FUNCTION v3_studio_attempt_terminal_completed_at_guard()"),
    ("FUNCTION", "public", "v3_studio_attempt_terminal_completed_at_guard()"),
    ("INDEX", "core", "idx_core_users_country_code"),
    ("TRIGGER", "public", "v3_studio_stage_attempts trg_v3_studio_attempt_terminal_completed_at"),
}

def say(s):
    print(s, flush=True)

def run(*args, data=None):
    p = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode:
        # Full DB command output may contain PII; keep it out of terminal.
        raise RuntimeError(f"COMMAND_FAILED:{args[0]}:{p.returncode}")
    return p.stdout

def inspect(name):
    return json.loads(run(*D, "inspect", name))[0]

def sections(path):
    src = path.read_text()
    matches = list(HEADER.finditer(src))
    result = {}
    for i, m in enumerate(matches):
        name, kind, schema = m.groups()
        end = matches[i+1].start() if i+1 < len(matches) else len(src)
        block = src[m.end():end]
        # Remove the pg_dump framing comments and final psql restriction token.
        lines = []
        for line in block.splitlines():
            if line.startswith("-- PostgreSQL database dump complete"):
                break
            if line == "--" or line.startswith("\\unrestrict "):
                continue
            lines.append(line)
        key = (kind, schema, name)
        if key in result:
            raise RuntimeError("DUPLICATE_SCHEMA_OBJECT:" + repr(key))
        result[key] = "\n".join(lines).strip()
    if len(result) < 1000:
        raise RuntimeError("INCOMPLETE_SCHEMA_DUMP")
    return result

def allowed(key):
    kind, schema, name = key
    if schema != "public":
        return False
    if kind == "TABLE":
        return name in TABLES
    if kind == "INDEX":
        return name in INDEXES
    if kind in ("SEQUENCE", "SEQUENCE OWNED BY"):
        return name in SEQ
    if kind == "DEFAULT":
        return name in {"control_plane_admin_audit id", "developer_api_usage id"}
    if kind in ("CONSTRAINT", "FK CONSTRAINT"):
        return name.split(" ", 1)[0] in TABLES
    return False

def prepare(dev, prod):
    a, b = sections(dev), sections(prod)
    new, old = set(a) - set(b), set(b) - set(a)
    changed = {k for k in set(a) & set(b) if a[k] != b[k]}
    say("DEV_ONLY_COUNT=" + str(len(new)))
    say("PROD_ONLY_COUNT=" + str(len(old)))
    say("CHANGED_COUNT=" + str(len(changed)))
    for key in sorted(changed):
        say("CHANGED_OBJECT=" + repr(key))
        if key == ("TABLE", "core", "users"):
            say("\n".join(difflib.unified_diff(
                b[key].splitlines(), a[key].splitlines(),
                fromfile="PROD_core.users", tofile="DEV_core.users", lineterm="")))
    if len(new) != 50 or any(not allowed(k) for k in new):
        raise RuntimeError("ADDITIVE_OBJECT_ALLOWLIST_MISMATCH")
    if {k[2] for k in new if k[0] == "TABLE"} != TABLES:
        raise RuntimeError("EXPECTED_NEW_TABLES_MISSING")
    if old != EXPECTED_PROD_ONLY or changed != {("TABLE","core","users")}:
        raise RuntimeError("PRODUCTION_SCHEMA_DIFFERENCES_CHANGED")
    # Preserve pg_dump dependency order, not alphabetic object order.
    sql = ["BEGIN;", "SET LOCAL lock_timeout = '5s';",
           "SET LOCAL statement_timeout = '180s';",
           "SET LOCAL search_path = '';"]
    for key, body in a.items():
        if key not in new:
            continue
        if not body.strip() or not body.rstrip().endswith(";"):
            raise RuntimeError("MISSING_DDL:" + repr(key))
        sql.append("-- " + " ".join(key))
        sql.append(body)
    # This candidate is deliberately not a live migration; shared definitions
    # and all four production-only objects are left unchanged.
    sql.append("COMMIT;")
    return "\n\n".join(sql) + "\n", a, b, new

# PostgreSQL can deparse this same text-array CHECK in two forms after
# parsing the DEV DDL on the production PostgreSQL version.  Accept only
# the observed pair, on this exact table, with all other DDL unchanged.
STATUS_KEY = ("TABLE", "public", "developer_api_keys")
DEV_STATUS = "CONSTRAINT developer_api_keys_status_check CHECK (((status)::text = ANY ((ARRAY['active'::character varying, 'revoked'::character varying])::text[])))"
PROD_STATUS = "CONSTRAINT developer_api_keys_status_check CHECK (((status)::text = ANY (ARRAY[('active'::character varying)::text, ('revoked'::character varying)::text])))"

def equivalent_new_object(key, expected, actual):
    if actual == expected:
        return True
    return (key == STATUS_KEY and expected.count(DEV_STATUS) == 1
            and actual is not None and actual.count(PROD_STATUS) == 1
            and expected.replace(DEV_STATUS, PROD_STATUS, 1) == actual)

def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()

def main():
    if socket.gethostname().split(".")[0] != HOST:
        raise RuntimeError("PRODUCTION_HOST_REQUIRED")
    if len(sys.argv) != 3 or os.environ.get("DF_PROD_RESTORE_REHEARSAL") != "confirmed":
        raise RuntimeError("OFFLINE_REHEARSAL_CONFIRMATION_REQUIRED")
    os.umask(0o077)
    dev = Path(sys.argv[1])
    prod = OLD / "restored-schema.sql"
    receipt = json.loads((OLD / "restore-receipt.json").read_text())
    dump = BASE / "desifaces-production.dump"
    digest = sha(dump)
    if receipt["archive_sha256"] != digest or not receipt["schema_text_match"]:
        raise RuntimeError("PRODUCTION_BACKUP_RECEIPT_MISMATCH")
    migration, ds, ps, additions = prepare(dev, prod)
    out = Path(tempfile.mkdtemp(prefix="desifaces-prod-schema-rehearsal-", dir=Path.home()))
    say("REHEARSAL_DIRECTORY=" + str(out))
    (out / "additive-offline-candidate.sql").write_text(migration)
    live = inspect(LIVE)
    mounts = [m for m in live["Mounts"] if m["Destination"] == "/var/lib/postgresql/data"]
    if len(mounts) != 1 or mounts[0].get("Name") != "desifaces-recovery-pg16-stage":
        raise RuntimeError("LIVE_DB_VOLUME_MISMATCH")
    if not live["State"]["Running"] or "desifaces-db" not in live["NetworkSettings"]["Networks"]["df-net"]["Aliases"]:
        raise RuntimeError("LIVE_DB_IDENTITY_MISMATCH")
    original = {n: inspect(n)["Id"] for n in run(*D, "ps", "--format", "{{.Names}}").decode().splitlines()}
    # Runtime reconciliation is key-only, with sanitized web upstream
    # authorities; matching a port does not establish external ingress.
    dev_inventory = json.loads(Path(sys.argv[2]).read_text())
    prod_inventory = {n: inspect(n) for n in original}
    mapping = {}
    for n, cfg in sorted(dev_inventory.items()):
        aliases = [n]
        if n.startswith("df-svc-"):
            aliases.append(n[3:])
        candidates = [name for name, c in prod_inventory.items() if name in aliases or
            any(a in aliases for v in c["NetworkSettings"]["Networks"].values()
                for a in (v.get("Aliases") or []))]
        if n == "df-web-dev":
            candidates = [x for x in ("df-web-prod", "df-v3-web-prod") if x in original]
        dk = set(cfg.get("env_keys", []))
        records = []
        for candidate in candidates:
            pk = {e.split("=", 1)[0] for e in prod_inventory[candidate]["Config"].get("Env") or []}
            records.append({"candidate": candidate, "dev_only_keys": sorted(dk-pk),
                            "prod_only_keys": sorted(pk-dk)})
        mapping[n] = records
        say("CONFIG_MAPPING=" + json.dumps({
            "dev": n, "candidates": [
                {"container": r["candidate"], "dev_only_key_count": len(r["dev_only_keys"]),
                 "prod_only_key_count": len(r["prod_only_keys"])} for r in records
            ]}))
    upstreams = {}
    for name in ("df-web-prod", "df-v3-web-prod"):
        if name not in prod_inventory:
            continue
        upstreams[name] = {}
        for entry in prod_inventory[name]["Config"].get("Env") or []:
            key, _, value = entry.partition("=")
            if not key.endswith("_BASE_URL"):
                continue
            try:
                u = urlsplit(value)
                authority = {"scheme": u.scheme, "host": u.hostname, "port": u.port}
                if u.scheme not in ("http", "https") or not u.hostname:
                    continue
            except ValueError:
                continue
            upstreams[name][key] = authority
        say("WEB_UPSTREAM_AUTHORITIES=" + json.dumps({"container":name,"upstreams":upstreams[name]}))
    # The running web application specifies upstream container names
    # directly.  Retain those mappings rather than guessing from aliases.
    routed = {}
    for key, authority in sorted(upstreams.get("df-web-prod", {}).items()):
        dev_name = "df-svc-" + key.removesuffix("_BASE_URL").lower().replace("_", "-")
        host = authority["host"]
        if host not in prod_inventory:
            say("WEB_ROUTE_UNRESOLVED=" + key)
            continue
        cfg = prod_inventory[host]["Config"]
        pk = {entry.split("=", 1)[0] for entry in cfg.get("Env") or []}
        dk = set(dev_inventory.get(dev_name, {}).get("env_keys", []))
        labs = cfg.get("Labels") or {}
        record = {"dev": dev_name, "prod": host, "image": prod_inventory[host]["Image"],
                  "dev_manifest_available": dev_name in dev_inventory,
                  "dev_only_keys": sorted(dk-pk), "prod_only_keys": sorted(pk-dk),
                  "compose_working_dir": labs.get("com.docker.compose.project.working_dir"),
                  "compose_files": labs.get("com.docker.compose.project.config_files"),
                  "db_endpoints": {}}
        # Sanitize database connection descriptors; never serialize URLs,
        # passwords, credential files, or raw environment values.
        for entry in cfg.get("Env") or []:
            k, _, value = entry.partition("=")
            if k not in ("DATABASE_URL", "DF_DATABASE_URL", "DB_URL", "POSTGRES_URL",
                         "DATABASE_DSN", "DB_DSN", "POSTGRES_DSN"):
                continue
            try:
                u = urlsplit(value)
                if u.scheme.startswith(("postgres", "pgsql")) and u.hostname:
                    record["db_endpoints"][k] = {"host": u.hostname, "port": u.port,
                        "role": u.username, "database": u.path.lstrip("/")}
            except ValueError:
                pass
        routed[key] = record
        say("CONFIGURED_WEB_ROUTE=" + json.dumps({
            "dev": dev_name, "prod": host, "dev_only_key_count": len(dk-pk),
            "prod_only_key_count": len(pk-dk), "db_endpoints": record["db_endpoints"]}))
    (out / "configuration-key-mapping.json").write_text(json.dumps(
        {"mapping":mapping,"web_upstream_authorities":upstreams,"configured_web_routes":routed}, indent=2))

    # This catalog query is read-only on the existing production database.
    # It records owners/default privilege information, not passwords or rows.
    role_query = """SELECT json_build_object(
       'database', current_database(), 'migration_role', current_user,
       'can_create_public', has_schema_privilege(current_user, 'public', 'CREATE'),
       'public_schema_owner', (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='public'),
       'public_table_owners', (SELECT json_agg(t) FROM
          (SELECT pg_get_userbyid(c.relowner) AS owner, count(*) AS tables
           FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname='public' AND c.relkind IN ('r','p')
           GROUP BY c.relowner ORDER BY owner) t),
       'default_acl_entries', (SELECT count(*) FROM pg_default_acl))"""
    try:
        role_evidence = json.loads(run(*D,"exec","-e","PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000",
            LIVE,"psql","-X","-qAt","-U",USER,"-d",DB,"-v","ON_ERROR_STOP=1","-c",role_query))
    except (RuntimeError,ValueError):
        role_evidence = {"status":"REVIEW_REQUIRED"}
    (out/"production-role-inventory.json").write_text(json.dumps(role_evidence,indent=2))
    say("PRODUCTION_ROLE_INVENTORY=" + json.dumps(role_evidence))

    say("CONFIGURATION_VALUES_MERGED=NO")
    name = "df-prod-offline-schema-" + secrets.token_hex(6)
    envfile = out / "isolated.env"
    envfile.write_text("POSTGRES_USER=" + USER + "\nPOSTGRES_DB=" + DB +
                       "\nPOSTGRES_PASSWORD=" + secrets.token_urlsafe(32) + "\n")
    cid = None
    label = "desifaces.purpose=offline-schema-rehearsal"
    try:
        cid = run(*D, "run", "-d", "--pull=never", "--network", "none",
                  "--cpus", "0.75", "--memory", "1g", "--pids-limit", "128",
                  "--name", name, "--env-file", str(envfile),
                  "--label", label, live["Image"]).decode().strip()
        c = inspect(cid)
        if c["Image"] != live["Image"] or c["HostConfig"]["NetworkMode"] != "none" or c["HostConfig"].get("PortBindings"):
            raise RuntimeError("ISOLATION_FAILED")
        if not c.get("Mounts") or any(m.get("Name") == mounts[0]["Name"] or
            m.get("Source") == mounts[0]["Source"] or m.get("Type") != "volume" for m in c["Mounts"]):
            raise RuntimeError("MOUNT_ISOLATION_FAILED")
        say("OFFLINE_POSTGRES_ISOLATION=PASS")
        for _ in range(90):
            if subprocess.run([*D, "exec", cid, "pg_isready", "-h", "127.0.0.1", "-U", USER, "-d", DB],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(2)
        else:
            raise RuntimeError("OFFLINE_DB_NOT_READY")
        with dump.open("rb") as source, (out / "restore.log").open("wb") as log:
            subprocess.run([*D, "exec", "-i", cid, "pg_restore", "--exit-on-error",
                            "--single-transaction", "--no-owner", "--no-privileges",
                            "-U", USER, "-d", DB], stdin=source, stdout=log,
                           stderr=subprocess.STDOUT, check=True)
        say("BACKUP_RESTORE=PASS")
        def snapshot(path):
            path.write_bytes(run(*D, "exec", cid, "pg_dump", "-U", USER, "-d", DB,
                                 "--schema-only", "--no-owner", "--no-privileges"))
            return sections(path)
        before = snapshot(out / "before-schema.sql")
        if before != ps:
            raise RuntimeError("RESTORED_SCHEMA_MISMATCH")
        # Fingerprint every original ordinary/partitioned table using sorted
        # row hashes and counts; no row content is emitted or exported.
        def rows():
            raw = run(*D, "exec", cid, "psql", "-X", "-qAt", "-U", USER, "-d", DB,
                "-v", "ON_ERROR_STOP=1", "-c",
                """SELECT json_agg(json_build_array(n.nspname,c.relname) ORDER BY n.nspname,c.relname)
                   FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema')
                   AND n.nspname NOT LIKE 'pg_toast%'""").decode()
            return json.loads(raw)
        inventory = rows()
        ident = lambda x: '"' + x.replace('"', '""') + '"'
        def fingerprint():
            queries = []
            for schema, table in inventory:
                q = ident(schema) + "." + ident(table)
                label = (schema + "." + table).replace("'", "''")
                queries.append(f"SELECT '{label}',count(*),md5(coalesce(string_agg(h,'' ORDER BY h),'')) FROM (SELECT md5(row_to_json(t)::text) AS h FROM ONLY {q} t) f")
            query = "SELECT * FROM (" + " UNION ALL ".join(queries) + ") f ORDER BY 1;"
            return run(*D, "exec", "-i", cid, "psql", "-X", "-qAt", "-U", USER, "-d", DB,
                       "-v", "ON_ERROR_STOP=1", data=query.encode())
        data_before = fingerprint()
        with (out / "migration.log").open("wb") as log:
            subprocess.run([*D, "exec", "-i", cid, "psql", "-X", "-q", "-U", USER, "-d", DB,
                            "-v", "ON_ERROR_STOP=1"], input=migration.encode(), stdout=log,
                           stderr=subprocess.STDOUT, check=True)
        after = snapshot(out / "after-schema.sql")
        if set(after) != set(ps) | additions or any(after[k] != ps[k] for k in ps):
            raise RuntimeError("EXISTING_SCHEMA_CHANGED_OR_MISSING_ADDITIONS")
        mismatches = [k for k in sorted(additions)
                      if not equivalent_new_object(k, ds[k], after.get(k))]
        if mismatches:
            for k in mismatches:
                say("NEW_SCHEMA_OBJECT_MISMATCH=" + repr(k))
                say("\n".join(difflib.unified_diff(ds[k].splitlines(),
                    after.get(k, "").splitlines(), fromfile="DEV", tofile="REHEARSED", lineterm="")))
            raise RuntimeError("NEW_SCHEMA_OBJECT_MISMATCH")
        if after[STATUS_KEY] != ds[STATUS_KEY]:
            say("STATUS_CHECK_EQUIVALENT_ARRAY_CAST=PASS")
        # Confirm the expected CHECK constraint exists and is validated.
        checked = run(*D, "exec", cid, "psql", "-X", "-qAt", "-U", USER, "-d", DB,
                      "-v", "ON_ERROR_STOP=1", "-c",
                      "SELECT count(*) FROM pg_constraint WHERE conrelid='public.developer_api_keys'::regclass AND conname='developer_api_keys_status_check' AND contype='c' AND convalidated;").decode().strip()
        if checked != "1":
            raise RuntimeError("STATUS_CHECK_NOT_VALIDATED")
        say("STATUS_CHECK_VALIDATED=PASS")
        if data_before != fingerprint():
            raise RuntimeError("EXISTING_PRODUCTION_DATA_CHANGED_ON_CLONE")
        if digest != sha(dump):
            raise RuntimeError("SOURCE_BACKUP_CHANGED")
        for n, old_id in original.items():
            if inspect(n)["Id"] != old_id:
                raise RuntimeError("LIVE_CONTAINER_ID_CHANGED:" + n)
        result = {"archive_sha256": digest, "added_objects": len(additions),
                  "new_tables": len(TABLES), "original_tables_fingerprinted": len(inventory),
                  "original_data_fingerprint_sha256": hashlib.sha256(data_before).hexdigest(),
                  "existing_schema_preserved": True, "existing_rows_preserved": True,
                  "new_objects_equivalent": True, "status_check_validated": True,
                  "core_users_change_applied": False, "role_acl_rehearsal": False,
                  "live_database_modified": False, "production_service_replaced": False}
        (out / "migration-rehearsal-receipt.json").write_text(json.dumps(result, indent=2))
        say("ORIGINAL_TABLES_FINGERPRINTED=" + str(len(inventory)))
        say("EXISTING_PRODUCTION_DATA_PRESERVED=PASS")
        say("PRODUCTION_ONLY_OBJECTS_PRESERVED=PASS")
        say("ADDITIVE_SCHEMA_REHEARSAL=PASS")
        say("CORE_USERS_CHANGE_APPLIED=NO")
        say("ROLE_ACL_REHEARSAL=NOT_PERFORMED")
        say("RECEIPT=" + str(out / "migration-rehearsal-receipt.json"))
    finally:
        envfile.unlink(missing_ok=True)
        if not cid:
            try:
                c = inspect(name)
            except RuntimeError:
                c = None
            if c and (c["Config"].get("Labels") or {}).get("desifaces.purpose") == "offline-schema-rehearsal" and c["Image"] == live["Image"]:
                cid = c["Id"]
        if cid:
            run(*D, "rm", "-fv", cid)
    say("OFFLINE_REHEARSAL_CLEANUP=PASS")
    say("LIVE_DATABASE_MODIFIED=NO")
    say("PRODUCTION_SERVICE_REPLACED=NO")
    say("PRODUCTION_DEPLOYMENT=NOT_STARTED")

if __name__ == "__main__":
    main()
