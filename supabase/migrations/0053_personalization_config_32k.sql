-- Larger campaign objective for email engine v2 e2-6 (approved first email templates). Forward migration
-- per CLAUDE.md/AGENTS.md. Apply after 0052, BEFORE deploying the e2-6 API and personalization worker.
--
-- Migration review
--   Purpose:        The objective of a v2 campaign carries the project's product data, which now adds
--                   first_emails, buyer_roles and not_business_buyers (~6 KB): about 15.2 KB in all, over
--                   the old 16384-byte check's safe margin (the app refuses over 15000). The app now allows
--                   30000 (MAX_CONFIG_BYTES); this check allows 32768.
--   Creates:        nothing.
--   Modifies:       constraint campaign_sequences_personalization_config_check (re-created: 16384 -> 32768
--                   bytes; still a JSON object or NULL).
--   Deletes:        nothing.
--   Constraints:    the same check with a larger limit. Every existing row is <= 16384, so it validates.
--   Indexes:        none.
--   RLS/security:   unchanged (no grants, no policies).
--   Functions/triggers: none.
--   Existing data:  none changed. ADD CONSTRAINT scans campaign_sequences once (small table) under a short
--                   ACCESS EXCLUSIVE lock.
--   Application:    old code keeps working: it never writes more than 15000 bytes. Only the e2-6 code
--                   writes larger objectives, so apply this first.
--   Risk:           low (a widened size limit).
--   Safe to rerun:  yes (DROP ... IF EXISTS, then ADD; one transaction).
--   Rollback:       re-create the check with 16384, only while no row is larger:
--                   SELECT max(octet_length(convert_to(personalization_config::text, 'UTF8')))
--                   FROM public.campaign_sequences;
--
-- PREPARED ONLY. Do not apply to any shared/staging/production environment without the project
-- owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

ALTER TABLE public.campaign_sequences
    DROP CONSTRAINT IF EXISTS campaign_sequences_personalization_config_check;
ALTER TABLE public.campaign_sequences
    ADD CONSTRAINT campaign_sequences_personalization_config_check CHECK (
        personalization_config IS NULL
        OR (
            pg_catalog.jsonb_typeof(personalization_config) = 'object'
            AND pg_catalog.octet_length(pg_catalog.convert_to(personalization_config::text, 'UTF8')) <= 32768
        )
    );

-- Postflight: fail the whole migration if the check is not the new one.
DO $postflight$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
        WHERE conname = 'campaign_sequences_personalization_config_check'
          AND conrelid = 'public.campaign_sequences'::pg_catalog.regclass
          AND pg_catalog.pg_get_constraintdef(oid) LIKE '%32768%'
    ) THEN
        RAISE EXCEPTION '0053: campaign_sequences_personalization_config_check is not 32768';
    END IF;
END
$postflight$;

COMMIT;
