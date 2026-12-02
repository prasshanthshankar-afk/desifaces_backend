-- DEV101 candidate, default-off. Apply only to DEV after isolated restore
-- and compatibility check. No approvals, Pricing, TTS, or media writes.
BEGIN;

CREATE TABLE IF NOT EXISTS public.dev101_translation_batches (
  batch_key text PRIMARY KEY CHECK (batch_key ~ '^[0-9a-f]{64}$'),
  owner_user_id uuid NOT NULL REFERENCES core.users(id),
  director_thread_id text NOT NULL,
  source_fingerprint text NOT NULL CHECK (source_fingerprint ~ '^[0-9a-f]{64}$'),
  source_locale text NOT NULL,
  target_locale text NOT NULL,
  policy_version text NOT NULL,
  provider_route_id text,
  scene_context text NOT NULL DEFAULT '',
  processing_lease_until timestamptz,
  processing_failures integer NOT NULL DEFAULT 0 CHECK(processing_failures BETWEEN 0 AND 3),
  state text NOT NULL DEFAULT 'created'
    CHECK (state IN ('created','processing','awaiting_user_review','blocked','cancelled')),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (owner_user_id,director_thread_id,source_fingerprint,
          source_locale,target_locale,policy_version)
);

CREATE TABLE IF NOT EXISTS public.dev101_translation_turns (
  batch_key text NOT NULL REFERENCES public.dev101_translation_batches(batch_key)
    ON DELETE CASCADE,
  turn_id text NOT NULL,
  turn_order integer NOT NULL CHECK (turn_order >= 0 AND turn_order < 12),
  speaker text NOT NULL,
  speaker_gender text NOT NULL CHECK (speaker_gender IN ('male','female')),
  source_hash text NOT NULL CHECK (source_hash ~ '^[0-9a-f]{64}$'),
  source_text text NOT NULL,
  translated_text text NOT NULL DEFAULT '',
  state text NOT NULL DEFAULT 'queued'
    CHECK (state IN ('queued','translating','auditing','validated','needs_review','edited_pending_approval')),
  quality_code text NOT NULL DEFAULT '',
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
  manual_retries integer NOT NULL DEFAULT 0 CHECK(manual_retries BETWEEN 0 AND 2),
  revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(batch_key,turn_id),
  UNIQUE(batch_key,turn_order)
);

CREATE TABLE IF NOT EXISTS public.dev101_translation_attempts (
  batch_key text NOT NULL,
  turn_id text NOT NULL,
  turn_revision integer NOT NULL CHECK (turn_revision >= 1),
  attempt_number integer NOT NULL CHECK (attempt_number BETWEEN 1 AND 3),
  provider_route_id text,
  model_code text,
  result_code text NOT NULL,
  duration_ms integer CHECK (duration_ms >= 0),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (batch_key,turn_id,turn_revision,attempt_number),
  FOREIGN KEY(batch_key,turn_id)
    REFERENCES public.dev101_translation_turns(batch_key,turn_id)
    ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS public.dev101_translation_human_edits (
  batch_key text NOT NULL,
  turn_id text NOT NULL,
  turn_revision integer NOT NULL CHECK(turn_revision >= 1),
  actor_user_id uuid NOT NULL REFERENCES core.users(id),
  previous_text_sha256 text NOT NULL CHECK(previous_text_sha256 ~ '^[0-9a-f]{64}
  ON public.dev101_translation_batches(owner_user_id,created_at DESC);
CREATE INDEX IF NOT EXISTS dev101_translation_turns_state_idx
  ON public.dev101_translation_turns(batch_key,state);

-- Explicit role GRANTs and a least-privilege access policy must be
-- reviewed before an API uses these tables. Application query predicates
-- alone are not sufficient for an externally exposed endpoint.
COMMIT;
),
  edited_text_sha256 text NOT NULL CHECK(edited_text_sha256 ~ '^[0-9a-f]{64}
  ON public.dev101_translation_batches(owner_user_id,created_at DESC);
CREATE INDEX IF NOT EXISTS dev101_translation_turns_state_idx
  ON public.dev101_translation_turns(batch_key,state);

-- Explicit role GRANTs and a least-privilege access policy must be
-- reviewed before an API uses these tables. Application query predicates
-- alone are not sufficient for an externally exposed endpoint.
COMMIT;
),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(batch_key,turn_id,turn_revision),
  FOREIGN KEY(batch_key,turn_id)
    REFERENCES public.dev101_translation_turns(batch_key,turn_id)
    ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS dev101_translation_batches_owner_idx
  ON public.dev101_translation_batches(owner_user_id,created_at DESC);
CREATE INDEX IF NOT EXISTS dev101_translation_turns_state_idx
  ON public.dev101_translation_turns(batch_key,state);

-- Explicit role GRANTs and a least-privilege access policy must be
-- reviewed before an API uses these tables. Application query predicates
-- alone are not sufficient for an externally exposed endpoint.
COMMIT;
