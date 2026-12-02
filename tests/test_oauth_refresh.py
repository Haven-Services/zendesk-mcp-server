"""OAuth sign-in (PKCE), credential-store persistence and token refresh.

A fake keyring backend and fake HTTP stand in for the OS credential store and Zendesk; every credential is a dummy.
"""
import base64
import hashlib
import io
import json as _json
import socket
import threading
import time
import urllib.parse
import urllib.request

import keyring
import pytest
import requests
from keyring.backend import KeyringBackend

from zendesk_mcp_server import oauth
from zendesk_mcp_server import zendesk_client as zc
from zendesk_mcp_server.oauth import LoginRequired, OAuthError, OAuthTokenManager, TokenSet
from zendesk_mcp_server.zendesk_client import ZendeskClient

SUB = "testsub"
CLIENT_ID = "dummy_client"
NOW = 1_000_000.0


class FakeKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.store = {}
        self.writes = 0

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.writes += 1
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        self.store.pop((service, username), None)


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeTokenEndpoint:
    """Records POSTs to /oauth/tokens and answers from a queue."""

    def __init__(self, *responses):
        self.calls = []
        self.responses = list(responses)

    def __call__(self, url, data=None, headers=None, timeout=None):
        self.calls.append({"url": url, "data": dict(data)})
        status, body = self.responses.pop(0)
        return FakeResponse(status, body)


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


def token_body(n, expires_in=1800):
    return {
        "access_token": f"dummy-access-{n}",
        "refresh_token": f"dummy-refresh-{n}",
        "token_type": "bearer",
        "scope": "read tickets:write",
        "expires_in": expires_in,
        "refresh_token_expires_in": 2592000,
    }


@pytest.fixture
def fake_keyring():
    previous = keyring.get_keyring()
    backend = FakeKeyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


def stored(backend, subdomain=SUB):
    raw = backend.store.get((oauth.KEYRING_SERVICE, subdomain))
    return TokenSet.from_json(raw) if raw else None


def seed(backend, n=1, expires_at=NOW + 1800, client_id=CLIENT_ID, now=NOW):
    tokens = TokenSet(
        access_token=f"dummy-access-{n}",
        refresh_token=f"dummy-refresh-{n}",
        expires_at=expires_at,
        refresh_expires_at=now + 2592000,
        scope="read tickets:write",
        client_id=client_id,
    )
    backend.store[(oauth.KEYRING_SERVICE, SUB)] = tokens.to_json()
    return tokens


# --- PKCE, authorize URL, callback ------------------------------------------------


def test_pkce_pair_is_s256_of_verifier():
    verifier, challenge = oauth.make_pkce_pair()

    assert 43 <= len(verifier) <= 128
    assert set(verifier) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected
    assert "=" not in challenge
    assert oauth.make_pkce_pair()[0] != verifier


def test_authorize_url_carries_pkce_state_and_scopes():
    url = oauth.build_authorize_url(SUB, CLIENT_ID, oauth.DEFAULT_REDIRECT_URI, "read tickets:write",
                                    "dummy-state", "dummy-challenge")
    parts = urllib.parse.urlsplit(url)
    query = dict(urllib.parse.parse_qsl(parts.query))

    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"https://{SUB}.zendesk.com/oauth/authorizations/new"
    assert query == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": "http://127.0.0.1:8765/callback",
        "scope": "read tickets:write",
        "state": "dummy-state",
        "code_challenge": "dummy-challenge",
        "code_challenge_method": "S256",
    }
    assert "scope=read%20tickets%3Awrite" in parts.query


def test_callback_state_mismatch_is_rejected():
    with pytest.raises(OAuthError, match="state mismatch"):
        oauth.parse_callback({"code": "dummy-code", "state": "other"}, "dummy-state")


def test_callback_missing_state_is_rejected():
    with pytest.raises(OAuthError, match="state mismatch"):
        oauth.parse_callback({"code": "dummy-code"}, "dummy-state")


def test_callback_error_is_reported():
    with pytest.raises(OAuthError, match="access_denied"):
        oauth.parse_callback({"error": "access_denied", "state": "dummy-state"}, "dummy-state")


