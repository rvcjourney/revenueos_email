from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Repo-root .env, resolved from this file's location so it is found
# regardless of the process's working directory (backend/ for local
# pytest/uvicorn, repo root for tooling run from there). Docker containers
# get real env vars injected directly and never rely on this file existing.
_REPO_ROOT_ENV = Path(__file__).resolve().parents[3] / ".env"

# Domains reserved for documentation (RFC 2606): no real person owns an address there.
_RESERVED_EXAMPLE_DOMAINS = frozenset({"example.com", "example.org", "example.net"})


def _split_origins(value: str | list[str]) -> list[str]:
    if isinstance(value, list):
        return value
    return [origin.strip() for origin in value.split(",") if origin.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(_REPO_ROOT_ENV, ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: Literal["local", "test", "staging", "production"] = "local"
    app_name: str = "Email Outreach Platform"
    api_title: str = "Email Outreach API"
    api_version: str = "0.1.0"

    database_url: str = Field(default="", min_length=1)
    redis_url: str = Field(default="", min_length=1)
    backend_cors_origins: str = (
        "http://localhost:3000,http://127.0.0.1:3000"
    )

    platform_operator_emails: str = "operator@example.com,admin@example.com"
    platform_operator_key: str = ""

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"
    service_name: str = "backend"

    # 0 = keep no idle connections (NullPool); see app/db/session.py.
    db_pool_size: int = Field(default=5, ge=0, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    # How long a request waits for a free pooled connection before failing. Long
    # enough to ride out a burst (page load + polling), short enough to fail
    # before the client gives up.
    db_pool_timeout_seconds: int = Field(default=15, ge=1, le=60)
    # Upper bound on opening a NEW connection (the pooler can accept the TCP
    # connection and then stall); without it one bad connect blocks a request.
    db_connect_timeout_seconds: int = Field(default=10, ge=1, le=60)
    db_statement_timeout_ms: int = Field(default=5_000, ge=100, le=60_000)
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=10)

    # The sending limit every mailbox starts with (docs/adr/0019): this many
    # messages per rolling 24 hours, at least this many seconds apart. People with
    # the mailboxes.manage permission can change it per mailbox. Migration 0038
    # backfilled the same values for mailboxes that already existed.
    mailbox_default_daily_cap: int = Field(default=50, ge=1, le=500)
    mailbox_default_min_spacing_seconds: int = Field(default=60, ge=0, le=3600)

    # Sender blocks (our own provider refusing our account), safety/rejections.py.
    # A message refused by a block goes back in the queue at most this many times;
    # after that it waits for a person (never FAILED, never suppressed).
    max_block_requeues: int = Field(default=2, ge=0, le=20)
    # How often a message waiting for review is looked at again by the scheduler.
    sender_block_review_recheck_minutes: int = Field(default=360, ge=15, le=10_080)
    # Rejections whose text says nothing clear hold the mailbox only as a streak:
    # this many different recipient domains within this many minutes.
    block_streak_domains: int = Field(default=3, ge=2, le=50)
    block_streak_minutes: int = Field(default=30, ge=1, le=1440)
    # Bounce hold: after a person released a hold, judge the mailbox again on the
    # emails sent since then, once at least this many were sent.
    hold_min_sends_after_release: int = Field(default=5, ge=1, le=1000)

    # The daily cap counts per calendar day in this timezone for a new mailbox
    # (rate_limit/policy_service.py). Migration 0050 set existing mailboxes from
    # their campaigns; a manager can change it on the mailbox page.
    mailbox_default_timezone: str = "Asia/Kolkata"

    # "Daily user sending limit exceeded" (5.4.5): the mailbox stops and resumes
    # by itself this long after the last refusal.
    # Each further limit hold within limit_repeat_window_days doubles the wait;
    # once the wait would pass limit_cooldown_max_hours a person must release it.
    limit_cooldown_hours: int = Field(default=24, ge=1, le=720)
    limit_cooldown_max_hours: int = Field(default=96, ge=1, le=2160)
    limit_repeat_window_days: int = Field(default=14, ge=1, le=365)
    # How often the scheduler looks for limit holds whose wait is over.
    limit_resume_interval_seconds: int = Field(default=60, ge=5, le=3600)

    # Daily allocator (scheduler/allocator.py): instead of each campaign planning
    # exact send times on its own, each mailbox's emails for the day are spread
    # over what is left of the send window, across all its campaigns. "legacy"
    # keeps the old per-campaign times everywhere except the workspaces listed in
    # allocator_workspace_ids; "allocator" uses it for every workspace.
    scheduling_mode: Literal["legacy", "allocator"] = "legacy"
    allocator_workspace_ids: list[UUID] = Field(default_factory=list)
    allocator_interval_seconds: int = Field(default=60, ge=5, le=3600)
    # Each day sends a random share between (1 - this) and all of the daily cap.
    allocator_daily_variation: float = Field(default=0.15, ge=0, lt=1)
    # Never plan more emails than fit at this average gap in what is left of the
    # window; the rest move to the next working day.
    allocator_min_avg_gap_seconds: int = Field(default=420, ge=1, le=86_400)
    # Less window left than this: nothing more is planned today.
    allocator_late_start_cutoff_minutes: int = Field(default=60, ge=0, le=1440)
    # Gaps vary around the average (lognormal spread); never below the
    # mailbox's own min spacing.
    allocator_gap_spread: float = Field(default=0.5, ge=0, le=2)
    # Up to this many quiet periods a day, each this many minutes.
    allocator_quiet_periods_max: int = Field(default=2, ge=0, le=10)
    allocator_quiet_min_minutes: int = Field(default=20, ge=0, le=600)
    allocator_quiet_max_minutes: int = Field(default=60, ge=0, le=600)
    # An allocated time missed by more than this (a pause, a hold) is never sent
    # late in a burst: the email goes back to the allocator.
    allocator_claim_grace_minutes: int = Field(default=10, ge=1, le=240)
    # The most waiting emails one mailbox's pass looks at.
    allocator_max_candidates: int = Field(default=1000, ge=10, le=100_000)

    scheduler_enabled: bool = True
    scheduler_poll_seconds: float = Field(default=5.0, gt=0, le=300)
    scheduler_batch_size: int = Field(default=50, ge=1, le=1000)
    # The most messages the scheduler keeps claimed (QUEUED, waiting for a send
    # worker) at once. Claims expire after scheduler_claim_lease_seconds, so
    # claiming faster than the workers send only creates expired claims and
    # duplicate tasks. See docs/architecture/SCHEDULER.md.
    scheduler_max_outstanding_claims: int = Field(default=200, ge=1, le=10_000)
    scheduler_claim_lease_seconds: int = Field(default=300, ge=10, le=3600)
    outbox_publish_batch_size: int = Field(default=50, ge=1, le=1000)
    outbox_lease_seconds: int = Field(default=60, ge=5, le=600)
    outbox_max_attempts: int = Field(default=10, ge=1, le=100)

    # Follow-up progression (email step N>1 after a Wait). Off by default so that
    # deploying it never starts sending step 2 for campaigns that are already
    # running; enable it deliberately. See docs/adr/0009.
    sequence_progression_enabled: bool = False
    sequence_progression_interval_seconds: float = Field(default=30.0, gt=0, le=3600)
    sequence_progression_campaigns_per_run: int = Field(default=200, ge=1, le=5000)
    sequence_progression_batch_size: int = Field(default=100, ge=1, le=1000)

    # Hyper-personalized campaigns (docs/adr/0011-0013). Off by default: nothing
    # generates, fetches or calls the model until this is enabled deliberately.
    # Enabling it is the operator's assertion that lead data (never email,
    # phone or LinkedIn) may be sent to the model provider as a subprocessor.
    personalization_enabled: bool = False
    # The personalization worker and (ADR-0016) the API process hold the key for
    # interactive AI drafting; it never appears in task payloads, logs or
    # database rows.
    personalization_openai_api_key: SecretStr = SecretStr("")
    personalization_openai_base_url: str = "https://api.openai.com/v1"
    # No baked-in default model: it must be chosen explicitly.
    personalization_model: str = ""
    personalization_request_timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    personalization_max_output_tokens: int = Field(default=1200, ge=100, le=8000)
    # Interactive authoring calls made from the API process (ADR-0016): company
    # analysis and reference-email drafting. The deadline bounds one model call;
    # a request may make a few (see personalization_draft_deadline_seconds).
    personalization_draft_timeout_seconds: float = Field(default=45.0, gt=0, le=120)
    personalization_draft_max_output_tokens: int = Field(
        default=4000, ge=500, le=16_000
    )
    personalization_analysis_max_output_tokens: int = Field(
        default=1500, ge=300, le=8000
    )
    # Hard ceiling on one whole drafting request, across its attempts.
    personalization_draft_deadline_seconds: float = Field(default=60.0, gt=0, le=180)
    # Overall ceiling for fetching and reading a company website.
    personalization_analysis_fetch_deadline_seconds: float = Field(
        default=20.0, gt=0, le=60
    )
    # Generate this long before a message's intended due time.
    personalization_lead_time_seconds: int = Field(default=3600, ge=0, le=86_400)
    personalization_max_attempts: int = Field(default=3, ge=1, le=10)
    personalization_max_transient_errors: int = Field(default=8, ge=1, le=50)
    personalization_lease_seconds: int = Field(default=300, ge=30, le=3600)
    personalization_dispatch_interval_seconds: float = Field(
        default=10.0, gt=0, le=3600
    )
    personalization_campaigns_per_run: int = Field(default=100, ge=1, le=5000)
    personalization_chunk_size: int = Field(default=10, ge=1, le=200)
    # Fewer usable facts than this means "thin context": the reference template
    # is sent with ordinary variable substitution instead of a generated email.
    personalization_min_facts: int = Field(default=2, ge=0, le=20)
    personalization_website_research_enabled: bool = True
    # Global requests-per-minute ceiling for model calls, and per-workspace daily
    # caps. Separate from send rate limiting: they never consume send capacity.
    personalization_rpm: int = Field(default=60, ge=1, le=100_000)
    personalization_daily_generation_cap: int = Field(
        default=2_000, ge=1, le=10_000_000
    )
    personalization_daily_preview_cap: int = Field(default=100, ge=1, le=100_000)
    personalization_daily_fetch_cap: int = Field(default=2_000, ge=1, le=10_000_000)
    personalization_preview_ttl_hours: int = Field(default=168, ge=1, le=720)
    # Cost of every model call (E1a): USD per 1M tokens per model id (a dated id such
    # as gpt-4o-mini-2024-07-18 takes its longest prefix), turned into rupees with
    # one rate. Stored as micro-rupees in cost_micros.
    personalization_prices_usd_per_mtok: dict[str, dict[str, float]] = Field(
        default_factory=lambda: {"gpt-4o-mini": {"input": 0.15, "output": 0.60}}
    )
    personalization_usd_inr: float = Field(default=95.0, gt=0, le=1000)
    # Per-workspace monthly AI budget; a workspace may set its own in
    # workspaces.defaults.email_engine.monthly_budget_rs. From warn_share of it:
    # a notification and no optional rewrites; at 100%: no model call, the
    # approved reference email is sent instead. Sending never stops.
    personalization_monthly_budget_rs: float = Field(default=100.0, gt=0, le=10_000_000)
    personalization_budget_warn_share: float = Field(default=0.8, gt=0, lt=1)
    # Email engine v2 (E2), used only by campaigns whose objective is stamped
    # "engine": "v2" (workspaces.defaults.email_engine.version). Empty model =
    # PERSONALIZATION_MODEL. The playbook model writes the THIN-evidence variants,
    # once per campaign and persona.
    personalization_v2_writer_model: str = ""
    personalization_v2_judge_model: str = ""
    personalization_v2_playbook_model: str = ""
    personalization_v2_writer_max_output_tokens: int = Field(
        default=450, ge=200, le=8000
    )
    # Body and subject length (soft: a draft outside them scores lower, never
    # falls back). The judge only logs, and is off unless this turns it on.
    personalization_v2_body_min_words: int = Field(default=75, ge=20, le=300)
    personalization_v2_body_max_words: int = Field(default=120, ge=30, le=400)
    personalization_v2_subject_min_words: int = Field(default=5, ge=1, le=20)
    personalization_v2_subject_max_words: int = Field(default=9, ge=2, le=20)
    personalization_v2_judge_enabled: bool = False
    personalization_v2_pass_mark: int = Field(default=75, ge=0, le=100)

    # Phase 10: while false, the email.send Celery task keeps the Phase 9
    # placeholder behavior (validates the payload, never calls a provider).
    # Lets the sending-worker/rate-limiter modules land and be tested
    # end-to-end before any environment is allowed to perform a real send.
    sending_worker_enabled: bool = False
    rate_controller_reconcile_poll_seconds: float = Field(default=5.0, gt=0, le=300)

    # Reply Sync & Campaign Safety settings (Phase 13)
    reply_sync_enabled: bool = True
    reply_sync_interval_seconds: int = Field(default=300, ge=30, le=3600)
    reply_sync_lease_seconds: int = Field(default=120, ge=30, le=1800)
    reply_sync_max_pages_per_run: int = Field(default=10, ge=1, le=100)
    reply_sync_poll_seconds: float = Field(default=10.0, gt=0, le=300)
    # How far back the first full sync of a mailbox looks for replies.
    reply_sync_initial_horizon_days: int = Field(default=30, ge=1, le=365)
    # Upper bound of the exponential backoff applied after consecutive failures.
    reply_sync_max_backoff_seconds: int = Field(default=3600, ge=60, le=86_400)

    # Open tracking. The pixel is only injected when all three are set, so an
    # unconfigured environment can never send a broken or unsigned tracking URL.
    open_tracking_enabled: bool = False
    # Public origin that serves /api/v1/t/o/... (same origin as the app).
    tracking_base_url: str = ""
    tracking_signing_key: str = ""
    # A pixel fetch sooner than this after sending is a delivery-time scanner or
    # prefetch, not a person reading the email, and is not counted as an open.
    open_tracking_min_delay_seconds: int = Field(default=60, ge=0, le=3600)

    # Mandatory unsubscribe (docs/adr/0019). Every campaign email carries a signed
    # one-click unsubscribe link, so campaign mail is never sent unless both are set.
    # UNSUBSCRIBE_BASE_URL is this app's public origin (the link is
    # {base}/api/v1/unsubscribe/{token}); generate the key with `openssl rand -hex 32`
    # and do not rotate it: links already sent in emails would stop working.
    unsubscribe_base_url: str = ""
    unsubscribe_signing_key: str = ""

    # Shared secrets for the provider webhooks. When unset the endpoint is
    # disabled (503) instead of accepting unauthenticated events.
    event_webhook_secret: str = ""
    gmail_webhook_secret: str = ""
    microsoft_webhook_client_state: str = ""

    # RevenueOS campaign intake (ADR-0019). The key is the caller's only
    # credential; the route acts as the configured user (a workspace member with
    # the Member role). The route is disabled (503) unless both are set.
    revenueos_intake_key: SecretStr = SecretStr("")
    revenueos_actor_user_id: str = ""
    # RevenueOS user provisioning (ADR-0020): lets the same key create accounts
    # and workspaces. Off by default; also needs SUPABASE_SERVICE_ROLE_KEY.
    revenueos_provisioning_enabled: bool = False
    # A provisioned account's first password is its email address, not a
    # random one. Anyone who knows the address can then log in until the
    # person changes it. Off by default.
    revenueos_initial_password_is_email: bool = False
    # RevenueOS campaign start (ADR-0021): lets the same key activate a
    # campaign it stored, so real email is sent with no person reviewing
    # it. Off by default.
    revenueos_auto_start_enabled: bool = False

    supabase_url: str = Field(default="", min_length=1)
    supabase_jwt_secret: str = ""
    supabase_jwt_audience: str = "authenticated"
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "imports"
    # Private bucket for sequence-step attachments and inline images.
    supabase_attachments_bucket: str = "email-attachments"

    import_max_file_bytes: int = Field(default=10_000_000, ge=1)
    import_max_rows: int = Field(default=50_000, ge=1)
    import_max_columns: int = Field(default=50, ge=1)
    import_max_field_chars: int = Field(default=4_000, ge=1)
    import_batch_size: int = Field(default=500, ge=1)
    import_preview_row_limit: int = Field(default=20, ge=1)
    import_lease_ttl_seconds: int = Field(default=120, ge=1)
    import_recovery_poll_seconds: float = Field(default=30.0, gt=0)

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/api/v1/mailboxes/connect/gmail/callback"

    microsoft_client_id: str = ""
    microsoft_client_secret: str = ""
    microsoft_redirect_uri: str = (
        "http://localhost:8000/api/v1/mailboxes/connect/microsoft/callback"
    )
    # "common" supports both work/school (Azure AD) and personal Microsoft
    # accounts. Restrict to "organizations" or a specific tenant GUID only
    # if the product intentionally narrows supported account types.
    microsoft_tenant: str = "common"

    mailbox_encryption_key: str = ""
    mailbox_encryption_key_id: str = "v1"
    frontend_base_url: str = "http://localhost:3000"

    smtp_dns_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    smtp_connect_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    smtp_command_timeout_seconds: float = Field(default=15.0, gt=0, le=60)

    @field_validator("log_level", mode="before")
    @classmethod
    def uppercase_log_level(cls, value: str) -> str:
        return value.upper()

    def uses_allocator(self, workspace_id: UUID | str) -> bool:
        """Whether this workspace's emails get their times from the daily allocator."""
        return self.scheduling_mode == "allocator" or str(workspace_id) in {
            str(w) for w in self.allocator_workspace_ids
        }

    @field_validator("mailbox_default_timezone", mode="after")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo

        ZoneInfo(value)  # raises for an unknown name
        return value

    @field_validator("database_url", mode="after")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        """Force the psycopg (v3) driver, the only Postgres driver this
        project depends on. Supabase's dashboard copies connection strings as
        plain postgresql:// / postgres://, which SQLAlchemy otherwise resolves
        to the psycopg2 driver by default and which is not installed here.
        """
        if value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value[len("postgresql://") :]
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value[len("postgres://") :]
        return value

    @model_validator(mode="after")
    def validate_cors(self) -> Settings:
        if not self.cors_origins:
            raise ValueError("At least one CORS origin is required")
        if self.app_env == "production" and "*" in self.cors_origins:
            raise ValueError("Wildcard CORS origins are not allowed in production")
        return self

    @model_validator(mode="after")
    def validate_unsubscribe_when_sending(self) -> Settings:
        # A production deployment that sends campaign mail must be able to put a
        # working unsubscribe link in every email. Failing at startup is louder,
        # and safer, than discovering it as deferred sends during a campaign.
        if self.app_env == "production" and self.sending_worker_enabled:
            parsed = urlparse(self.unsubscribe_base_url)
            if not (
                self.unsubscribe_signing_key
                and parsed.scheme in ("http", "https")
                and parsed.netloc
            ):
                raise ValueError(
                    "SENDING_WORKER_ENABLED requires UNSUBSCRIBE_BASE_URL (an "
                    "http(s) origin) and UNSUBSCRIBE_SIGNING_KEY in production"
                )
        return self

    @property
    def placeholder_operator_emails(self) -> list[str]:
        """Operator addresses that are the shipped placeholders (or any reserved
        example.* domain). Anyone able to register such an address would become a
        platform operator, so it must never be live."""
        return [
            email
            for email in (
                e.strip().lower() for e in self.platform_operator_emails.split(",")
            )
            if email and email.rpartition("@")[2] in _RESERVED_EXAMPLE_DOMAINS
        ]

    @model_validator(mode="after")
    def validate_operators_when_sending(self) -> Settings:
        # Checked when a production deployment turns sending on (the go-live
        # moment), not on every production start, so a deployment that is not
        # sending yet is not taken down by it.
        if self.app_env == "production" and self.sending_worker_enabled:
            placeholders = self.placeholder_operator_emails
            if placeholders:
                raise ValueError(
                    "PLATFORM_OPERATOR_EMAILS still holds placeholder address(es) "
                    f"({', '.join(placeholders)}); set it to your own operator "
                    "address(es) before enabling sending in production"
                )
        return self

    @model_validator(mode="after")
    def validate_personalization(self) -> Settings:
        # The key is checked where it is used: at personalization worker start
        # (require_personalization_worker_ready) and when an AI drafting request
        # arrives in the API (personalization_drafting_ready), so an API without
        # the key still serves everything else.
        if self.personalization_enabled and not self.personalization_model.strip():
            raise ValueError("PERSONALIZATION_ENABLED requires PERSONALIZATION_MODEL")
        for model, price in self.personalization_prices_usd_per_mtok.items():
            if set(price) != {"input", "output"} or min(price.values()) < 0:
                raise ValueError(
                    f"PERSONALIZATION_PRICES_USD_PER_MTOK['{model}'] needs input and "
                    "output prices (USD per 1M tokens, not negative)"
                )
        if not self.personalization_prices_usd_per_mtok:
            raise ValueError(
                "PERSONALIZATION_PRICES_USD_PER_MTOK needs at least one model"
            )
        # An unpriced model still starts (a deploy never breaks on it); cost.py
        # counts it at the dearest price and logs a warning, so it is never 0.
        return self

    @model_validator(mode="after")
    def validate_revenueos_intake(self) -> Settings:
        # The key is the only credential on that route, so a weak one or a
        # malformed acting user must stop the process at boot, not at first use.
        key = self.revenueos_intake_key.get_secret_value()
        if key and len(key) < 32:
            raise ValueError("REVENUEOS_INTAKE_KEY must be at least 32 characters")
        self.revenueos_actor_user_id = self.revenueos_actor_user_id.strip()
        if self.revenueos_actor_user_id:
            try:
                UUID(self.revenueos_actor_user_id)
            except ValueError as exc:
                raise ValueError(
                    "REVENUEOS_ACTOR_USER_ID must be a user id (UUID)"
                ) from exc
        return self

    def require_personalization_worker_ready(self) -> None:
        """Called at personalization worker start: refuse to run without the key."""
        if not self.personalization_enabled:
            return
        if not self.personalization_openai_api_key.get_secret_value():
            raise RuntimeError(
                "PERSONALIZATION_ENABLED requires PERSONALIZATION_OPENAI_API_KEY "
                "in the personalization worker environment"
            )

    @property
    def personalization_v2_models(self) -> tuple[str, str, str]:
        """(writer, judge, playbook) model ids of engine v2; empty = the default."""
        base = self.personalization_model.strip()
        return (
            self.personalization_v2_writer_model.strip() or base,
            self.personalization_v2_judge_model.strip() or base,
            self.personalization_v2_playbook_model.strip() or base,
        )

    @property
    def personalization_drafting_ready(self) -> bool:
        """Whether this process may make interactive AI drafting calls (ADR-0016)."""
        return bool(
            self.personalization_enabled
            and self.personalization_model.strip()
            and self.personalization_openai_api_key.get_secret_value()
        )

    @property
    def cors_origins(self) -> list[str]:
        return _split_origins(self.backend_cors_origins)

    @property
    def microsoft_authority(self) -> str:
        return f"https://login.microsoftonline.com/{self.microsoft_tenant}"

    @property
    def supabase_jwt_issuer(self) -> str:
        return f"{self.supabase_url.rstrip('/')}/auth/v1"

    @property
    def supabase_jwks_url(self) -> str:
        return f"{self.supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"

    @classmethod
    def current(cls) -> Settings:
        return get_settings()


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
