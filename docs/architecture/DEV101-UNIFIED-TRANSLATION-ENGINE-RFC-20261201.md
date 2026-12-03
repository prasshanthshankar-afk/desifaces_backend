# desifaces Unified Translation Engine — architecture decision / release contract

Status: **PROPOSED, not deployed, not production-certified**  
Scope: DEV implementation and certification before any PROD authorization.  
Owner: Audio translation orchestration; Director owns human approval and canonical persistence.  
Release branches: existing DEV101 translator quality work must be integrated into one certified release; do not promote independent prompt-only patches.

## User outcome / immutable guarantees

A creator authors natural dialogue in a supported source locale, chooses a configured target locale, and receives an editable, comprehensible, speaker-aligned translation ready for explicit human review. User should never be asked to distort their original text to accommodate the provider. Invalid output is not silently approved, never sent to TTS, and never billed as video generation.

**Invariants:**
- Speaker, order, original utterance and source fingerprint never change during translation.
- Names, numbers, negation, tense, actions, obligations, metaphorical intent, emotion, gender and register are preserved unless author explicitly revises original.
- Every translation is *pending human approval* until Director validates explicit user acceptance; no machine-review flag is authorization to synthesize.
- No automatic provider fallback to an unapproved route; fallback candidates must be preconfigured and certified per source-target direction and separately documented. Unsupported directions fail explicitly.
- Provider outputs, audit comments and user content are untrusted; they cannot inject processing instructions.
- Fail closed on uncertain meaning; show an actionable failed line and preserve all other accepted drafts.
- Translation service does **not** reserve or consume credits, generate TTS, alter scene/workflow ownership, or write an approved canonical story.

## Root cause in current code (verified December 1)

`services/svc-audio/app/app/api/routes/dev101_translation_preview.py` loops over turns and calls `translate_approved`; on the first `DevTranslationRejected` returns HTTP 422 and loses all previous successful translations in the response. There is no persistent per-turn result.

`dev_provider_translation.py` resolves a single approved database provider route, creates provider draft then invokes `dev101_natural_speech.py`, which does one initial editorial candidate, independent audit, and one attempted correction. A second failed audit raises rejection. Browser "Retry" repeats the entire batch, and independent model judgment can reject valid nuance or accept incorrect nuance. This is a design failure, not a user-writing failure.

## Single language-agnostic pipeline

1. **Immutable source snapshot** — Director supplies authoritative thread ID, source fingerprint, target locale, exact ordered turn IDs, speaker map, approved language direction and conversation context. Validate request ownership and that snapshot still matches Director before any mutation or publication.
2. **Routing / policy** — canonical BCP-47 normalization, locale catalog lookup, capability metadata, provider-language mapping, approved direction and limits (budget, text, rate, concurrency). Configured provider selected once for a batch and bound into run metadata. Never guess a route or change it halfway.
3. **Context extraction** — prepare stable conversation glossary and semantic anchors: proper nouns, agent/action/recipient, negation, quantities, temporal order, emotional intention and social register. Build from complete dialogue; preserve ambiguities rather than invent facts. Store hashes or bounded redacted anchors, not unchecked model rationales.
4. **Provider translation** — generate turn drafts with surrounding context, protected terms and speaker gender (only when explicitly supplied). Authenticate and enforce max token/time budgets.
5. **Objective integrity preflight** — deterministic checks for empty text, wrong script where inappropriate for configured locale, unexpected language mixing, missing protected names/numbers, character limits, and duplicated/altered speaker or turn IDs. Script rules are metadata-driven, allowing genuine code mixing, shared scripts and intentional foreign names.
6. **Semantic audit** — separately evaluate source vs target for meaning, action ownership, negation, tense, number/name invariants, grammar, naturalness and cultural register. Model must return typed findings with a machine code and concise human explanation; uncertain verdict is NOT a pass.
7. **Bounded recovery** — attempt a targeted correction of the *failed turn only*, with original context, protected anchors and failure codes; re-run *both* objective and semantic checks. Max 2 corrective candidates after initial draft, with per-turn and batch deadlines. No recursive retry or infinite loops.
8. **Durable partial draft** — persist each successful validated turn immediately as a **nonapproved** draft; persist rejected turn and category for human intervention. Other turns are never recomputed if their input fingerprints and engine policy version match.
9. **Human review** — show source/translation side-by-side, status per turn and edit field. User can correct rejected output and request validation of the edit without recreating other turns. All lines must have nonempty text; no acceptance until explicit user action and Director checks bound source fingerprint, edit set, locale, speaker and authenticated owner.
10. **Canonical handoff** — Director alone stores explicit HITL approval and approved localized dialogue in canonical persistence. Audio TTS uses only this approved snapshot. Any changed source invalidates only affected turns and any context-sensitive dependent turns according to a versioned dependency policy.

