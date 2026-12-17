# Consolidated production release — translation compatibility candidate
This is an inactive Git candidate. It does not deploy, write production data,
change a frozen branch, or certify a Docker image. The target is one production
runtime set retaining the existing database, Redis, storage and production secrets.
The lock records the web and latest Piku freeze; every other image must be matched
to the actual DEV effective runtime and final staged manifest before activation.

The existing production web uses legacy TTS translation; the frozen DEV web and
Director require pre-approved localization for cross-language stories. A global
flag toggle alone is not compatible with the approved pilot-only rollout. The
overlay keeps the DEV HITL path and server-side approval checks, always preserves
human plan review, enables legacy TTS translation only for verified nonpilot
identities under valid production configuration, and maintains strict review on
invalid/unknown identity or configuration. New checkpoints carry the server mode;
older saved review checkpoints use authenticated capability rather than inferring
legacy mode from an authorization error. Existing approved localized turns retain
their validation and are not discarded.

The preparation script is intentionally identity-gated. Supply exact original
files (UTF-8 bytes, not reconstructed text) named:

- `director_graph.py`: the **actual imported** DEV shared graph; reference Git
  revision 9b22ab7bde52b837744f7961d5451577e0432031, services/shared/python/desifaces_shared/v3/director_graph.py.
  The staged Git baseline f0e0cf9 has an older graph, so do not substitute it.
- `experience_compiler.py`: the effective Director source, recorded at d72c7030
  under release/runtime-parity/20261217/services/df-svc-director/app/app/.
- `MultiPersonDirector.tsx`: frozen web revision ecef480a, web/components/.
- `dev101_unified_translation.py`: staged candidate at ba6b07d2, under
  release/candidates/translation-production-pilot/api/routes/.

The graph baseline hash must be verified inside both DEV Director runtime roles;
do not override a mismatch. Mount/build the common policy module at the actual
`desifaces_shared.v3` imported path in both Director roles and Audio API,
and use the same valid production cohort settings on all affected roles.
The route must be reachable via the web's authenticated proxy. Do not change
DEV source, production data or payment policy when preparing images.

Run the preparation and local logic tests before building candidate images:

```
python3 prepare-cohort-sources.py /path/to/verified-input /path/to/new-output
python3 test_translation_rollout_policy.py
python3 test_cohort_overlay.py /path/to/new-output
python3 test_cohort_compiler.py /path/to/new-output
python3 test_cohort_capability.py /path/to/new-output ../services/unified_translation_policy.py
```

The four tests plus graph, compiler and authenticated capability tests passed
locally (18 tests total). They use fake dependencies or mocked authenticated
claims; not a Next.js build, real PostgreSQL/provider integration, or production
acceptance. The generated source identity must be recorded with the actual
immutable built images. The final gate must retain old production services and
traffic until the outstanding live evidence in release-lock.json is satisfied.
No production cutover is authorized by this candidate.
