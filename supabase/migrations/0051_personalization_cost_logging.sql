-- AI cost logging (E1a). Forward migration per CLAUDE.md/AGENTS.md. Apply after 0050, BEFORE deploying
-- the API code that records AI drafting usage (the worker changes need nothing new from this file).
--
-- Migration review
--   Purpose:        cost_micros (micro-rupees) was never filled. The worker now writes it on every
--                   generation attempt and adds it to personalization_usage_daily (columns and grants
--                   exist since 0027/0028). Interactive AI drafting and company analysis run in the API
--                   process and recorded nothing; they now add one 'DRAFT' usage row per workspace and day.
--                   The monthly AI budget (cost.py) sums cost_micros over every kind.
--   Creates:        policies personalization_usage_daily_api_insert / _api_update.
--   Modifies:       constraint personalization_usage_daily_kind_check (re-created with 'DRAFT' added;
--                   every existing value kept).
--   Deletes:        nothing.
--   Constraints:    the kind check is added NOT VALID, then VALIDATEd (existing rows only use the old
--                   values, so validation cannot fail).
--   Indexes:        none. The budget read sums at most ~31 days x 4 kinds per workspace via the
--                   primary key (workspace_id, usage_day, kind).
--   RLS/security:   app_api may INSERT and UPDATE personalization_usage_daily counters, only in the
--                   transaction's workspace (same USING / WITH CHECK as the worker policies). It already
--                   could SELECT them (0027). No user-supplied value is written: tokens come from the
--                   provider's response, cost from server settings.
--   Functions/triggers: none.
--   Existing data:  no rewrite.
--   Application:    old code keeps working (it never writes 'DRAFT'). New API code without this
--                   migration logs a warning and skips the usage row (savepoint); drafting still works.
--   Risk:           low.
--   Rollback:       DROP POLICY the two policies; REVOKE the two grants below; restore the old kind
--                   check (only after DELETE FROM personalization_usage_daily WHERE kind = 'DRAFT').

BEGIN;

ALTER TABLE public.personalization_usage_daily DROP CONSTRAINT personalization_usage_daily_kind_check;
ALTER TABLE public.personalization_usage_daily ADD CONSTRAINT personalization_usage_daily_kind_check
    CHECK (kind IN ('GENERATION', 'PREVIEW', 'FETCH', 'DRAFT')) NOT VALID;
ALTER TABLE public.personalization_usage_daily VALIDATE CONSTRAINT personalization_usage_daily_kind_check;

CREATE POLICY personalization_usage_daily_api_insert ON public.personalization_usage_daily
FOR INSERT TO app_api WITH CHECK (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT INSERT (workspace_id, usage_day, kind, units, input_tokens, output_tokens, cost_micros, updated_at)
    ON public.personalization_usage_daily TO app_api;

CREATE POLICY personalization_usage_daily_api_update ON public.personalization_usage_daily
FOR UPDATE TO app_api
USING (workspace_id = (SELECT public.app_current_workspace_id()))
WITH CHECK (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT UPDATE (units, input_tokens, output_tokens, cost_micros, updated_at)
    ON public.personalization_usage_daily TO app_api;

COMMENT ON COLUMN public.personalization_usage_daily.cost_micros IS
    'Micro-rupees (1 Rs = 1,000,000) of the model calls counted in this row (app/modules/personalization/cost.py).';
COMMENT ON COLUMN public.message_generation_attempts.cost_micros IS
    'Micro-rupees of this attempt''s model call (app/modules/personalization/cost.py); NULL = no call was made.';

-- Postflight: fail the whole migration if anything above is missing.
DO $postflight$
BEGIN
    IF NOT pg_catalog.has_column_privilege('app_api', 'public.personalization_usage_daily', 'cost_micros', 'INSERT')
       OR NOT pg_catalog.has_column_privilege('app_api', 'public.personalization_usage_daily', 'cost_micros', 'UPDATE') THEN
        RAISE EXCEPTION '0051: app_api grants missing';
    END IF;
    IF (SELECT pg_catalog.count(*) FROM pg_catalog.pg_policies WHERE schemaname = 'public' AND policyname IN (
            'personalization_usage_daily_api_insert', 'personalization_usage_daily_api_update')) <> 2 THEN
        RAISE EXCEPTION '0051: policies missing';
    END IF;
END
$postflight$;

COMMIT;
