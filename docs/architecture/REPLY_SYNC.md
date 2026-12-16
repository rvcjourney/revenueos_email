# Reply Synchronization

## Purpose and ownership

The backend conversations/mailbox services turn provider mailbox changes into normalized inbound messages, defensible outreach associations and recipient stopping effects. Worker-sync supplies runtime execution. This fulfills [MVP §§25–26](../product/MVP.md), [existing UF-25–UF-26](../product/USER_FLOWS.md) and [SYSTEM_ARCHITECTURE §§47, 56](SYSTEM_ARCHITECTURE.md). It does not implement a complete mail client, send automatic replies or infer campaign attribution from subject similarity.

## Provider sync contract

| Provider | Durable discovery model | Recovery and limitations |
|---|---|---|
| Gmail | Requires the `gmail.readonly` scope. Initial scan of `INBOX` limited to `REPLY_SYNC_INITIAL_HORIZON_DAYS` (default 30), then a `history.list` cursor filtered to `INBOX`. The mailbox position is captured *before* the scan starts and carried in a tagged cursor (`full`/`hist`), so a page token is never used against the wrong API. Polling only; no Pub/Sub watch is registered. | Invalid/out-of-range history cursor requires full resync. A message that cannot be read aborts the page (the cursor does not advance); only "no longer exists" is skipped. Own SENT/DRAFT copies are ignored. |
| Microsoft | Requires `Mail.ReadWrite` (also used to create the draft that reveals the Message-ID at send time). Inbox delta with an initial `receivedDateTime` horizon filter (falls back to plain delta if Graph rejects the filter); In-Reply-To/References are read per message because delta does not reliably return headers. Polling only. | Opaque continuation links are validated against the Graph origin. Match by RFC header when present, otherwise by `conversationId` + sender. |
| SMTP | Reply sync over **IMAP** for mailboxes saved with IMAP settings (993 implicit TLS / 143 STARTTLS, SSRF-pinned like SMTP). `INBOX` read-only, cursor `{uidvalidity, last_uid}`, initial horizon as above. The provider message id is the RFC Message-ID (fallback `imap:{uidvalidity}:{uid}`) so a UIDVALIDITY reset cannot store a message twice. | A mailbox without IMAP settings is parked (`IMAP_NOT_CONFIGURED`) and shown as such; SMTP alone never claims reply support. UIDVALIDITY change → resync. |

