"""One-time Gmail OAuth helper for Relocate USA.

Creates an OAuth refresh token for the monitoring account. The token is only
written to the local .env when --write-env is passed; it is never sent anywhere
except Google's token endpoint.
"""
import argparse
import getpass
import http.server
import os
import socketserver
import time
import urllib.parse
import webbrowser
from pathlib import Path

import httpx
from dotenv import load_dotenv

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
]


class _Handler(http.server.BaseHTTPRequestHandler):
    code = None
    error = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        _Handler.code = (params.get("code") or [None])[0]
        _Handler.error = (params.get("error") or [None])[0]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Gmail authorization received. You can close this tab.")

    def log_message(self, *args):
        return


def _write_env(path: Path, values: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for key, value in values.items():
        prefix = f"{key}="
        if any(line.startswith(prefix) for line in lines):
            lines = [f"{key}={value}" if line.startswith(prefix) else line for line in lines]
        else:
            lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-env", action="store_true", help="write GMAIL_* values to .env")
    args = parser.parse_args()
    load_dotenv()

    client_id = os.getenv("GMAIL_CLIENT_ID") or input("Google OAuth client ID: ").strip()
    client_secret = os.getenv("GMAIL_CLIENT_SECRET") or getpass.getpass("Google OAuth client secret: ").strip()
    if not client_id or not client_secret:
        print("client_id and client_secret are required")
        return 1

    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as server:
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/"
        auth_url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
        })
        print("Opening Google authorization in your browser...")
        print("Sign in with the monitoring Gmail account and approve readonly+compose.")
        webbrowser.open(auth_url)
        server.timeout = 5
        deadline = time.monotonic() + 600
        while _Handler.code is None and _Handler.error is None and time.monotonic() < deadline:
            server.handle_request()

    if _Handler.error:
        print(f"Google authorization failed: {_Handler.error}")
        return 1
    if not _Handler.code:
        print("No authorization code received")
        return 1

    response = httpx.post(TOKEN_URL, data={
        "client_id": client_id,
        "client_secret": client_secret,
        "code": _Handler.code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }, timeout=30.0)
    response.raise_for_status()
    token = response.json()
    refresh = token.get("refresh_token")
    if not refresh:
        print("Google did not return a refresh_token. Revoke prior access and rerun with prompt=consent.")
        return 1

    values = {
        "GMAIL_CLIENT_ID": client_id,
        "GMAIL_CLIENT_SECRET": client_secret,
        "GMAIL_REFRESH_TOKEN": refresh,
    }
    if args.write_env:
        _write_env(Path(".env"), values)
        print("GMAIL_* values written to .env")
    else:
        print("Authorization complete. Add GMAIL_REFRESH_TOKEN to .env (value intentionally not printed).")
        print("Rerun with --write-env to store the full OAuth configuration automatically.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
