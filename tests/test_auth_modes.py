"""Authentication modes of ZendeskClient: API token (Basic) and OAuth access token (Bearer).

All credentials here are obvious dummies; nothing touches the network.
"""
import base64
import io
import json as _json

import pytest

from zendesk_mcp_server import zendesk_client as zc
from zendesk_mcp_server.zendesk_client import ZendeskClient

DUMMY_EMAIL = "agent@example.com"
DUMMY_API_TOKEN = "dummy-api-token"
DUMMY_OAUTH_TOKEN = "dummy-oauth-token"


@pytest.fixture
def zenpy_calls(monkeypatch):
    """Replace Zenpy in the client module and record the kwargs it is built with."""
    calls = []

    class FakeZenpy:
        def __init__(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(zc, "Zenpy", FakeZenpy)
    return calls


def test_api_token_mode_builds_basic_header(zenpy_calls):
    client = ZendeskClient(subdomain="testsub", email=DUMMY_EMAIL, token=DUMMY_API_TOKEN)

    expected = base64.b64encode(f"{DUMMY_EMAIL}/token:{DUMMY_API_TOKEN}".encode()).decode("ascii")
    assert client.auth_mode == "api_token"
    assert client.auth_header == f"Basic {expected}"
    assert zenpy_calls == [{"subdomain": "testsub", "email": DUMMY_EMAIL, "token": DUMMY_API_TOKEN}]


def test_oauth_mode_builds_bearer_header(zenpy_calls):
    client = ZendeskClient(subdomain="testsub", oauth_token=DUMMY_OAUTH_TOKEN)

    assert client.auth_mode == "oauth"
    assert client.auth_header == f"Bearer {DUMMY_OAUTH_TOKEN}"
    assert zenpy_calls == [{"subdomain": "testsub", "oauth_token": DUMMY_OAUTH_TOKEN}]
    assert client.email is None


def test_oauth_wins_when_both_are_set(zenpy_calls):
    client = ZendeskClient(
        subdomain="testsub",
        email=DUMMY_EMAIL,
        token=DUMMY_API_TOKEN,
        oauth_token=DUMMY_OAUTH_TOKEN,
    )

    assert client.auth_mode == "oauth"
    assert client.auth_header == f"Bearer {DUMMY_OAUTH_TOKEN}"
    # Zenpy must not receive the API token: it would take precedence over oauth_token.
    assert zenpy_calls == [{"subdomain": "testsub", "oauth_token": DUMMY_OAUTH_TOKEN}]


def test_empty_oauth_token_falls_back_to_api_token(zenpy_calls):
    client = ZendeskClient(
        subdomain="testsub", email=DUMMY_EMAIL, token=DUMMY_API_TOKEN, oauth_token=""
    )

    assert client.auth_mode == "api_token"
    assert client.auth_header.startswith("Basic ")


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"email": DUMMY_EMAIL},
        {"token": DUMMY_API_TOKEN},
        {"email": "", "token": DUMMY_API_TOKEN, "oauth_token": ""},
    ],
)
def test_missing_credentials_raise(zenpy_calls, kwargs):
    with pytest.raises(ValueError) as excinfo:
        ZendeskClient(subdomain="testsub", **kwargs)

    message = str(excinfo.value)
    assert "ZENDESK_OAUTH_TOKEN" in message
    assert "ZENDESK_EMAIL" in message and "ZENDESK_API_KEY" in message
    assert DUMMY_API_TOKEN not in message
    assert zenpy_calls == []


def test_missing_subdomain_raises(zenpy_calls):
    with pytest.raises(ValueError, match="ZENDESK_SUBDOMAIN"):
        ZendeskClient(subdomain=None, oauth_token=DUMMY_OAUTH_TOKEN)


def test_real_zenpy_session_carries_bearer_header():
    """The installed Zenpy puts the OAuth token on its session as a Bearer header."""
    client = ZendeskClient(subdomain="testsub", oauth_token=DUMMY_OAUTH_TOKEN)

    session = client.client.tickets.session
    assert session.headers["Authorization"] == f"Bearer {DUMMY_OAUTH_TOKEN}"
    assert session.auth is None


def test_raw_requests_send_bearer_header(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["authorization"] = req.get_header("Authorization")
        return io.BytesIO(_json.dumps({"ok": True}).encode())

    monkeypatch.setattr(zc.urllib.request, "urlopen", fake_urlopen)
    client = ZendeskClient(subdomain="testsub", oauth_token=DUMMY_OAUTH_TOKEN)

    assert client._get_json("tickets.json", {}, error_context="list tickets") == {"ok": True}
    assert seen["authorization"] == f"Bearer {DUMMY_OAUTH_TOKEN}"