Gmail's history recovery and Graph's folder-specific delta model are documented in [Gmail sync](https://developers.google.com/workspace/gmail/api/guides/sync) and [Graph message delta](https://learn.microsoft.com/en-us/graph/delta-query-messages), checked 2026-09-09. Provider implementation must verify current scope, subscription renewal and identifier behavior before enabling it. These protocol facts do not freeze a commercial provider limit.

## How a mailbox becomes synchronized

Every scheduler tick first makes sure each CONNECTED mailbox has a `mailbox_sync_states` row (`ReplySyncService.ensure_sync_states`, idempotent), then dispatches due rows to `worker-sync`. Without that row nothing is ever dispatched, which is why replies were previously never detected. Before any provider call the sync checks that the stored connection can actually read mail (`mailboxes/reply_capability.py`: granted read scope for Gmail/Microsoft, IMAP settings for SMTP). A mailbox that cannot is parked as `UNAVAILABLE` with a reason (`RECONNECT_REQUIRED`, `IMAP_NOT_CONFIGURED`), mirrored to `mailboxes.sync_state`, and re-armed automatically when a new connection generation is created (reconnect, or changed IMAP settings). Failures back off exponentially (`REPLY_SYNC_MAX_BACKOFF_SECONDS`, `failure_count`) and are logged with mailbox, provider and retry time but never message content. A resync safety hold is released once the full resync completes.

## Checkpoints, scheduling and transactions

Persist mailbox/account generation, provider/folder scope, cursor, pending page continuation, lease owner/generation/expiry, last successful complete sync, next_due_at, failure count, sync status and optional subscription expiry. One owner per mailbox/folder; compare expected checkpoint version before commit. Periodic due discovery exists even when push notifications are enabled, so missed notification does not permanently lose replies.

Fetch one bounded page outside a database transaction. Validate source identity and normalize MIME/headers with size/depth limits. In a transaction under appropriate recipient/mailbox gates, upsert inbound records, record matching evidence, stop applicable enrollments, create/update conversations/events/outbox and advance the page checkpoint. Page cursor never advances before all its effects are durable. If bounded matching cannot finish in that transaction, persist unresolved inbox work and a mailbox pending-safety hold with the cursor; release hold only after durable processing completes.

End-of-scan checkpoint and `last_successful_sync_at` advance only after the entire incremental traversal finishes; one fetched page is not proof the mailbox is current. Database rollback causes page replay, protected by unique mailbox/provider-message identity. Process crash, Redis flush and scheduler restart resume from PostgreSQL. Lease generation prevents a late worker from overwriting a newer cursor. Never hold a transaction during provider paging.

Initial/full resync scans a documented relevant horizon, collecting headers/IDs before downloading unnecessary bodies. The horizon must cover active/retained outreach that can still receive replies; its exact duration is an Open Decision. A gap that cannot be covered is exposed as incomplete sync and holds follow-up sending. Reconnect to the same account increments generation, validates scopes and runs a catch-up/resync; reconnect to a different account must create a separate mailbox identity.

For IMAP, identity must include mailbox/folder identity, UIDVALIDITY and UID rather than a sequence number. UIDVALIDITY change invalidates the cursor and triggers deduplicated rescan. See the protocol's identifier semantics in [RFC 9051](https://www.rfc-editor.org/rfc/rfc9051.html), checked 2026-09-09. Supported move/duplicate semantics must be proven by adapter tests before claiming parity with API providers.

## Normalized message and association

Persist provider message/thread IDs scoped to mailbox, RFC Message-ID, In-Reply-To/References, normalized participants, subject, received/observed timestamps, direction, safe content or restricted content reference, automatic/DSN indicators, association status and evidence. Keep provider IDs distinct from RFC headers. Header claims are untrusted and bounded. A conversation can span several contexts; message links carry explicit campaign/enrollment attribution.

Outbound identifiers: every campaign send records `messages.rfc_message_id` — the Message-ID the recipient's reply will quote, as reported by the provider (Gmail is read back after sending, Graph returns it from the draft created before sending, SMTP uses the header we set) — and the provider thread/conversation id on `message_attempts.provider_thread_ref`. Message-IDs are compared without angle brackets and case-insensitively.

Matching order:

1. Verify mailbox/account/workspace and inbound direction; exclude own sent copies and obvious provider metadata notifications.
2. Match In-Reply-To/References against known outbound identifiers in that mailbox/workspace, then corroborate sender/participants and compatible thread context.
3. Provider thread/conversation identifiers may strengthen a unique candidate with corroborating participant/outbound context, but do not prove a campaign association alone.
4. If several campaigns/messages remain plausible or expected participants conflict, preserve UNRESOLVED with candidates/evidence restricted to the same workspace. No guessed campaign_id from subject or address alone.

Forwarded replies, aliases and wrong-person responses require explicit matching policy; do not broaden matching silently. Matching may be retried when the original send result/identifiers arrive later. Upgrading an unresolved record to matched happens once under version check and applies previously unapplied stop/event effects atomically.

## Stopping, classification and conversations

A confidently recognized reply stops the matched ACTIVE enrollment, records reply fact/time and invalidates not-yet-authorized follow-ups in the same transaction. No analytics or AI classification must complete first. If enrollment already terminal, add outcome facts without reopening it. SENDING/UNKNOWN attempts retain evidence reconciliation and the bounded in-flight semantics of [MESSAGE_STATE_MACHINE](MESSAGE_STATE_MACHINE.md).

Approved policy (2026-09-26): only a recognized **human** reply stops the matched enrollment and counts as Replied. Out-of-office and other automatic responses are stored, linked to the outbound email and shown, but neither stop the sequence nor count as Replied. Delivery-status notifications are recognized during sync (multipart/report, MAILER-DAEMON/postmaster senders, Exchange NDRs), parsed for the failed recipient, RFC 3463 status class and the original Message-ID, and routed to the shared bounce service (see [EVENT_SYSTEM](EVENT_SYSTEM.md)); they are never stored as replies. Each DSN is first classified by `safety/rejections.py` (see [PROVIDER_ARCHITECTURE](PROVIDER_ARCHITECTURE.md)): a sender block from our own provider holds the mailbox and records no bounce or suppression; a recipient-policy refusal records the bounce and stops the person's sequence without suppressing them. A DSN is attached to the original email by Message-ID, then the returned headers' references, and only if it carried no identifier at all by the recipient's most recent sent email (flagged as weaker evidence). Identifiers that match nothing are treated as contradicting evidence, and a DSN's claimed recipient can never suppress an address on its own. Suspicious/ambiguous evidence imposes a candidate-specific or mailbox hold for review rather than false attribution. Separate unsubscribe/complaint signals call suppression for workspace-wide prohibition. Reply alone stops the matched enrollment, not every campaign for that lead. Changing that product scope requires approval.

Conversation identity uses mailbox/provider thread when reliable, otherwise a local conversation anchored to known outbound context or unresolved inbound ID. Unique keys prevent duplicate conversation creation. Matching a previously unresolved conversation must merge/link references transactionally without duplicating inbound records or deleting history. Inbox read/unread state is per user if enabled, not a provider cursor. MVP offers conversation review; compose/forward/AI classification remain unapproved extensions.

## Freshness and failures

Track sync freshness independently of connection health. Proposed safe default: multi-step campaigns require working reply-sync capability; follow-up authorization holds when sync is stale, incomplete or pending safety work exists. No system can guarantee detection of a reply that has not yet become observable upstream. The promise is immediate stopping once recognition commits, plus a reviewed freshness budget to reduce exposure.

| Failure | Behavior |
|---|---|
| Provider timeout/outage | Preserve cursor, backoff respecting API quota; mark LAGGING and hold follow-ups under policy. |
| Expired cursor / reconnect | RESYNC_REQUIRED; deduplicated catch-up before CURRENT. |
| Worker crash / duplicate task | Lease/checkpoint and inbound/effect unique keys prevent duplication. |
| Redis loss / task loss | Due sync records and pending receipt sweep rebuild tasks. |
| Database temporary failure | Do not advance cursor or acknowledge effects; replay page. |
| Deployment / concurrent cursor owner | Schema/generation guards; stale result cannot overwrite current checkpoint. |
| Reply before send-result commit | Preserve unresolved evidence and retry association when identifiers arrive. |
| Reply races with send/pause | Shared enrollment/safety gate serializes authorization; never change sent history. |

## Security, observability and tests

Decrypt read credentials only in allowed sync runtime. Restrict raw inbound content; sanitize HTML and disable remote image loading in product previews. Validate opaque provider continuation URLs against known provider origin to prevent turning cursor fetches into SSRF. Do not log subjects, participants, bodies, cursor tokens or full provider payloads. Tenant-scoped queries prevent cross-account identifier collisions from crossing workspaces.

Measure oldest unsynced mailbox, checkpoint lag, invalid cursor count, unresolved matching age, duplicate observations, pending-safety holds and time from observed reply to committed stop. Alert on stale synchronization during active campaigns. User-facing mailbox state explains reconnect/resync/review action.

Tests must cover duplicate pages/webhooks, crash before/after checkpoint, lost notification, expired Gmail history, Graph folder traversal/moves, IMAP UIDVALIDITY reset, sent-copy exclusion, forged headers, shared subject across campaigns, aliases, ambiguous thread, reply before acceptance commit, late reply to completed campaign, cross-tenant ID collisions, HTML payloads and stale-sync follow-up holds. No live customer inbox is a test fixture.

## Open Decisions and definition of done

Approve exact reply recognition confidence rules, sync freshness SLO and the single-step send-only exception. (Decided 2026-09-26: OOO/automatic responses do not stop sequences; initial horizon defaults to 30 days; SMTP receive compatibility is provided by IMAP.) Replies from a different address or alias remain UNRESOLVED until an explicit alias policy exists. Recommended fail-closed follow-up behavior may reduce sending availability; it avoids pretending reply stopping works on an unsynchronized mailbox. Related: [events](EVENT_SYSTEM.md), [suppression](SUPPRESSION.md), [providers](PROVIDER_ARCHITECTURE.md), [database](../database/DATABASE.md).
