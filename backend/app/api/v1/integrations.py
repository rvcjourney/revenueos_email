from __future__ import annotations

import hmac
from dataclasses import dataclass
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response, status
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext, get_db
from app.core.config import Settings
from app.core.errors import AppError
from app.core.permissions import has_permission
from app.db.context import set_transaction_context
from app.modules.integrations.revenueos_approval import (
    RevenueOSApprovalService,
    RevenueOSFeedbackIn,
    RevenueOSFeedbackOut,
    RevenueOSSamplesOut,
)
from app.modules.integrations.revenueos_intake import (
    RevenueOSCampaignIntakeIn,
    RevenueOSCampaignIntakeOut,
    RevenueOSIntakeService,
)
from app.modules.integrations.revenueos_launch import (
    RevenueOSLaunchIn,
    RevenueOSLaunchOut,
    RevenueOSLaunchService,
)
from app.modules.integrations.revenueos_provisioning import (
    RevenueOSProvisioningService,
    RevenueOSUserProvisionIn,
    RevenueOSUserProvisionOut,
)
from app.modules.integrations.revenueos_start import (
    RevenueOSCampaignStartOut,
    RevenueOSStartService,
)
from app.modules.integrations.supabase_auth_admin import (
    AuthAdminError,
    AuthAdminRejectedError,
    AuthAdminUnavailableError,
    AuthAdminWeakPasswordError,
    EnsuredUser,
    SupabaseAuthAdminClient,
)
from app.modules.mailboxes.repository import MailboxRepository
from app.modules.mailboxes.schemas import DisconnectResponse
from app.modules.mailboxes.service import MailboxService
from app.modules.personalization.schemas import ApproveIn

router = APIRouter()
# Routes that are not scoped to one workspace (they create it).
provisioning_router = APIRouter()


def require_revenueos_actor(
    revenueos_key: str | None = Header(default=None, alias="X-RevenueOS-Key"),
) -> UUID:
    """Authenticate RevenueOS by its shared key (ADR-0019) and return the user
    it acts as.

    The key proves the caller is RevenueOS; it carries no identity of its own.
    The acting user is fixed in server configuration, never taken from the
    request, so a caller cannot choose whom to act as. Without both settings the
    route is disabled rather than open. Touches no database.
    """
    settings = Settings.current()
    expected = settings.revenueos_intake_key.get_secret_value()
    if not expected or not settings.revenueos_actor_user_id:
        raise AppError(
            "integration_not_configured",
            "The RevenueOS integration is not configured",
            status_code=503,
        )
    if not revenueos_key or not hmac.compare_digest(
        revenueos_key.encode("utf-8"), expected.encode("utf-8")
    ):
        raise AppError(
            "unauthenticated", "Invalid RevenueOS integration key", status_code=401
        )
    return UUID(settings.revenueos_actor_user_id)


def get_revenueos_context(
    workspace_id: UUID,
    # Declared before `db`: FastAPI resolves parameters in order, so a wrong key
    # is rejected before a pooled connection is checked out.
    actor_id: UUID = Depends(require_revenueos_actor),
    db: Session = Depends(get_db),
) -> WorkspaceContext:
    """The acting user's re-validated membership in the requested workspace.

    Same contract as get_workspace_context + require_permission: the role is
    resolved from the current ACTIVE membership under RLS, a workspace the
    acting user does not belong to is 404, and campaigns.draft is required.
    The key therefore grants nothing in a workspace RevenueOS was not added to.
    """
    set_transaction_context(db, user_id=actor_id, workspace_id=workspace_id)
    role_code = db.execute(text("SELECT public.app_current_workspace_role()")).scalar()
    if role_code is None:
        raise AppError("not_found", "Workspace not found", status_code=404)
    if not has_permission(role_code, "campaigns.draft"):
        raise AppError(
            "forbidden",
            "You do not have permission to perform this action",
            status_code=403,
        )
    return WorkspaceContext(
        workspace_id=workspace_id, user_id=actor_id, role_code=role_code
    )


@router.post(
    "/integrations/revenueos/campaigns",
    response_model=RevenueOSCampaignIntakeOut,
    status_code=status.HTTP_201_CREATED,
)
def store_revenueos_campaign(
    payload: RevenueOSCampaignIntakeIn,
    response: Response,
    context: WorkspaceContext = Depends(get_revenueos_context),
    db: Session = Depends(get_db),
) -> RevenueOSCampaignIntakeOut:
    """Store a complete STANDARD draft campaign sent by RevenueOS. Never
    activates it: a person reviews the audience and starts it in the UI."""
    result = RevenueOSIntakeService(db).store_campaign(context, payload)
    if result.duplicate:
        response.status_code = status.HTTP_200_OK
    return result