## Durable state machine and key

Unique translation batch: (owner_user_id, director_thread_id, source_fingerprint, source_locale, target_locale, engine_policy_version).  
Turn key: (batch_id, turn_id, source_turn_hash, speaker_identity_hash).

Batch states: `created → processing → awaiting_user_review → approved`; terminal `blocked`, `expired`, `cancelled`.  
Turn states: `queued → translating → auditing → validated` or `needs_review`; user edits `edited_pending_audit → validated` or `needs_review`. `validated` does **not** mean approved.

Persist append-only attempt records (provider route/model/config version, timestamps, attempt number, result code, audit codes, latency, estimate of request cost, fingerprint); keep actual text in access-controlled records with retention and deletion rules. No credentials, JWTs or raw provider secrets in logs.

PostgreSQL schema additions (separate DEV migration, no ad-hoc edits):
- `translation_batches`: batch UUID, owner, thread, fingerprint, locales, config version, provider route ID, state, created/expires/updated timestamps, retry budget, request idempotency key
- `translation_turns`: batch, turn ID/order, speaker ID, source hash, encrypted/controlled source and current draft, status, audit summary, revision/version, updated time
- `translation_attempts`: batch, turn, attempt index, provider/model/route metadata, validation codes and duration; append-only, no secrets
- Strict unique keys, row ownership, optimistic version checks and transactional upserts. Client cannot submit spoofed `validated` or `approved` flags.

## API contract proposal — replace current all-or-nothing preview

`POST /api/audio/translation-batches` idempotently starts/resumes an owned batch. Authenticated Director-linked source snapshot required. Returns batch ID, state, source fingerprint and statuses; no approved flag.

`GET /api/audio/translation-batches/{id}` returns authorized batch with per-line `turn_id`, speaker, source, proposed translated text (if present), status and audit codes. Sensitive provider details stay server-side.

`POST /api/audio/translation-batches/{id}/turns/{turn_id}/retry` retries only a rejected turn within bounded budget; 409 on source/config mismatch. `POST .../edit` accepts a user-edited translation as **unapproved**, records revision and checks objective/semantic gates.

`POST /api/director/runs/{thread_id}/resume` remains sole HITL approval authority; checks all line identifiers, locales and fingerprint and requires explicit human approval. Translation API cannot make approved content.

All API calls support idempotency and small response bodies. Status codes: 400 invalid source, 401/403 unauthorized, 409 stale source/route revision, 422 unrecoverable quality requiring review (with individual turn summary), 429 budget/rate limit, 502/503 provider unavailable. Batch response must include preserved successes even when one turn is rejected.

## Locale and provider design

Configure direction-specific provider capabilities in the existing language/provider catalog: locale BCP-47, script(s), intentional code mixing rules, target style, register preferences, pronunciation/TTS support, provider-specific locale aliases and coverage. Hindi en-US→hi-IN is first certification. Every other language/region is onboarded through configuration, route approval and certification, not another language-specific Python execution branch.

Use existing Sarvam/Azure/Google adapter support; do not claim every direction currently available. Experimental providers or quality models are opt-in through approved route metadata. One editor/auditor cannot silently replace the official translation provider.

## Error resolution / UX contract

The most prominent CTA must be "Generate translation draft" when eligible. Show progress per stage. Once results return, show a wide original/translation comparison. Mark validated and rejected lines; jump to an affected line and allow edit/revalidate and retry **that one line**. Do not obscure validated turns or charge again for them. On maximum retries, clearly state "Needs your review" without endlessly prompting retry. Failed batches are not "approved". Do not show full raw rejected provider output or tokens in error telemetry.

## Certification matrix — hard production gates

