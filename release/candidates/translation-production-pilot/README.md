# Translation production-pilot candidate (not deployment-certified)

This isolated candidate is based on the exact known source revisions for the
DEV unified translation engine, and the runtime API router overlay. It does
not modify canonical sources, deploy containers, or route production traffic.

- DEV-only preview and Azure host attestation retain their original behavior.
- Production requires the unified engine flag, separate pilot opt-in and a
  restricted UUID allowlist. Experimental DEV-provider flag must be off.
- Only authenticated cohort owners may start/read/edit/retry batches;
  pending worker queries are filtered to the same production pilot cohort.
- The existing Director ownership and route-approval logic is unchanged.
- This is not a production-wide feature flag. Production provider authorization,
  routing configuration, owned test account, existing customer compatibility,
  and an end-to-end test must be verified before broader rollout.

Run test_policy.py for isolated policy tests. Run preflight.py on DEV and PROD
to verify the exact runtime baseline and existing credential/catalog inventory.
No secrets are printed and database transactions are read-only.