@dataclass(frozen=True)
class ProvisionRequest:
    actor_id: UUID
    payload: RevenueOSUserProvisionIn
    user: EnsuredUser


def prepare_revenueos_user(
    payload: RevenueOSUserProvisionIn,
    actor_id: UUID = Depends(require_revenueos_actor),
) -> ProvisionRequest:
    """Find or create the person's account before any database work (ADR-0020).

    Resolved before `get_db` on purpose: the account lives in Supabase Auth,
    reached over the network, and a pooled connection must not be held while
    waiting on it. Creating the account first is safe to repeat: a retry finds
    it by email.
    """
    settings = Settings.current()
    user = _ensure_account(settings, payload.email, payload.password)
    return ProvisionRequest(actor_id=actor_id, payload=payload, user=user)


def _password_set(password: SecretStr | None, user: EnsuredUser) -> bool | None:
    """Whether the request's password is now the account's password."""
    return None if password is None else user.created


def _ensure_account(
    settings: Settings, email: str, password: SecretStr | None = None
) -> EnsuredUser:
    if (
        not settings.revenueos_provisioning_enabled
        or not settings.supabase_service_role_key
    ):
        raise AppError(
            "integration_not_configured",
            "RevenueOS user provisioning is not enabled",
            status_code=503,
        )
    try:
        return SupabaseAuthAdminClient(settings).ensure_user(
            email, password.get_secret_value() if password is not None else None
        )
    except AuthAdminUnavailableError as exc:
        raise AppError(
            "service_unavailable",
            "The account service is temporarily unavailable. Please retry.",
            status_code=503,
        ) from exc
    except AuthAdminWeakPasswordError as exc:
        raise AppError(
            "weak_password",
            "The password does not meet the account password policy. "
            "Use a longer or stronger one.",
            status_code=422,
        ) from exc
    except AuthAdminRejectedError as exc:
        raise AppError(
            "validation_error",
            "The account service refused this email address",
            status_code=422,
        ) from exc
    except AuthAdminError as exc:
        raise AppError(
            "provider_error",
            "The account service returned an unexpected response",
            status_code=502,
        ) from exc


@provisioning_router.post(
    "/integrations/revenueos/users",
    response_model=RevenueOSUserProvisionOut,
    status_code=status.HTTP_201_CREATED,
)
def provision_revenueos_user(
    response: Response,
    # Declared before `db`: see prepare_revenueos_user.
    prepared: ProvisionRequest = Depends(prepare_revenueos_user),
    db: Session = Depends(get_db),
) -> RevenueOSUserProvisionOut:
    """Give a person an account and a workspace owned by the RevenueOS acting
    user. Never returns or accepts a password."""
    result = RevenueOSProvisioningService(db).provision(
        actor_id=prepared.actor_id, payload=prepared.payload, user=prepared.user
    )
    result.password_set = _password_set(prepared.payload.password, prepared.user)
    if result.duplicate:
        response.status_code = status.HTTP_200_OK
    return result


def require_revenueos_auto_start(
    _actor_id: UUID = Depends(require_revenueos_actor),
) -> None:
    """The start route is a separate decision from intake (ADR-0021): a
    deployment where a person starts every campaign leaves this off."""
    if not Settings.current().revenueos_auto_start_enabled:
        raise AppError(
            "integration_not_configured",
            "Starting campaigns from RevenueOS is not enabled",
            status_code=503,
        )


@router.post(
    "/integrations/revenueos/campaigns/{campaign_id}/start",
    response_model=RevenueOSCampaignStartOut,
    # Runs before the workspace context is resolved, so a disabled route
    # touches no database.
    dependencies=[Depends(require_revenueos_auto_start)],
)
def start_revenueos_campaign(
    campaign_id: UUID,
    context: WorkspaceContext = Depends(get_revenueos_context),
    db: Session = Depends(get_db),
) -> RevenueOSCampaignStartOut:
    """Commit the captured audience and activate the campaign, as the acting
    user. Emails are then sent on the campaign's own schedule."""
    # Same rule as POST /campaigns/{id}/activate: starting needs
    # campaigns.execute, which a Member-role acting user does not have.
    if not has_permission(context.role_code, "campaigns.execute"):
        raise AppError(
            "forbidden",
            "You do not have permission to perform this action",
            status_code=403,
        )
    return RevenueOSStartService(db).start(context, campaign_id)


@dataclass(frozen=True)
class LaunchRequest:
    actor_id: UUID
    payload: RevenueOSLaunchIn
    user: EnsuredUser