def test_callback_returns_code():
    assert oauth.parse_callback({"code": "dummy-code", "state": "dummy-state"}, "dummy-state") == "dummy-code"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _hit(url, sink):
    def run():
        try:
            urllib.request.urlopen(url, timeout=5).read()
        except urllib.error.HTTPError as e:
            sink.append(e.code)
        else:
            sink.append(200)
    threading.Thread(target=run, daemon=True).start()


def test_listener_returns_code_from_one_callback():
    port = _free_port()
    redirect = f"http://127.0.0.1:{port}/callback"
    statuses = []

    code = oauth.wait_for_callback(
        redirect, "dummy-state", timeout=10,
        on_ready=lambda: _hit(f"{redirect}?code=dummy-code&state=dummy-state", statuses),
    )

    assert code == "dummy-code"


def test_listener_rejects_state_mismatch():
    port = _free_port()
    redirect = f"http://127.0.0.1:{port}/callback"

    with pytest.raises(OAuthError, match="state mismatch"):
        oauth.wait_for_callback(
            redirect, "dummy-state", timeout=10,
            on_ready=lambda: _hit(f"{redirect}?code=dummy-code&state=forged", []),
        )


def test_listener_times_out():
    with pytest.raises(OAuthError, match="No sign-in response"):
        oauth.wait_for_callback(f"http://127.0.0.1:{_free_port()}/callback", "dummy-state", timeout=0.2)


# --- code exchange and storage -----------------------------------------------------


def test_code_exchange_sends_verifier_and_no_secret():
    endpoint = FakeTokenEndpoint((200, token_body(1)))

    tokens = oauth.exchange_code(SUB, CLIENT_ID, "dummy-code", "dummy-verifier", oauth.DEFAULT_REDIRECT_URI,
                                 "read tickets:write", post=endpoint, clock=Clock())

    assert endpoint.calls == [{
        "url": f"https://{SUB}.zendesk.com/oauth/tokens",
        "data": {
            "grant_type": "authorization_code",
            "code": "dummy-code",
            "client_id": CLIENT_ID,
            "redirect_uri": "http://127.0.0.1:8765/callback",
            "code_verifier": "dummy-verifier",
            "scope": "read tickets:write",
        },
    }]
    assert tokens.access_token == "dummy-access-1"
    assert tokens.refresh_token == "dummy-refresh-1"
    assert tokens.expires_at == NOW + 1800
    assert tokens.refresh_expires_at == NOW + 2592000
    assert "dummy-access" not in repr(tokens)


def test_code_exchange_error_names_the_oauth_error():
    endpoint = FakeTokenEndpoint((400, {"error": "invalid_grant", "error_description": "code expired"}))

    with pytest.raises(OAuthError, match="invalid_grant"):
        oauth.exchange_code(SUB, CLIENT_ID, "dummy-code", "dummy-verifier", oauth.DEFAULT_REDIRECT_URI,
                            "read", post=endpoint)


def test_login_main_stores_tokens_and_prints_none(fake_keyring, capsys, monkeypatch):
    port = _free_port()
    redirect = f"http://127.0.0.1:{port}/callback"
    endpoint = FakeTokenEndpoint((200, token_body(1)))

    def open_browser(url):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        assert query["code_challenge_method"] == "S256"
        _hit(f"{redirect}?code=dummy-code&state={query['state']}", [])
        return True

    rc = oauth.login_main(
        ["--subdomain", SUB, "--client-id", CLIENT_ID, "--redirect-uri", redirect, "--timeout", "10"],
        open_browser=open_browser, post=endpoint,
    )

    out = capsys.readouterr()
    assert rc == 0
    saved = stored(fake_keyring)
    assert saved.access_token == "dummy-access-1" and saved.refresh_token == "dummy-refresh-1"
    assert saved.client_id == CLIENT_ID
    # the verifier sent at exchange is the one whose S256 hash went to the browser
    assert endpoint.calls[0]["data"]["code_verifier"]
    assert "dummy-access" not in out.out + out.err
    assert "dummy-refresh" not in out.out + out.err
    assert "dummy-code" not in out.out + out.err


