-- Calendar-day mailbox cap (Stage 1c), daily allocator (1e), sending-limit cooldown.
-- Forward migration per CLAUDE.md/AGENTS.md. Apply after 0049, BEFORE deploying the code
-- of this change (the code writes the new columns and the SENDING_LIMIT category).
--
-- Migration review
--   Purpose:        1. A mailbox's daily cap counts per local calendar day in the mailbox's
--                   timezone instead of the last rolling 24 hours, so "20 a day" means 20
--                   between local midnights, the same day the brain plans with.
--                   2. The daily allocator (scheduler/allocator.py, behind SCHEDULING_MODE /
--                   ALLOCATOR_WORKSPACE_IDS) gives each waiting campaign email a send time
--                   for today: messages.allocated_at / send_on.
--                   3. Gmail's "550 5.4.5 Daily user sending limit exceeded" is a temporary
--                   limit, not a block: its hold resumes by itself at safety_holds.resume_at.
--   Creates:        columns messages.allocated_at (timestamptz NULL), messages.send_on (date
--                   NULL), safety_holds.resume_at (timestamptz NULL);
--                   index messages_allocation_idx, message_attempts_mailbox_started_idx.
--   Modifies:       every MAILBOX/MESSAGE/86400-second ROLLING limit row becomes CALENDAR_DAY
--                   (same limit_value, spacing and id) with timezone taken from the newest
--                   campaign that uses the mailbox (else unchanged). Rows that already have
--                   a CALENDAR_DAY twin are left alone (the unique index would refuse them).
--                   constraint message_attempts_error_category_check re-created with
--                   SENDING_LIMIT added; every existing value kept.
--   Deletes:        nothing.
--   Constraints:    the category check is added NOT VALID, then VALIDATEd (existing rows
--                   only use the old values, so validation cannot fail).
--   Indexes:        messages_allocation_idx (workspace_id, mailbox_id, send_on) WHERE send_on
--                   IS NOT NULL: empty until the allocator runs. message_attempts_mailbox_
--                   started_idx (workspace_id, mailbox_id, started_at): "used today" per
--                   mailbox. Built inside the transaction (brief write lock on
--                   message_attempts while it builds; the table is small today).
--   RLS/security:   column grants only, all inside existing workspace-scoped policies:
--                   app_worker_general UPDATE(allocated_at, send_on) on messages and
--                   UPDATE(resume_at) on safety_holds; INSERT(resume_at) on safety_holds for
--                   app_worker_send, app_worker_general and app_worker_sync (the roles that
--                   already insert holds); INSERT(timezone) on tenant_rate_policies for
--                   app_connection (the default limit of a new mailbox now names its day).
--                   app_scheduler already has table SELECT on messages (sees the columns).
--   Functions/triggers: none changed. safety_holds_maintain_safety_counter still refuses a
--                   change of identity or of a RESOLVED row; setting resume_at on an ACTIVE
--                   hold is allowed and does not touch the counter.
--   Existing data:  limit rows updated in place (see Modifies). Redis keeps the same bucket
--                   key and entries; today's calendar count is a subset of the rolling one, so
--                   the switch never gives a mailbox extra quota. Old attempts, messages and
--                   holds get NULL in the new columns. The existing 5.4.5 hold on live
--                   (identity auto-block:...) is untouched here; the new code recognises it by
--                   its reason text, sets its resume_at and resolves it (safety/limits.py).
--   Application:    old code keeps working: it never writes the new columns or category, and
--                   the limiter already supports CALENDAR_DAY rows. Old code would fail on an
--                   upsert of a mailbox limit only if it targets the ROLLING row (it upserts
--                   with window_kind ROLLING and would add a second, ROLLING row; deploy the
--                   new code right after).
--   Risk:           low to medium: the limit rows change in place. Each mailbox's day now
--                   starts at local midnight; on the switch day it can send what the calendar
--                   day still allows (never more than the cap within that day).
--   Rollback:       UPDATE public.tenant_rate_policies SET window_kind = 'ROLLING'
--                     WHERE kind = 'MAILBOX' AND unit = 'MESSAGE' AND window_seconds = 86400
--                       AND window_kind = 'CALENDAR_DAY';  (redeploy the old code first)
--                   restore the old category check (only after no row uses SENDING_LIMIT);
--                   REVOKE the grants below; DROP INDEX the two indexes;
--                   ALTER TABLE ... DROP COLUMN allocated_at, send_on, resume_at.

BEGIN;

