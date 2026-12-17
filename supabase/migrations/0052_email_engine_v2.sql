-- Email engine v2 (E2). Forward migration per CLAUDE.md/AGENTS.md. Apply after 0051, BEFORE deploying
-- the API and personalization worker code of E2.
--
-- Migration review
--   Purpose:        Engine v2 (per workspace: defaults.email_engine.version = 'v2') caches one segment
--                   playbook per campaign and persona, and logs per email what it did (angle, subject
--                   strategy, CTA type, evidence level, judge scores, cost, fallback reason).
--                   - The playbook cache reuses personalization_research_cache (per workspace, TTL,
--                     purge, RLS and grants already exist) with a new source 'PLAYBOOK'.
--                   - tags jsonb on message_generations (sent emails) and personalization_previews
--                     (samples), written by the worker.
--   Creates:        columns message_generations.tags, personalization_previews.tags.
--   Modifies:       constraint personalization_research_cache_source_check (re-created with 'PLAYBOOK';
--                   'WEBSITE' kept).
--   Deletes:        nothing.
--   Constraints:    source check added NOT VALID, then VALIDATEd (existing rows are all 'WEBSITE').
--                   tags: a JSON object of at most 4096 bytes, or NULL.
--   Indexes:        none (tags are read per row; results by tag are E6).
--   RLS/security:   app_worker_general gets UPDATE on the two new columns only, under the existing row
--                   policies of both tables (same workspace). No new reader: app_api reads neither column
--                   yet. tags hold no contact data (labels, scores, the angle name, rupee cost).
--                   Playbook rows hold campaign product data, never lead data; same tenant scope as
--                   website text.
--   Functions/triggers: none.
--   Existing data:  no rewrite; new columns are NULL.
--   Application:    old code never writes 'PLAYBOOK' or tags. New code writes tags only for v2 emails, so
--                   v1 works before this migration; v2 before it would fail to cache playbooks (logged,
--                   paid again per email) and fail to save tags -> apply this first.
--   Risk:           low (two nullable columns, one widened check).
--   Rollback:       DELETE FROM personalization_research_cache WHERE source = 'PLAYBOOK'; restore the
--                   source check with ('WEBSITE'); REVOKE the two column grants; DROP the two columns.

BEGIN;

ALTER TABLE public.personalization_research_cache DROP CONSTRAINT personalization_research_cache_source_check;
ALTER TABLE public.personalization_research_cache ADD CONSTRAINT personalization_research_cache_source_check
    CHECK (source IN ('WEBSITE', 'PLAYBOOK')) NOT VALID;
ALTER TABLE public.personalization_research_cache VALIDATE CONSTRAINT personalization_research_cache_source_check;

ALTER TABLE public.message_generations ADD COLUMN tags jsonb;
ALTER TABLE public.message_generations ADD CONSTRAINT message_generations_tags_check CHECK (
    tags IS NULL OR (pg_catalog.jsonb_typeof(tags) = 'object' AND pg_catalog.octet_length(tags::text) <= 4096)
);
GRANT UPDATE (tags) ON public.message_generations TO app_worker_general;

ALTER TABLE public.personalization_previews ADD COLUMN tags jsonb;
ALTER TABLE public.personalization_previews ADD CONSTRAINT personalization_previews_tags_check CHECK (
    tags IS NULL OR (pg_catalog.jsonb_typeof(tags) = 'object' AND pg_catalog.octet_length(tags::text) <= 4096)
);
GRANT UPDATE (tags) ON public.personalization_previews TO app_worker_general;

COMMENT ON COLUMN public.message_generations.tags IS
    'Engine v2 log of this email: persona, evidence_level, angle, subject_strategy, cta_type, words, link, judge scores, rewrites, cost_micros, fallback_reason (app/modules/personalization/engine_v2.py). NULL for v1.';
COMMENT ON COLUMN public.personalization_previews.tags IS
    'Engine v2 log of this sample (same shape as message_generations.tags). NULL for v1.';

-- Postflight: fail the whole migration if anything above is missing.
DO $postflight$
BEGIN
    IF NOT pg_catalog.has_column_privilege('app_worker_general', 'public.message_generations', 'tags', 'UPDATE')
       OR NOT pg_catalog.has_column_privilege('app_worker_general', 'public.personalization_previews', 'tags', 'UPDATE') THEN
        RAISE EXCEPTION '0052: tags grants missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint WHERE conname = 'personalization_research_cache_source_check'
                   AND pg_catalog.pg_get_constraintdef(oid) LIKE '%PLAYBOOK%') THEN
        RAISE EXCEPTION '0052: source check not widened';
    END IF;
END
$postflight$;

COMMIT;
