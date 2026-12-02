"""Zendesk OAuth for one user: PKCE sign-in, token storage, refresh.

- `zendesk-mcp-login` (`login_main`) runs the authorization code flow with PKCE (S256) against a Public OAuth
  client, receives the code on a one-shot listener at the registered loopback redirect URL, exchanges it at
  `/oauth/tokens` and stores the token set in the OS credential store through `keyring` (Windows Credential
  Manager, macOS Keychain) under service `zendesk-mcp-oauth`, user name = the Zendesk subdomain.
- `OAuthTokenManager` serves the stored access token to the server, refreshes it shortly before it expires and
  once after a 401, and writes each rotated refresh token back (Zendesk refresh tokens are single-use).

Tokens are never printed or logged.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("zendesk-mcp-server")

KEYRING_SERVICE = "zendesk-mcp-oauth"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/callback"
DEFAULT_SCOPES = "read tickets:write"
LOGIN_COMMAND = "zendesk-mcp-login"
# Refresh when the access token has less than this many seconds left.
REFRESH_MARGIN_SECONDS = 120

_SUBDOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class OAuthError(Exception):
    """An OAuth step failed. Messages never contain a token."""


class LoginRequired(OAuthError):
    """No usable sign-in is stored; the user has to run the login command."""

    def __init__(self, subdomain: str, reason: str):
        super().__init__(
            f"{reason} Run `{LOGIN_COMMAND}` to sign in to {subdomain}.zendesk.com again; "
            "the server picks up the new sign-in on its next request."
        )


class TokenRequestError(OAuthError):
    """`/oauth/tokens` answered with an HTTP error."""

    def __init__(self, status: int, error: str, description: str = ""):
        self.status = status
        self.error = error
        detail = f": {description}" if description else ""
        super().__init__(f"Zendesk token endpoint returned HTTP {status} ({error}){detail}")


# --- token set ----------------------------------------------------------------


@dataclass(repr=False)
class TokenSet:
    access_token: str
    refresh_token: Optional[str]
    expires_at: Optional[float]  # epoch seconds; None when Zendesk gave no expiry
    refresh_expires_at: Optional[float] = None
    scope: Optional[str] = None
    client_id: Optional[str] = None

    def __repr__(self) -> str:  # never show token values
        return (
            f"TokenSet(expires_at={self.expires_at!r}, refresh_expires_at={self.refresh_expires_at!r}, "
            f"scope={self.scope!r}, client_id={self.client_id!r})"
        )

    @classmethod
    def from_response(cls, body: Dict[str, Any], *, now: float, client_id: str,
                      previous_refresh_token: Optional[str] = None) -> "TokenSet":
        access = body.get("access_token")
        if not access:
            raise OAuthError("Zendesk token response carried no access_token.")
        expires_in = body.get("expires_in")
        refresh_expires_in = body.get("refresh_token_expires_in")
        return cls(
            access_token=access,
            refresh_token=body.get("refresh_token") or previous_refresh_token,
            expires_at=now + float(expires_in) if expires_in is not None else None,
            refresh_expires_at=now + float(refresh_expires_in) if refresh_expires_in is not None else None,
            scope=body.get("scope"),
            client_id=client_id,
        )

    def to_json(self) -> str:
        return json.dumps({
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "refresh_expires_at": self.refresh_expires_at,
            "scope": self.scope,
            "client_id": self.client_id,
        })

    @classmethod
    def from_json(cls, raw: str) -> "TokenSet":
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("access_token"):
            raise ValueError("not a token set")
        return cls(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_at=data.get("expires_at"),
            refresh_expires_at=data.get("refresh_expires_at"),
            scope=data.get("scope"),
            client_id=data.get("client_id"),
        )

    def expires_within(self, seconds: float, now: float) -> bool:
        return self.expires_at is not None and self.expires_at - now <= seconds

    def refresh_expired(self, now: float) -> bool:
        return self.refresh_expires_at is not None and self.refresh_expires_at <= now


# --- credential store -----------------------------------------------------------


def _keyring():
    # Imported lazily so the API-token and static-token modes run without a keyring backend.
    import keyring

    return keyring


def keyring_backend_name() -> str:
    backend = _keyring().get_keyring()
    return getattr(backend, "name", None) or type(backend).__name__


def load_tokens(subdomain: str) -> Optional[TokenSet]:
    try:
        raw = _keyring().get_password(KEYRING_SERVICE, subdomain)
    except Exception as e:
        raise OAuthError(f"Could not read the OS credential store: {type(e).__name__}") from None
    if raw is None:
        return None
    try:
        return TokenSet.from_json(raw)
    except (ValueError, TypeError):
        raise LoginRequired(subdomain, f"The stored Zendesk sign-in for {subdomain} is unreadable.") from None


def save_tokens(subdomain: str, tokens: TokenSet) -> None:
    try:
        _keyring().set_password(KEYRING_SERVICE, subdomain, tokens.to_json())
    except Exception as e:
        raise OAuthError(f"Could not write to the OS credential store: {type(e).__name__}") from None


# --- protocol pieces ------------------------------------------------------------


def validate_subdomain(subdomain: Optional[str]) -> str:
    value = (subdomain or "").strip().lower()
    if not _SUBDOMAIN_RE.match(value):
        raise OAuthError("A Zendesk subdomain is required (letters, digits and hyphens, e.g. `mycompany`).")
    return value


def make_pkce_pair() -> Tuple[str, str]:
    """Return (code_verifier, code_challenge) for PKCE with S256 (RFC 7636)."""
    verifier = secrets.token_urlsafe(64)  # 86 characters from the unreserved set
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge.rstrip(b"=").decode("ascii")


def build_authorize_url(subdomain: str, client_id: str, redirect_uri: str, scopes: str,
                        state: str, code_challenge: str) -> str:
    query = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }, quote_via=urllib.parse.quote)
    return f"https://{subdomain}.zendesk.com/oauth/authorizations/new?{query}"


def _post_token_request(subdomain: str, data: Dict[str, str], *,
                        post: Callable[..., Any] = None, timeout: int = 30) -> Dict[str, Any]:
    post = post or requests.post
    url = f"https://{subdomain}.zendesk.com/oauth/tokens"
    try:
        response = post(url, data=data, headers={"Accept": "application/json"}, timeout=timeout)
    except requests.RequestException as e:
        raise OAuthError(f"Could not reach {subdomain}.zendesk.com: {type(e).__name__}") from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 400:
        error = body.get("error") if isinstance(body, dict) else None
        description = body.get("error_description", "") if isinstance(body, dict) else ""
        raise TokenRequestError(response.status_code, error or "unknown_error", description)
    if not isinstance(body, dict):
        raise OAuthError("Zendesk token response was not a JSON object.")
    return body


def exchange_code(subdomain: str, client_id: str, code: str, code_verifier: str, redirect_uri: str,
                  scopes: str, *, post: Callable[..., Any] = None,
                  clock: Callable[[], float] = time.time) -> TokenSet:
    """Exchange an authorization code for tokens (Public client: PKCE verifier, no client secret)."""
    now = clock()
    body = _post_token_request(subdomain, {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "scope": scopes,
    }, post=post)
    return TokenSet.from_response(body, now=now, client_id=client_id)


def refresh_access_token(subdomain: str, client_id: str, refresh_token: str, *,
                         post: Callable[..., Any] = None,
                         clock: Callable[[], float] = time.time) -> TokenSet:
    """Trade a refresh token for a new access + refresh token pair (Public client: no client secret)."""
    now = clock()
    body = _post_token_request(subdomain, {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }, post=post)
    return TokenSet.from_response(body, now=now, client_id=client_id, previous_refresh_token=refresh_token)


# --- loopback callback -----------------------------------------------------------


def parse_callback(query: Dict[str, str], expected_state: str) -> str:
    """Return the authorization code from the redirect's query, or raise OAuthError."""
    state = query.get("state") or ""
    if not secrets.compare_digest(state.encode(), expected_state.encode()):
        raise OAuthError("The sign-in response did not match this login attempt (state mismatch); nothing was saved.")
    if query.get("error"):
        description = query.get("error_description", "")
        raise OAuthError(f"Zendesk did not grant access: {query['error']} {description}".strip())
    code = query.get("code")
    if not code:
        raise OAuthError("The sign-in response carried no authorization code.")
    return code