-- 1. Calendar-day caps -------------------------------------------------------------
UPDATE public.tenant_rate_policies p
SET window_kind = 'CALENDAR_DAY',
    timezone = COALESCE((
        SELECT sv.timezone
        FROM public.campaign_mailboxes cm
        JOIN public.campaigns c ON c.workspace_id = cm.workspace_id AND c.id = cm.campaign_id
        JOIN public.campaign_settings_versions sv
          ON sv.workspace_id = c.workspace_id AND sv.id = c.current_settings_id
        WHERE cm.workspace_id = p.workspace_id AND cm.mailbox_id = p.mailbox_id
        ORDER BY c.created_at DESC
        LIMIT 1
    ), p.timezone),
    updated_at = pg_catalog.transaction_timestamp()
WHERE p.kind = 'MAILBOX' AND p.unit = 'MESSAGE' AND p.window_seconds = 86400
  AND p.window_kind = 'ROLLING'
  AND NOT EXISTS (
      SELECT 1 FROM public.tenant_rate_policies q
      WHERE q.kind = 'MAILBOX' AND q.workspace_id = p.workspace_id
        AND q.mailbox_id = p.mailbox_id AND q.unit = p.unit
        AND q.window_seconds = 86400 AND q.window_kind = 'CALENDAR_DAY'
  );

GRANT INSERT (timezone) ON public.tenant_rate_policies TO app_connection;

-- 2. Daily allocator ---------------------------------------------------------------
ALTER TABLE public.messages ADD COLUMN allocated_at timestamptz;
ALTER TABLE public.messages ADD COLUMN send_on date;
GRANT UPDATE (allocated_at, send_on) ON public.messages TO app_worker_general;

CREATE INDEX messages_allocation_idx
    ON public.messages (workspace_id, mailbox_id, send_on) WHERE send_on IS NOT NULL;
CREATE INDEX message_attempts_mailbox_started_idx
    ON public.message_attempts (workspace_id, mailbox_id, started_at);

-- 3. Sending-limit cooldown --------------------------------------------------------
ALTER TABLE public.safety_holds ADD COLUMN resume_at timestamptz;
GRANT INSERT (resume_at) ON public.safety_holds TO app_worker_send, app_worker_general, app_worker_sync;
GRANT UPDATE (resume_at) ON public.safety_holds TO app_worker_general;

ALTER TABLE public.message_attempts DROP CONSTRAINT message_attempts_error_category_check;
ALTER TABLE public.message_attempts ADD CONSTRAINT message_attempts_error_category_check CHECK (
    error_category IS NULL OR error_category IN (
        'RATE_LIMIT', 'TEMPORARY_PROVIDER_ERROR', 'AUTH_FAILURE', 'PERMANENT_RECIPIENT_FAILURE',
        'POLICY_REJECTION', 'NETWORK_ERROR', 'CONFIGURATION_FAILURE',
        'SENDER_BLOCKED', 'RECIPIENT_POLICY', 'SENDING_LIMIT'
    )
) NOT VALID;
ALTER TABLE public.message_attempts VALIDATE CONSTRAINT message_attempts_error_category_check;

-- Postflight: fail the whole migration if anything above is missing.
DO $postflight$
BEGIN
    IF NOT pg_catalog.has_column_privilege('app_worker_general', 'public.messages', 'allocated_at', 'UPDATE')
       OR NOT pg_catalog.has_column_privilege('app_worker_general', 'public.messages', 'send_on', 'UPDATE')
       OR NOT pg_catalog.has_column_privilege('app_worker_general', 'public.safety_holds', 'resume_at', 'UPDATE')
       OR NOT pg_catalog.has_column_privilege('app_worker_general', 'public.safety_holds', 'resume_at', 'INSERT')
       OR NOT pg_catalog.has_column_privilege('app_worker_send', 'public.safety_holds', 'resume_at', 'INSERT')
       OR NOT pg_catalog.has_column_privilege('app_worker_sync', 'public.safety_holds', 'resume_at', 'INSERT')
       OR NOT pg_catalog.has_column_privilege('app_connection', 'public.tenant_rate_policies', 'timezone', 'INSERT') THEN
        RAISE EXCEPTION '0050: grants missing';
    END IF;
    IF pg_catalog.to_regclass('public.messages_allocation_idx') IS NULL
       OR pg_catalog.to_regclass('public.message_attempts_mailbox_started_idx') IS NULL THEN
        RAISE EXCEPTION '0050: indexes missing';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.tenant_rate_policies p
        WHERE p.kind = 'MAILBOX' AND p.unit = 'MESSAGE' AND p.window_seconds = 86400
          AND p.window_kind = 'ROLLING'
          AND NOT EXISTS (
              SELECT 1 FROM public.tenant_rate_policies q
              WHERE q.kind = 'MAILBOX' AND q.workspace_id = p.workspace_id
                AND q.mailbox_id = p.mailbox_id AND q.unit = p.unit
                AND q.window_seconds = 86400 AND q.window_kind = 'CALENDAR_DAY')
    ) THEN
        RAISE EXCEPTION '0050: a daily mailbox cap is still rolling';
    END IF;
END
$postflight$;

COMMIT;
