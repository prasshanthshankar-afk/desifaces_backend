# Apple guideline 1.2 — internal remediation checkpoint
**Date:** 2026-12-26 (US Eastern). Internal only; not a compliance certification.
**Base:** d7b72bd58107622ecdc1d3fea2351f9400345674 (existing December DEV feature reference; not verified as the live host revision).
**Review:** app 2.1.0 (46), submission af79786c-c59a-45e0-a1c7-42288ccc1613; rejection text supplied by owner.

## First isolated fix
Face Studio prompt moderation had two fail-open paths (unconfigured provider and exceptions). Missing or invalid moderation severities could be interpreted as zero. The candidate now fails closed and marks failures retryable; it bumps the policy version so previous queue validations must be rechecked. No new provider, resource, key, or payment change. Local tests ran the actual candidate module with provider/SDK stubs and real shared safety contracts: 8/8 cases passed. This is not DEV deployment or end-to-end certification.

## Remaining release gates
- Pin deployed DEV/PROD revisions and submitted iOS binary source; compare the isolated candidate against them. Do not merge or deploy automatically.
- Inventory native bundled presets and live remote catalog, translations, onboarding/feature examples, and cached catalog revisions; include labels and IDs in an authenticated export. Verify removed items and invalidate caches; record reasons without exposing bad content.
- Verify every generation path: original prompt, transformed/translated prompt, user-edit instructions, selected variants and catalog values; source/upload/reuse images and generated images/video/audio before release. Ensure real-person edit and consent policies prevent sexualized or intimate edits, with no user-accessible unmoderated results.
- Reuse existing authenticated support request and admin workflows for a dedicated offensive-content report flow; validate allowed topic/product-area values, authorization, reference IDs, confirmation and enforcement. Establish and test warning/removal/suspension/ban with an administrator process. If no in-app social discovery exists, verify account-to-account isolation and protected media access using two test identities.
- Run safe positive controls and negative/adversarial cases (including provider failure, multilingual and remote content), all studios, direct/API and client routes, credit ledger, cleanup, and production regression guards. Use only isolated data and no paid calls. Do not claim results not observed.
- Verify actual Apple prices against the owner-approved canonical pricing and platform-specific catalog. Business Yearly differs from earlier recorded USD baseline; do not alter or confirm until resolved.
- Add the correct functional EULA link to every App Store description localization if using Apple's standard EULA; otherwise verify the existing custom agreement path.
- Produce a single factual reviewer PDF only after gates pass, with complete catalog index, removed templates/reasons, redacted policy pattern inventory, and dated test evidence. Record the review build on a physical device: complete templates, blocked custom prompt and source image, report flow and confirmation, and blocking or proven absence of cross-user discovery. Use a no-login, nonexpiring public video link with no secrets or private user data.
- Leave Apple submission unresolved until documentation and recording are ready. Android, Stripe and production billing remain untouched.