def wait_for_callback(redirect_uri: str, expected_state: str, *, timeout: float = 300,
                      on_ready: Optional[Callable[[], None]] = None) -> str:
    """Listen once on the redirect URI's host and port and return the authorization code."""
    parts = urllib.parse.urlsplit(redirect_uri)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost") or not parts.port:
        raise OAuthError("The redirect URL must be http://127.0.0.1:<port>/<path> (or localhost).")
    path = parts.path or "/"
    outcome: Dict[str, Any] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (http.server API)
            request = urllib.parse.urlsplit(self.path)
            if request.path != path or "result" in outcome:
                self.send_response(404)
                self.end_headers()
                return
            query = {k: v[0] for k, v in urllib.parse.parse_qs(request.query).items()}
            try:
                outcome["result"] = parse_callback(query, expected_state)
                message, status = "Zendesk sign-in complete. You can close this window.", 200
            except OAuthError as e:
                outcome["result"] = e
                message, status = "Zendesk sign-in failed. Check the terminal for details.", 400
            page = f"<!doctype html><title>Zendesk sign-in</title><p>{message}</p>".encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, format, *args):  # the request line carries the code: log nothing
            pass

    try:
        server = http.server.HTTPServer(("127.0.0.1", parts.port), Handler)
    except OSError as e:
        raise OAuthError(f"Could not listen on 127.0.0.1:{parts.port} ({e.strerror}); "
                         "close whatever is using that port and try again.") from None
    server.timeout = 0.5
    try:
        if on_ready:
            on_ready()
        deadline = time.monotonic() + timeout
        while "result" not in outcome:
            if time.monotonic() > deadline:
                raise OAuthError(f"No sign-in response within {int(timeout)} seconds; run `{LOGIN_COMMAND}` again.")
            server.handle_request()
    finally:
        server.server_close()
    result = outcome["result"]
    if isinstance(result, OAuthError):
        raise result
    return result


