#!/usr/bin/env python3
"""Direct WHOOP OAuth setup — uses user's own WHOOP dev app client_id/secret."""

from __future__ import annotations

import argparse
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

# When run as a script, this file sits alongside auth_manager / config in src/
# (git clone) or as top-level modules after `pip install whoop-mcp`. Either
# layout lets these imports resolve without sys.path fiddling.
from auth_manager import TokenManager
from config import (
    WHOOP_CLIENT_ID,
    WHOOP_CLIENT_SECRET,
    WHOOP_OAUTH_AUTH_URL,
    WHOOP_OAUTH_REVOKE_URL,
    WHOOP_OAUTH_TOKEN_URL,
    WHOOP_REDIRECT_URI,
    WHOOP_SCOPES,
)

SCOPES = " ".join(WHOOP_SCOPES)
CALLBACK_TIMEOUT_S = 300

result: dict[str, str | None] = {"code": None, "error": None, "state": None}
callback_received = threading.Event()
expected_state = secrets.token_urlsafe(16)


class CallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:
        pass

    def do_GET(self) -> None:
        qs = parse_qs(urlparse(self.path).query)
        result["code"] = qs.get("code", [None])[0]
        result["error"] = qs.get("error", [None])[0]
        result["state"] = qs.get("state", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        body = (
            b"<h2>Authorization received.</h2><p>You can close this tab.</p>"
            if result["code"]
            else b"<h2>Authorization failed.</h2><pre>" + str(result["error"]).encode() + b"</pre>"
        )
        self.wfile.write(body)
        callback_received.set()


def _revoke_tokens() -> None:
    tm = TokenManager()
    tokens = tm.load_tokens()
    access_token = tokens.get("access_token") if tokens else None
    if access_token:
        try:
            resp = httpx.delete(
                WHOOP_OAUTH_REVOKE_URL,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=30,
            )
            if 200 <= resp.status_code < 300:
                print("WHOOP OAuth access revoked upstream.")
            else:
                print(
                    f"Warning: upstream revoke returned HTTP {resp.status_code}; "
                    "clearing local tokens anyway.",
                    file=sys.stderr,
                )
        except httpx.HTTPError as e:
            print(
                f"Warning: upstream revoke failed ({e}); clearing local tokens anyway.",
                file=sys.stderr,
            )
    else:
        print("No local access token found; clearing token storage if present.")
    tm.clear_tokens()
    print("Local tokens cleared from ~/.whoop-mcp-server/tokens.json.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="whoop-mcp-oauth",
        description=(
            "Run one-shot direct WHOOP OAuth authorization and store encrypted tokens "
            "locally, or pass --revoke to revoke access and delete local tokens."
        ),
    )
    parser.add_argument(
        "--revoke",
        action="store_true",
        help="Revoke WHOOP OAuth access upstream (best-effort) and clear local tokens.",
    )
    args = parser.parse_args(argv)

    if args.revoke:
        _revoke_tokens()
        return

    if not WHOOP_CLIENT_ID or not WHOOP_CLIENT_SECRET:
        print("ERROR: set WHOOP_CLIENT_ID and WHOOP_CLIENT_SECRET env vars before running.")
        sys.exit(1)

    global expected_state
    result.update({"code": None, "error": None, "state": None})
    callback_received.clear()
    expected_state = secrets.token_urlsafe(16)

    parsed = urlparse(WHOOP_REDIRECT_URI)
    host = parsed.hostname or "localhost"
    port = parsed.port or 80
    server = HTTPServer((host, port), CallbackHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    auth_url = f"{WHOOP_OAUTH_AUTH_URL}?" + urlencode(
        {
            "response_type": "code",
            "client_id": WHOOP_CLIENT_ID,
            "redirect_uri": WHOOP_REDIRECT_URI,
            "scope": SCOPES,
            "state": expected_state,
        }
    )

    print(f"Opening browser for WHOOP authorization...\nIf it doesn't open, visit:\n{auth_url}\n")
    webbrowser.open(auth_url)

    print(f"Listening on {WHOOP_REDIRECT_URI} for the callback (timeout: {CALLBACK_TIMEOUT_S}s)...")
    received = callback_received.wait(timeout=CALLBACK_TIMEOUT_S)
    server.shutdown()
    server.server_close()

    if not received:
        print(
            f"ERROR: timed out after {CALLBACK_TIMEOUT_S}s waiting for OAuth callback.",
            file=sys.stderr,
        )
        sys.exit(1)

    if result["error"]:
        print(f"OAuth error: {result['error']}")
        sys.exit(1)
    if result["state"] != expected_state:
        print("State mismatch — aborting.")
        sys.exit(1)

    print("Exchanging code for tokens...")
    resp = httpx.post(
        WHOOP_OAUTH_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": WHOOP_REDIRECT_URI,
            "client_id": WHOOP_CLIENT_ID,
            "client_secret": WHOOP_CLIENT_SECRET,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30,
    )
    if resp.status_code != 200:
        print(f"Token exchange failed: {resp.status_code} {resp.text[:400]}")
        sys.exit(1)

    tokens = resp.json()
    TokenManager().save_tokens(tokens)
    print("Tokens saved to ~/.whoop-mcp-server/tokens.json (encrypted).")
    print(f"Scopes: {tokens.get('scope')}  Expires in: {tokens.get('expires_in')}s")


if __name__ == "__main__":
    main()