def prepare_revenueos_launch(
    payload: RevenueOSLaunchIn,
    actor_id: UUID = Depends(require_revenueos_actor),
) -> LaunchRequest:
    """Check both switches and find or create the account before any database
    work, for the same reasons as prepare_revenueos_user."""
    settings = Settings.current()
    if payload.is_hyper and not settings.personalization_enabled:
        raise AppError(
            "integration_not_configured",
            "Hyper-personalized campaigns are not enabled for this deployment",
            status_code=503,
        )
    if payload.wants_auto_start and not settings.revenueos_auto_start_enabled:
        # Refused whole, before anything is created: storing a draft when the
        # caller asked for a running campaign would be a silent downgrade.
        raise AppError(
            "integration_not_configured",
            "Starting campaigns from RevenueOS is not enabled; send "
            "auto_start false to store a draft",
            status_code=503,
        )
    user = _ensure_account(settings, payload.user.email, payload.user.password)
    return LaunchRequest(actor_id=actor_id, payload=payload, user=user)


@provisioning_router.post(
    "/integrations/revenueos/launch",
    response_model=RevenueOSLaunchOut,
    status_code=status.HTTP_201_CREATED,
)
def launch_revenueos_campaign(
    response: Response,
    # Declared before `db`: see prepare_revenueos_user.
    prepared: LaunchRequest = Depends(prepare_revenueos_launch),
    db: Session = Depends(get_db),
) -> RevenueOSLaunchOut:
    """Everything in one request (ADR-0022): account, workspace, mailbox,
    recipients, campaign and, when asked, the start."""
    result = RevenueOSLaunchService(db).launch(
        actor_id=prepared.actor_id, payload=prepared.payload, user=prepared.user
    )
    result.password_set = _password_set(prepared.payload.user.password, prepared.user)
    if result.duplicate:
        response.status_code = status.HTTP_200_OK
    return result


@router.get(
    "/integrations/revenueos/campaigns/{campaign_id}/samples",
    response_model=RevenueOSSamplesOut,
)
def get_revenueos_samples(
    campaign_id: UUID,
    context: WorkspaceContext = Depends(get_revenueos_context),
    db: Session = Depends(get_db),
) -> RevenueOSSamplesOut:
    """The sample emails of a hyper-personalized campaign, for RevenueOS to
    read before it approves them (ADR-0024)."""
    return RevenueOSApprovalService(db).samples(context, campaign_id)


@router.post(
    "/integrations/revenueos/campaigns/{campaign_id}/approve",
    response_model=RevenueOSCampaignStartOut,
    # Approving here also starts the campaign, so it sits behind the same
    # switch as the start route.
    dependencies=[Depends(require_revenueos_auto_start)],
)
def approve_revenueos_campaign(
    campaign_id: UUID,
    # The batch and digest the reviewer read (ADR-0025). Omitted: the latest.
    payload: ApproveIn | None = None,
    context: WorkspaceContext = Depends(get_revenueos_context),
    db: Session = Depends(get_db),
) -> RevenueOSCampaignStartOut:
    """Approve the sample emails and start the campaign, as the acting user."""
    # Same rule as approving in the app and as the start route.
    if not has_permission(context.role_code, "campaigns.execute"):
        raise AppError(
            "forbidden",
            "You do not have permission to perform this action",
            status_code=403,
        )
    return RevenueOSApprovalService(db).approve_and_start(context, campaign_id, payload)


@router.post(
    "/integrations/revenueos/campaigns/{campaign_id}/feedback",
    response_model=RevenueOSFeedbackOut,
)
def revenueos_sample_feedback(
    campaign_id: UUID,
    payload: RevenueOSFeedbackIn,
    context: WorkspaceContext = Depends(get_revenueos_context),
    db: Session = Depends(get_db),
) -> RevenueOSFeedbackOut:
    """Add a reviewer's feedback to the objective and write new samples for the
    same recipients (ADR-0025). Starts nothing, so it needs no start switch."""
    # Same rule as editing the objective and generating samples in the app.
    if not has_permission(context.role_code, "campaigns.draft"):
        raise AppError(
            "forbidden",
            "You do not have permission to perform this action",
            status_code=403,
        )
    return RevenueOSApprovalService(db).feedback(context, campaign_id, payload)


@router.delete(
    "/integrations/revenueos/mailboxes/{mailbox_id}",
    response_model=DisconnectResponse,
)
def disconnect_revenueos_mailbox(
    mailbox_id: UUID,
    context: WorkspaceContext = Depends(get_revenueos_context),
    db: Session = Depends(get_db),
) -> DisconnectResponse:
    """Disconnect a mailbox RevenueOS connected (its Credentials page's Remove).
    Same rule and service as Mailboxes > Disconnect; repeating it is harmless."""
    if not has_permission(context.role_code, "mailboxes.manage"):
        raise AppError(
            "forbidden",
            "You do not have permission to perform this action",
            status_code=403,
        )
    return MailboxService(MailboxRepository(db)).disconnect_mailbox(
        workspace_id=context.workspace_id,
        user_id=context.user_id,
        mailbox_id=mailbox_id,
    )