# --- server-side token manager ------------------------------------------------------


class OAuthTokenManager:
    """Keeps a fresh access token for one subdomain, backed by the OS credential store.

    `access_token()` refreshes when fewer than `margin` seconds remain; `refresh_after_unauthorized()` refreshes
    once after a 401. Every refresh first re-reads the store, so a sign-in made by `zendesk-mcp-login` or a
    rotation made by another server process is adopted instead of spending an already-used refresh token.
    """

    def __init__(self, subdomain: str, client_id: str, *, post: Callable[..., Any] = None,
                 clock: Callable[[], float] = time.time, margin: float = REFRESH_MARGIN_SECONDS):
        self.subdomain = validate_subdomain(subdomain)
        self.client_id = client_id
        self._post = post
        self._clock = clock
        self._margin = margin
        self._lock = threading.RLock()
        self._listeners: List[Callable[[str], None]] = []
        self._dead_refresh_token: Optional[str] = None
        tokens = load_tokens(self.subdomain)
        if tokens is None:
            raise LoginRequired(
                self.subdomain,
                f"No Zendesk OAuth sign-in is stored for {self.subdomain}.",
            )
        self._check_client(tokens)
        self._tokens = tokens

    def _check_client(self, tokens: TokenSet) -> None:
        if tokens.client_id and tokens.client_id != self.client_id:
            raise LoginRequired(
                self.subdomain,
                "The stored Zendesk sign-in was made with a different OAuth client than ZENDESK_OAUTH_CLIENT_ID.",
            )

    def add_listener(self, callback: Callable[[str], None]) -> None:
        """Call `callback(access_token)` whenever a new access token is adopted."""
        self._listeners.append(callback)

    @property
    def current_access_token(self) -> str:
        return self._tokens.access_token

    def access_token(self) -> str:
        with self._lock:
            if self._tokens.expires_within(self._margin, self._clock()):
                self._refresh()
            return self._tokens.access_token

    def refresh_after_unauthorized(self, rejected_token: str) -> str:
        with self._lock:
            if self._tokens.access_token != rejected_token:
                return self._tokens.access_token  # already replaced by another request
            self._refresh()
            return self._tokens.access_token

    def _adopt(self, tokens: TokenSet) -> None:
        self._tokens = tokens
        for callback in self._listeners:
            try:
                callback(tokens.access_token)
            except Exception:
                logger.exception("zendesk auth: token listener failed")

    def _adopt_newer_stored(self) -> bool:
        """Adopt a different token set from the store when it is usable; return True if adopted."""
        stored = load_tokens(self.subdomain)
        if stored is None or stored.refresh_token == self._tokens.refresh_token:
            return False
        if (stored.expires_at or 0) < (self._tokens.expires_at or 0):
            return False  # older than what this process holds
        self._check_client(stored)
        self._adopt(stored)
        self._dead_refresh_token = None
        logger.info("zendesk auth: adopted the sign-in stored in the credential store")
        return not stored.expires_within(self._margin, self._clock())

    def _refresh(self) -> None:
        if self._adopt_newer_stored():
            return
        now = self._clock()
        refresh_token = self._tokens.refresh_token
        if not refresh_token:
            raise LoginRequired(self.subdomain, "The stored Zendesk sign-in has no refresh token.")
        if refresh_token == self._dead_refresh_token:
            raise LoginRequired(self.subdomain, "Zendesk refused the stored refresh token.")
        if self._tokens.refresh_expired(now):
            raise LoginRequired(self.subdomain, "The Zendesk refresh token has expired.")
        try:
            new = refresh_access_token(self.subdomain, self.client_id, refresh_token,
                                       post=self._post, clock=self._clock)
        except TokenRequestError as e:
            if e.status in (400, 401, 403):
                if self._adopt_newer_stored():
                    return
                self._dead_refresh_token = refresh_token
                raise LoginRequired(self.subdomain, f"Zendesk refused the refresh token ({e.error}).") from None
            raise OAuthError(f"Refreshing the Zendesk access token failed: {e}") from None
        try:
            save_tokens(self.subdomain, new)
        except OAuthError as e:
            logger.error("zendesk auth: refreshed, but %s; the next server start will need `%s`.",
                         e, LOGIN_COMMAND)
        self._adopt(new)
        logger.info("zendesk auth: access token refreshed")


