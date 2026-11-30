# DEV101 V3 scene reservation recovery — release gate
Date: 2026-11-28. Scope: DEV first; PROD separately authorized.
Branch: fix/dev101-certified-v3-reservation-lease-20261126
Base: release/dev101-certified-20261123

## Incident and preserved artifact
- Stage: `0a3e18b8-8ee8-4d85-8d52-47372ecda50b`
- Original reservation: `77122b8a-e65c-4267-b4ca-ee2ac5238f66`
- Attempt: `99dced8c-50e1-4a10-a152-273cd69c40cd`
- Stitched media: `5a9658b4-8ad2-4332-ab38-7b5a71324fb7`
- Seven successful child clips; original 918-credit hold released with reason `expired`; no scene debit in latest read-only preflight.
- No clip regeneration, video restitch, mutation of old release row, or manual SQL debit.

## Strict release gates
1. GitHub CI for *exact immutable candidate SHA* green: shared-scene cinematic, Pricing renewal/expiry PostgreSQL, and full concurrent settlement/replay test.
2. A production-schema-compatible isolated E2E test exercises the recovery HTTP route, its Pricing service calls, scene/attempt review checkpoint, and purchased-credit lot accounting.
3. Inject crash (a) after replacement hold before stage pointer; (b) after credit commit before scene review; (c) during concurrent recovery; (d) after replacement reservation expires. Expected exactly one negative scene debit and zero new provider dispatch.
4. Test feature flag default off; with flag on but wrong stage allowlist, recovery must return 403 without debit.
5. Re-run the complete DEV101 critical paths including shared-dialogue audio timeline, Face, Audio, V3 fusion, group-photo mapping, locale/translation approval, web and mobile contracts. No silent fallback or changed price display.
6. Back up DEV state (immutable container IDs, compose config, source, DB). Use a targeted deploy; do not reset/rebase/clean detached working tree.
7. **Only after gates 1–6** and explicit operator signoff, enable in DEV only for stage listed above: `DF_V3_EXPIRED_SCENE_RECOVERY_ENABLED=1` and `DF_V3_EXPIRED_SCENE_RECOVERY_STAGE_ID=<stage UUID>`. Never expose these toggles in production for this one-off incident.
8. Verify recovery exactly once: durable Pricing `committed`, stage `awaiting_review`, attempt `succeeded`, correct media/review row, ledger one 918-credit debit, no new child or stitch job, account and purchased-lot summaries reconcile. Repeat same request; assert no extra debit.
9. Disable one-off recovery feature immediately after incident.
10. Production promotion only as separately approved immutable image digests after target PROD compatibility, backup/restore validation, and smoke tests.

## Stop conditions
- Any unresolved pricing, account, credit lot, scene lineage, or prior-charge discrepancy.
- Any non-green integration test; a CI pass on an older commit is insufficient.
- Any unknown or unhealthy dependent worker required for new video generation.
- Missing reproducible container revision/digest, incompatible live schema, or incomplete rollback.

## Production cutover and rollback principles
- Preserve existing PROD DB and current deployment image digests; do not copy DEV data or secrets.
- Do not revert PROD financial transactions by restoring a stale DB snapshot without reconciliation.
- Roll back only affected service image/configuration layers in reverse dependency order if new runtime fails, retaining incident evidence and audit rows.
- Verify Pricing reserve/commit/release, renewal, expiry, normal V3 scene video, seven-speaker flow, old artifact reuse and review before declaring launch.
- Observe active reservations near expiry, expired active jobs, continuous Pricing HTTP 400s, duplicate negative ledger events, scene `commit_pending` age and orphaned media.
- Production GO is conditional; Sunday morning is a target, not authorization to bypass any critical gate.

## Status at creation
- Previous 16 unit tests passed; GitHub-hosted PostgreSQL locking and concurrent Pricing finalize tests passed on previous candidate; live recovery not executed.
- Source candidate includes default-off, incident-stage-allowlisted recovery endpoint.
- This document is a release checklist, not a claim of certification.

## 2026-11-30 review: post-debit crash recovery
- Coordinator may select a `generating` scene with committed parent Pricing **only when** the latest attempt has a persisted `stitched_media_id`.
- Do not select released/expired `commit_pending` attempts with recorded terminal Pricing error; those require controlled recovery.
- After the replacement reservation successfully takes ownership of the scene, clear only the obsolete terminal commit error in the attempt checkpoint and retain the previous error for audit.
- Real PostgreSQL test `test_v3_scene_coordinator_recovery_sql.py` verifies both candidate branches using the actual coordinator query.
- CI success is necessary but not sufficient: no live recovery or full Pega/Audio/Face/Fusion/mobile regression may be inferred from targeted tests.

## One-time operator action (after full DEV integration certification and pinned deployment)
- Source: `scripts/ops/dev101-scene-recovery-run-once.sh`; not an unattended deployment or migration.
- Must run on `desifaces-dev` only. Set `DF_DEV_RECOVERY_EXECUTE=YES` and supply the verified `DF_DEV_RECOVERY_API_BASE` (local loopback or `https://dev-api.desifaces.ai`).
- Running fusion-extension container must already have `DF_V3_EXPIRED_SCENE_RECOVERY_ENABLED=1` and an exact `DF_V3_EXPIRED_SCENE_RECOVERY_STAGE_ID` allowlist for the one affected scene. These controls are default-off and should not be enabled in production.
- Runner performs the read-only preflight, prompts privately for the DEV user token, calls the exact recovery endpoint once, and checks one -918 ledger debit, committed Pricing, succeeded attempt, canonical original media and one review item.
- HTTP timeout/409/other failure is a stop condition: reconcile ledger and scene BEFORE any retry, do not regenerate providers or modify PostgreSQL manually.
- Remove both runtime feature flags after successful verification. Preserve the original released reservation and audit events. A successful script does not authorize PROD deployment; run full PROD readiness gate separately.