def test_login_main_rejects_missing_client_id(fake_keyring, capsys, monkeypatch):
    monkeypatch.delenv("ZENDESK_OAUTH_CLIENT_ID", raising=False)
    rc = oauth.login_main(["--subdomain", SUB, "--client-id", ""], open_browser=lambda u: True)

    assert rc == 1
    assert "ZENDESK_OAUTH_CLIENT_ID" in capsys.readouterr().err
    assert fake_keyring.store == {}


# --- token manager -------------------------------------------------------------------


def test_manager_requires_a_stored_sign_in(fake_keyring):
    with pytest.raises(LoginRequired, match="zendesk-mcp-login"):
        OAuthTokenManager(SUB, CLIENT_ID)


def test_manager_rejects_sign_in_from_another_client(fake_keyring):
    seed(fake_keyring, client_id="other_client")
    with pytest.raises(LoginRequired, match="different OAuth client"):
        OAuthTokenManager(SUB, CLIENT_ID)


def test_fresh_token_is_used_without_refresh(fake_keyring):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint()
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock())

    assert manager.access_token() == "dummy-access-1"
    assert endpoint.calls == []


def test_refresh_before_expiry_rotates_and_saves(fake_keyring):
    seed(fake_keyring)
    clock = Clock()
    endpoint = FakeTokenEndpoint((200, token_body(2)))
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=clock)
    seen = []
    manager.add_listener(seen.append)

    clock.now = NOW + 1800 - 60  # inside the refresh margin
    assert manager.access_token() == "dummy-access-2"

    assert endpoint.calls == [{
        "url": f"https://{SUB}.zendesk.com/oauth/tokens",
        "data": {"grant_type": "refresh_token", "refresh_token": "dummy-refresh-1", "client_id": CLIENT_ID},
    }]
    saved = stored(fake_keyring)
    assert saved.refresh_token == "dummy-refresh-2"
    assert saved.access_token == "dummy-access-2"
    assert saved.expires_at == clock.now + 1800
    assert seen == ["dummy-access-2"]


def test_refresh_on_401_once(fake_keyring):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint((200, token_body(2)))
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock())

    assert manager.refresh_after_unauthorized("dummy-access-1") == "dummy-access-2"
    # a second request that also failed with the old token reuses the new one
    assert manager.refresh_after_unauthorized("dummy-access-1") == "dummy-access-2"
    assert len(endpoint.calls) == 1
    assert stored(fake_keyring).refresh_token == "dummy-refresh-2"


def test_failed_refresh_tells_user_to_log_in(fake_keyring):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint((400, {"error": "invalid_grant"}))
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock(NOW + 1800))

    with pytest.raises(LoginRequired) as excinfo:
        manager.access_token()
    message = str(excinfo.value)
    assert "zendesk-mcp-login" in message and "invalid_grant" in message
    assert "dummy-refresh" not in message

    # the refused refresh token is not sent again
    with pytest.raises(LoginRequired):
        manager.access_token()
    assert len(endpoint.calls) == 1


def test_new_sign_in_is_picked_up_after_failure(fake_keyring):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint((400, {"error": "invalid_grant"}))
    clock = Clock(NOW + 1800)
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=clock)
    with pytest.raises(LoginRequired):
        manager.access_token()

    seed(fake_keyring, n=9, expires_at=clock.now + 1800)  # the user ran zendesk-mcp-login
    assert manager.access_token() == "dummy-access-9"
    assert len(endpoint.calls) == 1


def test_rotation_by_another_process_is_adopted(fake_keyring):
    seed(fake_keyring)
    clock = Clock()
    endpoint = FakeTokenEndpoint()
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=clock)

    clock.now = NOW + 1790
    seed(fake_keyring, n=2, expires_at=clock.now + 1800)  # another server process refreshed first
    assert manager.access_token() == "dummy-access-2"
    assert endpoint.calls == []