1. Source identity: correct owner, invalid JWT, spoofed speaker/turn, changed fingerprint, changed target locale, stale edits and concurrent requests must fail safely.
2. Direction matrix: en-US→hi-IN, opposite direction when enabled, a non-Indian target locale, unsupported locale, provider config disabled, transliterating scripts with intentional borrowing, and same-language no-translation path.
3. Semantic golden cases with human-authored references: "How many dreams do we call impractical when what we really mean is that they scare us?" → "हम कितने सपनों को अव्यावहारिक कह देते हैं, जबकि असल में हम उनसे डर रहे होते हैं?"; "Fear calls itself practicality, and responsibilities make the delay feel responsible" preserving fear-as-practicality metaphor and perceived justification; negation, agent/action, digits, proper names and social register.
4. Fault injection: Cyrillic word in Hindi, changed speaker action, lost/changed number, nonsensical code mix, provider timeout, audit timeout, malformed JSON, service restart between turns, DB commit retry and concurrent duplicate requests.
5. 12-turn batch: fail turn 8, verify turns 1–7 remain stored, later good turns complete, retry only turn 8, provider invocation count unchanged for validated turns.
6. Per-turn budget and deadlines: no unbounded retries, no silent provider fallback; deterministic status and audit when exhausted.
7. HITL: user edit never auto-approves; explicit Director approved snapshot required; TTS rejects mismatched source fingerprint or missing approval.
8. Security: scoped auth, isolation between users, data retention, audit trace, no secrets in errors/logs.
9. Full DEV E2E: generate Group Photo Conversation in normal UI, review bilingual output, approve, TTS, video, Pricing single commit and reuse. Include previous >15-minute reservation lease certification.
10. PROD compatibility: existing pinned deployment/build, database migration rollback, no pricing/PROD changes until independent signoff. Compare live UI approved baseline before promotion.

## Implementation order and stop conditions

A. Freeze source and capture current exact Audio/web image; preserve rollback. Integrate DEV101 repair lineage and remove duplicate/obsolete patches.
B. Add new persistent per-turn translation engine and deterministic tests behind `DF_UNIFIED_TRANSLATION_ENGINE_ENABLED` default off.
C. Add batch API and client feature gate; preserve original API during migration, no silent fallback.
D. Certify run and edit/idempotency/resume security; UI guided workflow, golden cases and international locale matrix.
E. Activate only for DEV cohort; compare full E2E and rollback; production requires explicit release authorization.

No "complete" claim until all launch gates pass, including live provider results and human review. Current prompt-only correction and UI improvements are interim, not final engine certification.

## 2026-12-01 implementation update — testable DEV foundations

Implemented, feature-gated and **not enabled**:
- `unified_translation_engine.py`: source-bound deterministic batch orchestration; skip machine-validated and human-edited pending-approval lines; fail independently by turn; stop automatic retries of failed lines
- `unified_translation_store.py`: owner-scoped PostgreSQL storage and session advisory lock; provider route pin; mutable revision control; two explicit per-line user retries; append-only outcome and hashed human edit audit
- `unified_translation_director.py`: strict parsing of Director checkpoint's ordered scene dialogue, source fingerprint, locale, speaker map
- `unified_translation_processor.py`: uses existing approved translation route, natural speech correction and *independent* audit once (does **not** re-audit and re-edit using a competing engine); each completed line persists; batch processing failures back off and block after three unexpected errors
- `unified_translation_worker.py`: optional separate worker that can discover queued batches, process with exclusive advisory lock and resume after crashes
- `dev101_unified_translation.py`: default-off JWT-authenticated batch create/status, bounded one-line retry and user-authored correction APIs. No approval endpoint.
- DEV-only PostgreSQL migration and isolated regression/PostgreSQL certification workflows.

**Human correction policy**: an explicit user-edited line is stored as `edited_pending_approval`, not `validated`. This is deliberately distinct from an AI quality pass. A creator's correction is not blocked by a subjective automatic judge, but remains **unapproved** until Director confirms the same live source fingerprint, all text and every speaker/locale plus explicit human approval. Deterministic text/safety rules and abuse limits must remain enforced. This replaces the earlier proposed rule requiring an independent AI semantic audit before every human edit can be reviewed; it prevents endless false-rejection cycles while maintaining the authorized HITL boundary.

**Security and operational open gates:** Source-to-Director integration relies on a fixed in-network Director hostname and must be tested against actual DEV network/service port. The Audio service's DEV configuration, JWT validation and default-off flag must be certified with the new schema. The optional worker is not deployed. The new web client does not yet consume batch status or per-line edit/retry routes; old translation preview remains active. No real-provider global-locale matrix or live HITL-to-TTS integration test has run. No claim of production readiness.