# --- login command ------------------------------------------------------------------


def _format_time(epoch: Optional[float]) -> str:
    if epoch is None:
        return "no expiry given"
    return datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def login_main(argv: Optional[List[str]] = None, *, open_browser: Callable[[str], bool] = webbrowser.open,
               post: Callable[..., Any] = None) -> int:
    parser = argparse.ArgumentParser(
        prog=LOGIN_COMMAND,
        description="Sign in to Zendesk with your own account and store the OAuth tokens in the OS credential "
                    "store for the Zendesk MCP server.",
    )
    parser.add_argument("--subdomain", default=os.getenv("ZENDESK_SUBDOMAIN"),
                        help="Zendesk subdomain (default: ZENDESK_SUBDOMAIN)")
    parser.add_argument("--client-id", default=os.getenv("ZENDESK_OAUTH_CLIENT_ID"),
                        help="OAuth client unique identifier (default: ZENDESK_OAUTH_CLIENT_ID)")
    parser.add_argument("--scopes", default=os.getenv("ZENDESK_OAUTH_SCOPES") or DEFAULT_SCOPES,
                        help=f"space-separated scopes (default: ZENDESK_OAUTH_SCOPES or '{DEFAULT_SCOPES}')")
    parser.add_argument("--redirect-uri", default=os.getenv("ZENDESK_OAUTH_REDIRECT_URI") or DEFAULT_REDIRECT_URI,
                        help=f"registered redirect URL (default: ZENDESK_OAUTH_REDIRECT_URI or {DEFAULT_REDIRECT_URI})")
    parser.add_argument("--timeout", type=int, default=300, help="seconds to wait for the browser (default 300)")
    parser.add_argument("--no-browser", action="store_true", help="print the sign-in URL instead of opening it")
    args = parser.parse_args(argv)

    try:
        subdomain = validate_subdomain(args.subdomain)
        if not args.client_id:
            raise OAuthError("An OAuth client id is required: set ZENDESK_OAUTH_CLIENT_ID or pass --client-id.")
        verifier, challenge = make_pkce_pair()
        state = secrets.token_urlsafe(32)
        url = build_authorize_url(subdomain, args.client_id, args.redirect_uri, args.scopes, state, challenge)

        def ready() -> None:
            if not args.no_browser and open_browser(url):
                print(f"Your browser is open at {subdomain}.zendesk.com: sign in and choose Allow.")
            else:
                print("Open this address in your browser, sign in and choose Allow:")
            print(url)
            print(f"Waiting up to {args.timeout} seconds for the sign-in to finish...")

        code = wait_for_callback(args.redirect_uri, state, timeout=args.timeout, on_ready=ready)
        tokens = exchange_code(subdomain, args.client_id, code, verifier, args.redirect_uri, args.scopes,
                               post=post)
        save_tokens(subdomain, tokens)
    except OAuthError as e:
        print(f"Sign-in failed: {e}", file=sys.stderr)
        return 1

    print(f"Signed in to {subdomain}.zendesk.com. Tokens saved in {keyring_backend_name()} "
          f"as '{KEYRING_SERVICE}' / '{subdomain}'.")
    print(f"Access token valid until {_format_time(tokens.expires_at)}; the MCP server renews it on its own.")
    print(f"If the server later reports that a sign-in is needed, run `{LOGIN_COMMAND}` again.")
    return 0