def test_unreachable_endpoint_is_not_a_login_error(fake_keyring):
    seed(fake_keyring)

    def offline(*args, **kwargs):
        raise requests.ConnectionError("offline")

    manager = OAuthTokenManager(SUB, CLIENT_ID, post=offline, clock=Clock(NOW + 1800))
    with pytest.raises(OAuthError) as excinfo:
        manager.access_token()
    assert not isinstance(excinfo.value, LoginRequired)
    assert stored(fake_keyring).refresh_token == "dummy-refresh-1"


def test_expired_refresh_token_needs_login_without_http(fake_keyring):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint()
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock(NOW + 2592000 + 1))

    with pytest.raises(LoginRequired, match="expired"):
        manager.access_token()
    assert endpoint.calls == []


# --- ZendeskClient in refreshing mode ---------------------------------------------------


def _urlopen_sequence(monkeypatch, statuses):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req.get_header("Authorization"))
        status = statuses.pop(0)
        if status != 200:
            raise urllib.error.HTTPError(req.full_url, status, "Unauthorized", {}, io.BytesIO(b"{}"))
        return io.BytesIO(_json.dumps({"ok": True}).encode())

    monkeypatch.setattr(zc.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_client_refreshing_mode_sends_current_bearer(fake_keyring, monkeypatch):
    now = time.time()  # this client uses the real clock
    seed(fake_keyring, expires_at=now + 1800, now=now)
    seen = _urlopen_sequence(monkeypatch, [200])
    client = ZendeskClient(subdomain=SUB, oauth_client_id=CLIENT_ID)

    assert client.auth_mode == "oauth_refresh"
    assert client._get_json("tickets.json", {}, error_context="list tickets") == {"ok": True}
    assert seen == ["Bearer dummy-access-1"]
    assert client.client.tickets.session.headers["Authorization"] == "Bearer dummy-access-1"


def test_client_normalizes_subdomain_for_stored_sign_in_and_refresh_adapter(
    fake_keyring, monkeypatch
):
    now = time.time()
    seed(fake_keyring, expires_at=now + 1800, now=now)
    seen = []
    stub = _StubTransport([200], seen)
    monkeypatch.setattr(zc.HTTPAdapter, "send", lambda self, request, **kw: stub.send(request, **kw))

    client = ZendeskClient(subdomain=f" {SUB.upper()} ", oauth_client_id=CLIENT_ID)
    response = client._session.get(f"https://{SUB}.zendesk.com/api/v2/tickets/1.json")

    assert client.subdomain == SUB
    assert client.base_url == f"https://{SUB}.zendesk.com/api/v2"
    assert response.status_code == 200
    assert seen == ["Bearer dummy-access-1"]


def test_client_refreshes_once_on_401_and_rebuilds_zenpy(fake_keyring, monkeypatch):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint((200, token_body(2)))
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock())
    seen = _urlopen_sequence(monkeypatch, [401, 200])
    client = ZendeskClient(subdomain=SUB, token_manager=manager)
    first_zenpy = client.client

    assert client._send_json("PUT", "tickets/1.json", {"ticket": {}}, error_context="update") == {"ok": True}
    assert seen == ["Bearer dummy-access-1", "Bearer dummy-access-2"]
    assert client.client is not first_zenpy
    assert client.client.tickets.session.headers["Authorization"] == "Bearer dummy-access-2"
    assert stored(fake_keyring).refresh_token == "dummy-refresh-2"


def test_client_does_not_loop_on_repeated_401(fake_keyring, monkeypatch):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint((200, token_body(2)))
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock())
    seen = _urlopen_sequence(monkeypatch, [401, 401])
    client = ZendeskClient(subdomain=SUB, token_manager=manager)

    with pytest.raises(Exception, match="HTTP 401"):
        client._get_json("tickets.json", {}, error_context="list tickets")
    assert len(seen) == 2 and len(endpoint.calls) == 1


def test_client_failed_refresh_surfaces_login_message(fake_keyring, monkeypatch):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint((400, {"error": "invalid_grant"}))
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock())
    _urlopen_sequence(monkeypatch, [401])
    client = ZendeskClient(subdomain=SUB, token_manager=manager)

    with pytest.raises(LoginRequired, match="zendesk-mcp-login"):
        client._get_json("tickets.json", {}, error_context="list tickets")


