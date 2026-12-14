"""RevenueOS mailbox disconnect (the platform's Credentials > Remove): the route's
key and permission, against a mocked mailbox service (no database). The
disconnect itself is proven by the mailbox service's own tests."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_db
from app.core.config import reset_settings_cache
from app.main import create_app
from app.modules.mailboxes.schemas import DisconnectResponse

WS = uuid.uuid4()
USER = uuid.uuid4()
MAILBOX = uuid.uuid4()
KEY = "test-revenueos-key-0123456789abcdef"
HEADERS = {"X-RevenueOS-Key": KEY}
URL = f"/api/v1/workspaces/{WS}/integrations/revenueos/mailboxes/{MAILBOX}"


def _client(role: str | None = "OWNER") -> tuple[TestClient, MagicMock]:
    app = create_app()
    db = MagicMock()
    db.execute.return_value.scalar.return_value = role
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app), db


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVENUEOS_INTAKE_KEY", KEY)
    monkeypatch.setenv("REVENUEOS_ACTOR_USER_ID", str(USER))
    reset_settings_cache()


@pytest.fixture
def service() -> Iterator[MagicMock]:
    with patch("app.api.v1.integrations.MailboxService") as cls:
        cls.return_value.disconnect_mailbox.return_value = DisconnectResponse(
            mailbox_id=MAILBOX, connection_state="DISCONNECTED"
        )
        yield cls


def test_route_disconnects_as_the_acting_user(configured: None, service: MagicMock) -> None:
    client, _ = _client()

    response = client.delete(URL, headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["connection_state"] == "DISCONNECTED"
    service.return_value.disconnect_mailbox.assert_called_once_with(
        workspace_id=WS, user_id=USER, mailbox_id=MAILBOX
    )


@pytest.mark.parametrize("headers", [{}, {"X-RevenueOS-Key": "wrong"}])
def test_route_rejects_a_missing_or_wrong_key(
    configured: None, service: MagicMock, headers: dict[str, str]
) -> None:
    client, db = _client()

    assert client.delete(URL, headers=headers).status_code == 401
    db.execute.assert_not_called()
    service.return_value.disconnect_mailbox.assert_not_called()


def test_a_member_cannot_disconnect(configured: None, service: MagicMock) -> None:
    client, _ = _client(role="MEMBER")

    assert client.delete(URL, headers=HEADERS).status_code == 403
    service.return_value.disconnect_mailbox.assert_not_called()


def test_a_workspace_revenueos_is_not_in_is_not_found(
    configured: None, service: MagicMock
) -> None:
    client, _ = _client(role=None)

    assert client.delete(URL, headers=HEADERS).status_code == 404
    service.return_value.disconnect_mailbox.assert_not_called()
