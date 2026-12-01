#!/usr/bin/env bash
# DEV-only, read-only reconciliation of completed 918-credit scene with its
# replacement reservation and purchased-credit lot allocation audit trail.
# Does not write or alter the running database.
set -Eeuo pipefail
[[ "$(hostname -s)" == "desifaces-dev" ]] || { echo "BLOCK: wrong host"; exit 2; }
echo "===== DEV101 FINANCIAL LOT RECONCILIATION ====="
result="$(docker exec -i desifaces-db sh -c \
  'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
BEGIN READ ONLY;
WITH target AS (
 SELECT
 '9749d12a-221b-4c2c-8eda-ec912985d693'::uuid AS uid,
 '0a3e18b8-8ee8-4d85-8d52-47372ecda50b'::text AS stage,
 '77122b8a-e65c-4267-b4ca-ee2ac5238f66'::uuid AS old_rid
),
debit AS (
 SELECT e.reservation_id, count(*) AS events,
        coalesce(sum(e.credits_delta),0)::numeric AS total
 FROM public.pricing_credit_ledger_events e CROSS JOIN target t
 WHERE e.user_id=t.uid
   AND e.credits_delta<0
   AND e.idempotency_key LIKE
      ('consume:svc-fusion-extension:v3-scene:' || t.stage || ':commit:%')
 GROUP BY e.reservation_id
),
debit_summary AS (
 SELECT count(*) AS reservation_count,
        coalesce(sum(events),0) AS event_count,
        coalesce(sum(total),0)::numeric AS credit_delta
 FROM debit
),
settled AS (
 SELECT r.id,r.status,r.user_id,r.reserved_credits,
        r.allocations_json,r.funding_summary_json,
        r.quote_json
 FROM public.pricing_credit_reservations r
 JOIN debit d ON d.reservation_id=r.id
),
allocation AS (
 SELECT s.id AS reservation_id,
        item->>'lot_id' AS lot_id,
        item->>'bucket_type' AS bucket,
        coalesce(nullif(item->>'amount','')::numeric,0) AS amount
 FROM settled s CROSS JOIN LATERAL jsonb_array_elements(
  CASE WHEN jsonb_typeof(s.allocations_json->'allocations')='array'
  THEN s.allocations_json->'allocations' ELSE '[]'::jsonb END
 ) item
),
consumption AS (
 SELECT s.id AS reservation_id,
        item->>'lot_id' AS lot_id,
        item->>'bucket_type' AS bucket,
        coalesce(nullif(item->>'amount','')::numeric,0) AS amount
 FROM settled s CROSS JOIN LATERAL jsonb_array_elements(
  CASE WHEN jsonb_typeof(s.funding_summary_json->'consumed')='array'
  THEN s.funding_summary_json->'consumed' ELSE '[]'::jsonb END
 ) item
),
original AS (
 SELECT r.status, r.reserved_credits,
   r.funding_summary_json->>'released_reason' AS released_reason
 FROM public.pricing_credit_reservations r CROSS JOIN target t
 WHERE r.id=t.old_rid AND r.user_id=t.uid
),
alloc_summary AS (
 SELECT count(*) AS n, coalesce(sum(amount),0)::numeric AS total,
        coalesce(sum(amount) FILTER(WHERE bucket='purchased'),0)::numeric AS purchased
 FROM allocation
),
consumed_summary AS (
 SELECT count(*) AS n, coalesce(sum(amount),0)::numeric AS total,
        coalesce(sum(amount) FILTER(WHERE bucket='purchased'),0)::numeric AS purchased
 FROM consumption
),
lot_membership AS (
 SELECT count(*) AS n,
  count(*) FILTER(WHERE l.id IS NOT NULL AND l.user_id=t.uid
    AND l.bucket_type=a.bucket AND l.remaining_amount>=0
    AND l.reserved_amount>=0 AND l.reserved_amount<=l.remaining_amount) AS valid
 FROM allocation a CROSS JOIN target t
 LEFT JOIN public.pricing_credit_lots l ON l.id::text=a.lot_id
),
account_summary AS (
 SELECT a.balance_credits,a.reserved_credits
 FROM public.pricing_credit_accounts a CROSS JOIN target t
 WHERE a.user_id=t.uid
)
SELECT
 CASE
 WHEN ds.reservation_count<>1 OR ds.event_count<>1 OR ds.credit_delta<>-918
    THEN 'BLOCK:debit_count_or_amount'
 WHEN (SELECT count(*) FROM settled)<>1
    OR (SELECT count(*) FROM settled WHERE status='committed' AND reserved_credits=918)<>1
    THEN 'BLOCK:settled_reservation'
 WHEN (SELECT count(*) FROM original WHERE status='released'
   AND reserved_credits=918 AND released_reason='expired')<>1
    THEN 'BLOCK:original_reservation'
 WHEN a.total<>918 OR c.total<>918 THEN 'BLOCK:allocation_or_consumption_total'
 WHEN a.n<>c.n OR EXISTS(
    SELECT 1 FROM allocation x FULL JOIN consumption y
      ON x.reservation_id=y.reservation_id AND x.lot_id=y.lot_id AND x.bucket=y.bucket
    WHERE x.amount IS DISTINCT FROM y.amount
 ) THEN 'BLOCK:allocation_consumption_lineage'
 WHEN lm.n<>lm.valid OR lm.n<>a.n THEN 'BLOCK:lot_ownership_or_invariant'
 WHEN EXISTS(
   SELECT 1 FROM public.pricing_credit_reservations r CROSS JOIN target t
   WHERE r.user_id=t.uid AND r.job_ref=t.stage AND r.status='reserved'
 ) THEN 'BLOCK:orphaned_reserved_scene_hold'
 WHEN acct.balance_credits<0 OR acct.reserved_credits<0
     OR acct.reserved_credits>acct.balance_credits
     THEN 'BLOCK:account_invariant'
 ELSE 'CREDIT_LOT_RECONCILIATION=PASS'
 END || '|debits=' || ds.event_count
     || '|delta=' || ds.credit_delta
     || '|allocated=' || a.total
     || '|consumed=' || c.total
     || '|purchased_allocated=' || a.purchased
     || '|purchased_consumed=' || c.purchased
     || '|lots=' || lm.n
FROM debit_summary ds
CROSS JOIN alloc_summary a CROSS JOIN consumed_summary c
CROSS JOIN lot_membership lm CROSS JOIN account_summary acct;
COMMIT;
SQL
)"
printf '%s\n' "$result"
grep -q '^CREDIT_LOT_RECONCILIATION=PASS|' <<< "$result" || {
  echo "BLOCK: financial lot reconciliation failed; no data changed" >&2; exit 1;
}
echo "READ_ONLY_FINANCIAL_CERTIFICATION=PASS"
