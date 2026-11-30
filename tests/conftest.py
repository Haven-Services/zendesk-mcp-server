"""Test bootstrap.

Importing zendesk_mcp_server pulls in `server`, which constructs a ZendeskClient
(and thus a Zenpy client) at import time. Zenpy validates that credentials are
*present* on construction but makes no network call, so dummy env vars are enough
to let the import succeed. This keeps the pure-helper tests hermetic — no real
credentials, no network. Set before any test module imports the package.
"""
import os

os.environ.setdefault("ZENDESK_SUBDOMAIN", "test")
os.environ.setdefault("ZENDESK_EMAIL", "test@example.com")
os.environ.setdefault("ZENDESK_API_KEY", "dummy-token")
# Keep the import on the API-token path whatever the shell or a local .env holds
# (python-dotenv does not override variables that are already set, even when empty).
os.environ["ZENDESK_OAUTH_TOKEN"] = ""
os.environ["ZENDESK_OAUTH_CLIENT_ID"] = ""
