"""OAuth 2.1 for fooood's MCP server: one-time sign-in, then refresh on demand.

fooood is its own authorization server (dynamic client registration + PKCE,
loopback redirects allowed). The Pi has no browser, so `oog-fooood-login`
prints a URL to open anywhere; after you approve, the browser lands on a
localhost page that fails to load. Paste that address back into the terminal.
"""

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .config import config

REDIRECT = "http://127.0.0.1:53682/callback"
TOKEN_FILE = config.state_dir / "fooood_token.json"


def _origin() -> str:
    u = urlparse(config.fooood_mcp_url)
    return f"{u.scheme}://{u.netloc}"


def _metadata(client: httpx.Client) -> dict:
    r = client.get(f"{_origin()}/.well-known/oauth-authorization-server")
    r.raise_for_status()
    return r.json()


def _save(data: dict) -> None:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.touch(mode=0o600, exist_ok=True)
    TOKEN_FILE.write_text(json.dumps(data, indent=2))


def login() -> None:
    with httpx.Client(timeout=30) as client:
        meta = _metadata(client)
        reg = client.post(
            meta["registration_endpoint"],
            json={
                "client_name": "oog",
                "redirect_uris": [REDIRECT],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        reg.raise_for_status()
        client_id = reg.json()["client_id"]

        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        url = meta["authorization_endpoint"] + "?" + urlencode({
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "read write",
            "state": state,
            "resource": config.fooood_mcp_url,
        })
        print(f"Open this URL, sign in and Allow:\n\n{url}\n")
        pasted = input("Paste the address of the page you land on: ").strip()
        q = parse_qs(urlparse(pasted).query)
        if q.get("state", [""])[0] != state:
            raise SystemExit("state mismatch; start again")
        if "code" not in q:
            raise SystemExit(f"no code in that address: {q.get('error', ['?'])[0]}")

        tok = client.post(meta["token_endpoint"], data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": config.fooood_mcp_url,
        })
        tok.raise_for_status()
        _store_token(tok.json(), client_id, meta["token_endpoint"])
    print(f"Saved {TOKEN_FILE}")


def _store_token(tok: dict, client_id: str, token_endpoint: str) -> dict:
    data = {
        "client_id": client_id,
        "token_endpoint": token_endpoint,
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token"),
        "expires_at": time.time() + int(tok.get("expires_in", 3600)),
    }
    _save(data)
    return data


async def access_token() -> str | None:
    """A valid access token, refreshed when under 5 minutes from expiry. None if never logged in."""
    if not TOKEN_FILE.exists():
        return None
    data = json.loads(TOKEN_FILE.read_text())
    if data["expires_at"] - time.time() > 300:
        return data["access_token"]
    if not data.get("refresh_token"):
        return None
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(data["token_endpoint"], data={
            "grant_type": "refresh_token",
            "refresh_token": data["refresh_token"],
            "client_id": data["client_id"],
            "resource": config.fooood_mcp_url,
        })
    if r.status_code != 200:
        return None
    tok = r.json()
    tok.setdefault("refresh_token", data["refresh_token"])  # refresh tokens may rotate
    return _store_token(tok, data["client_id"], data["token_endpoint"])["access_token"]


def main() -> None:
    login()
