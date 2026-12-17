# Piku DEV release freeze — 2026-12-17

**Disposition: FROZEN in DEV; production promotion is a separate controlled release.**

The product owner approved freezing this release after the browser acceptance on 2026-12-17. Do not move the source freeze branch or change the frozen Assistant code in place. Any future change requires a separately identified candidate, regression testing, and new acceptance.

## Exact release identity

| Item | Pinned value |
|---|---|
| Backend repository | prasshanthshankar-afk/desifaces_backend |
| Source freeze branch | release/frozen-piku-dev-20261217 |
| Immutable source commit | `927f00ecf99ef21e5e690fd27abb278a9719f278` |
| Observed activated DEV Docker image ID | `sha256:d02b4267b2c899aba3196ac22426a53891524a0611ea8f01a591e89a54105eeb` |
| DEV service | df-svc-assistant |
| DEV host | desifaces-dev |
| Guarded verification script commit | `393f4cf26bb7802973554dcda8b88206112e690a` |
| CI evidence | https://github.com/prasshanthshankar-afk/desifaces_backend/actions/runs/50132239425 |
| Observed DEV verification receipt | `/home/azureuser/desifaces-releases/piku-20261217T191402Z-2948281` |

The freeze branch points to the exact certified immutable commit. The observed Docker image ID is a local DEV image identity, not a published registry digest; verify the identity on the promotion host or after transporting the image. Do not assume a rebuild will produce the same digest.

## Certification evidence

- CI: 81 tests passed; DEV and PROD Compose contracts passed.
- DEV runtime: source revision verified, live copied source bytes matched the certified source; existing Assistant container was already active, no rebuild or cutover performed.
- Isolated DEV canary: readiness, model provider, 31 historical-cost tests, 7 conversation/canonical-final regression tests, real DEV schema and read-only query probe, and Core/Director/Dashboard/Pricing health passed.
- Web routing and unauthenticated-chat rejection passed. Other running containers unchanged.
- Browser acceptance: owner supplied successful latest multi-person final video status, actual linked video-generation charge, and generation-specific recorded refund/net-charge answers in the same conversation. Earlier balance and current-month consumption examples returned account values. No customer records, IDs or amounts are included here.
- The release uses canonical customer-visible final video records and preserves scoped generation/media references through follow-up questions. Historical charge/refund answers rely on correlated reservation/ledger records; incomplete correlations do not establish a total or zero refund.
- Limits: browser results are owner-observed; comprehensive cross-account isolation and unrestricted conversational coverage were not independently certified. The live canary rejected unauthenticated chat, but that is not equivalent to a two-account isolation test.

## Production handoff

- No production operation was performed by this Piku freeze. Coordinate promotion with the separately managed production release rather than staging a competing set.
- Keep the frozen source and observed image identity pinned. If using a newly built image, verify source and runtime bytes and re-run the canary before promotion; do not treat a different image ID as identical.
- Confirm production environment/configuration, route authority, customer-data boundaries, rollback retention, and authenticated test-account checks before promotion. Record the resulting source/image identities and acceptance evidence.
- No pricing, wallet, reservation, generation stack, storage, customer records, UI, or other service changes are authorized by this freeze.