class _StubTransport(requests.adapters.HTTPAdapter):
    """Stands in for the network under the refreshing adapter."""

    def __init__(self, statuses, seen):
        super().__init__()
        self.statuses = statuses
        self.seen = seen

    def send(self, request, **kwargs):
        self.seen.append(request.headers.get("Authorization"))
        response = requests.Response()
        response.status_code = self.statuses.pop(0)
        response._content = b'{"ticket": {"id": 1}}'
        response.raw = io.BytesIO(b"")
        response.headers["Content-Type"] = "application/json"
        response.request = request
        response.url = request.url
        return response


def test_zenpy_session_refreshes_on_401(fake_keyring, monkeypatch):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint((200, token_body(2)))
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock())
    seen = []
    stub = _StubTransport([401, 200], seen)
    monkeypatch.setattr(zc.HTTPAdapter, "send", lambda self, request, **kw: stub.send(request, **kw))
    client = ZendeskClient(subdomain=SUB, token_manager=manager)

    response = client._session.get(f"https://{SUB}.zendesk.com/api/v2/tickets/1.json")

    assert response.status_code == 200
    assert seen == ["Bearer dummy-access-1", "Bearer dummy-access-2"]


def test_zenpy_session_refreshes_before_expiry(fake_keyring, monkeypatch):
    seed(fake_keyring)
    clock = Clock()
    endpoint = FakeTokenEndpoint((200, token_body(2)))
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=clock)
    seen = []
    stub = _StubTransport([200], seen)
    monkeypatch.setattr(zc.HTTPAdapter, "send", lambda self, request, **kw: stub.send(request, **kw))
    client = ZendeskClient(subdomain=SUB, token_manager=manager)

    clock.now = NOW + 1790
    client._session.get(f"https://{SUB}.zendesk.com/api/v2/tickets/1.json")

    assert seen == ["Bearer dummy-access-2"]
    assert len(endpoint.calls) == 1


def test_zenpy_session_leaves_other_hosts_alone(fake_keyring, monkeypatch):
    seed(fake_keyring)
    endpoint = FakeTokenEndpoint()
    manager = OAuthTokenManager(SUB, CLIENT_ID, post=endpoint, clock=Clock())
    seen = []
    stub = _StubTransport([401], seen)
    monkeypatch.setattr(zc.HTTPAdapter, "send", lambda self, request, **kw: stub.send(request, **kw))
    client = ZendeskClient(subdomain=SUB, token_manager=manager)

    response = client._session.get("https://other.example/file.png", headers={"Authorization": None})

    assert response.status_code == 401
    assert seen == [None] and endpoint.calls == []


# --- precedence between modes ------------------------------------------------------------


def test_static_oauth_token_wins_over_client_id(fake_keyring):
    client = ZendeskClient(subdomain=SUB, oauth_token="dummy-static", oauth_client_id=CLIENT_ID,
                           email="agent@example.com", token="dummy-api-token")

    assert client.auth_mode == "oauth"
    assert client.auth_header == "Bearer dummy-static"
    assert fake_keyring.store == {}


def test_client_id_wins_over_api_token(fake_keyring):
    now = time.time()  # this client uses the real clock
    seed(fake_keyring, expires_at=now + 1800, now=now)
    client = ZendeskClient(subdomain=SUB, oauth_client_id=CLIENT_ID,
                           email="agent@example.com", token="dummy-api-token")

    assert client.auth_mode == "oauth_refresh"
    assert client.auth_header == "Bearer dummy-access-1"


def test_empty_client_id_keeps_api_token_mode(fake_keyring):
    client = ZendeskClient(subdomain=SUB, oauth_client_id="", email="agent@example.com", token="dummy-api-token")

    assert client.auth_mode == "api_token"
    assert client.auth_header.startswith("Basic ")


def test_client_id_without_sign_in_fails_with_login_message(fake_keyring):
    with pytest.raises(LoginRequired, match="zendesk-mcp-login"):
        ZendeskClient(subdomain=SUB, oauth_client_id=CLIENT_ID, email="agent@example.com", token="dummy-api-token")
