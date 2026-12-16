-- Sender blocks vs. recipient refusals (Stage 1a) and the bounce hold after release (1b).
-- Forward migration per CLAUDE.md/AGENTS.md. Apply after 0048, BEFORE deploying the code
-- that writes message_attempts.provider_response or the new error categories.
--
-- Migration review
--   Purpose:        On 15 Dec a Gmail account block ("Message rejected ... answer/69585")
--                   was filed as 26 bad recipients and 9 hard bounces, and the mailbox kept
--                   sending. The send worker now classifies a refusal by the server's own
--                   words (app/modules/safety/rejections.py), keeps those words, and holds
--                   the mailbox itself when its own provider blocks it.
--   Creates:        column message_attempts.provider_response (text NULL);
--                   constraint message_attempts_provider_response_check;
--                   policies safety_holds_worker_send_select / _insert,
--                   message_events_worker_send_select.
--   Modifies:       constraint message_attempts_error_category_check (re-created with
--                   SENDER_BLOCKED and RECIPIENT_POLICY added; every existing value kept).
--   Deletes:        nothing.
--   Constraints:    the category check is added NOT VALID, then VALIDATEd (existing rows
--                   only use the old values, so validation cannot fail).
--   Indexes:        none. The new reads are per mailbox over the last minutes/days and use
--                   the existing message_attempts / message_events indexes.
--   RLS/security:   app_worker_send may now INSERT and SELECT safety_holds and SELECT
--                   message_events, each only in the transaction's workspace (same USING /
--                   WITH CHECK as the existing worker policies). It cannot UPDATE or resolve
--                   a hold: only a person releases one (holds_service.py). provider_response
--                   holds the SMTP server's reply, redacted of credential-like values and
--                   cut to 2000 characters by the application; it never holds our secrets.
--   Functions/triggers: none changed. A hold inserted by the send worker goes through the
--                   existing safety_holds_maintain_safety_counter trigger like every hold, so
--                   mailboxes.pending_safety_count rises and the scheduler and send gate stop
--                   the mailbox (queued and claimed messages included).
--   Existing data:  no rewrite. New column is NULL for old attempts.
--   Application:    old code keeps working (it never writes the column or the new values).
--   Risk:           low; ADD COLUMN without default is metadata-only.
--   Rollback:       DROP POLICY the three policies; REVOKE the grants below;
--                   restore the old category check (only after no row uses the new values);
--                   ALTER TABLE public.message_attempts DROP COLUMN provider_response.

BEGIN;

ALTER TABLE public.message_attempts ADD COLUMN provider_response text;

ALTER TABLE public.message_attempts ADD CONSTRAINT message_attempts_provider_response_check
    CHECK (provider_response IS NULL OR pg_catalog.char_length(provider_response) BETWEEN 1 AND 2000);

ALTER TABLE public.message_attempts DROP CONSTRAINT message_attempts_error_category_check;
ALTER TABLE public.message_attempts ADD CONSTRAINT message_attempts_error_category_check CHECK (
    error_category IS NULL OR error_category IN (
        'RATE_LIMIT', 'TEMPORARY_PROVIDER_ERROR', 'AUTH_FAILURE', 'PERMANENT_RECIPIENT_FAILURE',
        'POLICY_REJECTION', 'NETWORK_ERROR', 'CONFIGURATION_FAILURE',
        'SENDER_BLOCKED', 'RECIPIENT_POLICY'
    )
) NOT VALID;
ALTER TABLE public.message_attempts VALIDATE CONSTRAINT message_attempts_error_category_check;

-- The send worker writes the provider's reply on the attempt it finalizes.
GRANT UPDATE (provider_response) ON public.message_attempts TO app_worker_send;

-- The send worker holds a mailbox its own provider blocks (safety/blocks.py).
CREATE POLICY safety_holds_worker_send_select ON public.safety_holds
FOR SELECT TO app_worker_send USING (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT SELECT ON public.safety_holds TO app_worker_send;

CREATE POLICY safety_holds_worker_send_insert ON public.safety_holds
FOR INSERT TO app_worker_send WITH CHECK (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT INSERT (id, workspace_id, source_work_identity, target_kind, target_mailbox_id, status, reason)
    ON public.safety_holds TO app_worker_send;

-- The streak rule reads recent delivery-status notifications of the mailbox.
CREATE POLICY message_events_worker_send_select ON public.message_events
FOR SELECT TO app_worker_send USING (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT SELECT ON public.message_events TO app_worker_send;

-- Postflight: fail the whole migration if anything above is missing.
DO $postflight$
BEGIN
    IF NOT pg_catalog.has_column_privilege('app_worker_send', 'public.message_attempts', 'provider_response', 'UPDATE')
       OR NOT pg_catalog.has_table_privilege('app_worker_send', 'public.safety_holds', 'SELECT')
       OR NOT pg_catalog.has_column_privilege('app_worker_send', 'public.safety_holds', 'reason', 'INSERT')
       OR NOT pg_catalog.has_table_privilege('app_worker_send', 'public.message_events', 'SELECT') THEN
        RAISE EXCEPTION '0049: app_worker_send grants missing';
    END IF;
    IF (SELECT pg_catalog.count(*) FROM pg_catalog.pg_policies WHERE schemaname = 'public' AND policyname IN (
            'safety_holds_worker_send_select', 'safety_holds_worker_send_insert',
            'message_events_worker_send_select')) <> 3 THEN
        RAISE EXCEPTION '0049: policies missing';
    END IF;
END
$postflight$;

COMMIT;
