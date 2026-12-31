"""OAuth sign-in for the board, so the Claude apps can connect as a custom connector.

claude.ai, Claude Desktop, mobile and Cowork add a remote MCP server by URL and
sign in with OAuth 2.1: Dynamic Client Registration, PKCE (S256), then an
authorization code and rotating refresh tokens. Claude Code does the same with
a loopback redirect.

How it's kept to Dane alone:
- Anyone can register a client (that's what DCR is), but only for the Claude
  callback URLs, and a client can do nothing by itself.
- The authorization page is on the owner page's private port. Opening it takes
  the same gates as the owner page: exe.dev sign-in, the owner's email, a paired
  browser. Approving is a POST with that browser's CSRF token, about a pending
  request whose details the server stored when the page was shown, so nothing
  in the approval can be swapped.
- An approval makes a board key with maker scopes only (talk, make cards, see
  its own cards). It shows in the Keys tab as a connector, and revoking it there
  ends every token it has.
- Codes are single-use, last 5 minutes, and are tied to the client, the
  redirect and the PKCE challenge. Using a code or a refresh token twice
  revokes the whole connection, since that means someone copied it.
- Access tokens last an hour. Everything is stored hashed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from typing import Any
from urllib.parse import urlencode, urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import board
from .board import BoardError

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    redirect_uris TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    last_used_at  TEXT
);
CREATE TABLE IF NOT EXISTS oauth_pending (
    id             TEXT PRIMARY KEY,
    client_id      TEXT NOT NULL,
    redirect_uri   TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    state          TEXT,
    device_id      TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    used_at        TEXT
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash      TEXT PRIMARY KEY,
    client_id      TEXT NOT NULL,
    redirect_uri   TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    key_id         TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    used_at        TEXT
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash  TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    key_id      TEXT NOT NULL,
    client_id   TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    used_at     TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS oauth_tokens_key ON oauth_tokens(key_id);
"""

ACCESS_MINUTES = 60
REFRESH_DAYS = 30
CODE_MINUTES = 5
PENDING_MINUTES = 10
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
_LOOPBACK = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d{1,5})?/callback$")
ACCESS_RE = re.compile(r"^lra_[A-Za-z0-9_\-]{40,}$")
REFRESH_PREFIX = "lrr_"


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(board_keys)")}
    if "client_id" not in cols:
        conn.execute("ALTER TABLE board_keys ADD COLUMN client_id TEXT")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def redirect_allowed(uri: str) -> bool:
    """The Claude apps' callback, or Claude Code's loopback callback on any port."""
    return uri == CLAUDE_CALLBACK or bool(_LOOPBACK.match(uri or ""))


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9\-._~]{43,128}", verifier or ""):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge)


# ---------------------------------------------------------------- clients


def register_client(conn, name: str | None, redirect_uris: list[str]) -> dict[str, Any]:
    if not redirect_uris or not isinstance(redirect_uris, list) or len(redirect_uris) > 5:
        raise BoardError("redirect_uris: give one to five")
    bad = [u for u in redirect_uris if not isinstance(u, str) or not redirect_allowed(u)]
    if bad:
        raise BoardError("redirect_uris: only Claude's callback URLs are accepted here")
    name = re.sub(r"[^\w .:()\-]", "", (name or "Claude"))[:60] or "Claude"
    # Clients that never finished signing in are dropped after a day.
    conn.execute("DELETE FROM oauth_clients WHERE last_used_at IS NULL AND created_at < ?", (board._later(days=-1),))
    cid = "lrc_" + secrets.token_urlsafe(18)
    conn.execute("INSERT INTO oauth_clients (id, name, redirect_uris, created_at) VALUES (?, ?, ?, ?)",
                 (cid, name, json.dumps(redirect_uris), board.now()))
    return {"client_id": cid, "client_name": name, "redirect_uris": redirect_uris,
            "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"]}


def get_client(conn, client_id: str):
    return conn.execute("SELECT * FROM oauth_clients WHERE id = ?", (client_id or "",)).fetchone()


# ---------------------------------------------------------------- authorize


def start_authorize(conn, params: dict[str, str], device_id: str, resource_url: str) -> dict[str, Any]:
    """Check an authorization request and store it. Returns what the consent page shows."""
    if params.get("response_type") != "code":
        raise BoardError("response_type must be code")
    client = get_client(conn, params.get("client_id", ""))
    if not client:
        raise BoardError("unknown client: add the connector again in Claude")
    redirect = params.get("redirect_uri", "")
    if redirect not in json.loads(client["redirect_uris"]) or not redirect_allowed(redirect):
        raise BoardError("this redirect address isn't registered for that client")
    if params.get("code_challenge_method") != "S256" or not re.fullmatch(r"[A-Za-z0-9\-_]{43}", params.get("code_challenge", "")):
        raise BoardError("a PKCE S256 code_challenge is required")
    resource = params.get("resource")
    if resource and resource.rstrip("/") != resource_url.rstrip("/"):
        raise BoardError("this sign-in is for a different server")
    pid = secrets.token_urlsafe(18)
    conn.execute(
        "INSERT INTO oauth_pending (id, client_id, redirect_uri, code_challenge, state, device_id, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (pid, client["id"], redirect, params["code_challenge"], (params.get("state") or "")[:500] or None, device_id,
         board._later(minutes=PENDING_MINUTES)))
    return {"pending_id": pid, "client_name": client["name"], "redirect_host": urlsplit(redirect).netloc,
            "loopback": redirect != CLAUDE_CALLBACK}


def finish_authorize(conn, pending_id: str, device_id: str, approve: bool, agent: str, boards: list[str],
                     issuer: str) -> str:
    """Approve or deny a stored request from the same paired browser. Returns where to send the browser."""
    row = conn.execute("SELECT * FROM oauth_pending WHERE id = ?", (pending_id or "",)).fetchone()
    if not row or row["used_at"] or row["expires_at"] < board.now() or row["device_id"] != device_id:
        raise BoardError("This sign-in request has expired or was already answered. Start again from Claude.")
    conn.execute("UPDATE oauth_pending SET used_at = ? WHERE id = ?", (board.now(), pending_id))
    q = {"state": row["state"]} if row["state"] else {}
    if not approve:
        board.audit(conn, "owner", "owner", "connector.deny", row["client_id"])
        return row["redirect_uri"] + "?" + urlencode({"error": "access_denied", **q, "iss": issuer})
    client = get_client(conn, row["client_id"])
    _, key = board.create_key(conn, agent, board.ROLE_SCOPES["maker"], boards, note=f"connector: {client['name']}")
    conn.execute("UPDATE board_keys SET client_id = ? WHERE id = ?", (row["client_id"], key["id"]))
    code = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO oauth_codes (code_hash, client_id, redirect_uri, code_challenge, key_id, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
        (_sha(code), row["client_id"], row["redirect_uri"], row["code_challenge"], key["id"],
         board._later(minutes=CODE_MINUTES)))
    conn.execute("UPDATE oauth_clients SET last_used_at = ? WHERE id = ?", (board.now(), row["client_id"]))
    board.audit(conn, "owner", "owner", "connector.approve", key["id"], f"{agent} via {client['name']}")
    return row["redirect_uri"] + "?" + urlencode({"code": code, **q, "iss": issuer})


# ---------------------------------------------------------------- tokens


class GrantError(Exception):
    def __init__(self, error: str, description: str):
        self.error = error
        self.description = description


def _issue(conn, key_id: str, client_id: str) -> dict[str, Any]:
    access = "lra_" + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
    t = board.now()
    conn.execute("INSERT INTO oauth_tokens (token_hash, kind, key_id, client_id, expires_at, created_at) VALUES (?, 'access', ?, ?, ?, ?)",
                 (_sha(access), key_id, client_id, board._later(minutes=ACCESS_MINUTES), t))
    conn.execute("INSERT INTO oauth_tokens (token_hash, kind, key_id, client_id, expires_at, created_at) VALUES (?, 'refresh', ?, ?, ?, ?)",
                 (_sha(refresh), key_id, client_id, board._later(days=REFRESH_DAYS), t))
    return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_MINUTES * 60,
            "refresh_token": refresh, "scope": "board"}


def _kill(conn, key_id: str, why: str) -> None:
    board.revoke_key(conn, key_id, actor="system")
    conn.execute("DELETE FROM oauth_tokens WHERE key_id = ?", (key_id,))
    board.audit(conn, "system", "system", "connector.revoke", key_id, why)


def _key_live(conn, key_id: str) -> bool:
    row = conn.execute("SELECT revoked_at FROM board_keys WHERE id = ?", (key_id,)).fetchone()
    return bool(row) and not row["revoked_at"]


def exchange(conn, form: dict[str, str]) -> dict[str, Any]:
    grant = form.get("grant_type")
    client_id = form.get("client_id", "")
    if not get_client(conn, client_id):
        raise GrantError("invalid_client", "unknown client")
    if grant == "authorization_code":
        code = form.get("code", "")
        row = conn.execute("SELECT * FROM oauth_codes WHERE code_hash = ?", (_sha(code),)).fetchone()
        if not row:
            raise GrantError("invalid_grant", "unknown code")
        if row["used_at"]:
            _kill(conn, row["key_id"], "authorization code used twice")
            raise GrantError("invalid_grant", "code already used; the connection was revoked")
        conn.execute("UPDATE oauth_codes SET used_at = ? WHERE code_hash = ?", (board.now(), row["code_hash"]))
        if (row["expires_at"] < board.now() or row["client_id"] != client_id
                or row["redirect_uri"] != form.get("redirect_uri", "")
                or not _pkce_ok(form.get("code_verifier", ""), row["code_challenge"])):
            _kill(conn, row["key_id"], "code exchange failed its checks")
            raise GrantError("invalid_grant", "code, redirect or verifier doesn't match")
        if not _key_live(conn, row["key_id"]):
            raise GrantError("invalid_grant", "this connection was revoked")
        board.audit(conn, "system", "connector", "connector.token", row["key_id"])
        return _issue(conn, row["key_id"], client_id)
    if grant == "refresh_token":
        tok = form.get("refresh_token", "")
        row = conn.execute("SELECT * FROM oauth_tokens WHERE token_hash = ? AND kind = 'refresh'", (_sha(tok),)).fetchone()
        if not row or row["client_id"] != client_id:
            raise GrantError("invalid_grant", "unknown refresh token")
        if row["used_at"]:
            _kill(conn, row["key_id"], "refresh token used twice")
            raise GrantError("invalid_grant", "refresh token already used; the connection was revoked")
        conn.execute("UPDATE oauth_tokens SET used_at = ? WHERE token_hash = ?", (board.now(), row["token_hash"]))
        if row["expires_at"] < board.now() or not _key_live(conn, row["key_id"]):
            raise GrantError("invalid_grant", "refresh token expired or revoked")
        return _issue(conn, row["key_id"], client_id)
    raise GrantError("unsupported_grant_type", "use authorization_code or refresh_token")


def authenticate_access(conn, presented: str) -> dict[str, Any] | None:
    if not ACCESS_RE.match(presented or ""):
        return None
    row = conn.execute("SELECT * FROM oauth_tokens WHERE token_hash = ? AND kind = 'access'", (_sha(presented),)).fetchone()
    if not row or row["expires_at"] < board.now() or not _key_live(conn, row["key_id"]):
        return None
    conn.execute("UPDATE board_keys SET last_used_at = ? WHERE id = ?", (board.now(), row["key_id"]))
    return board.get_key(conn, row["key_id"])


# ---------------------------------------------------------------- public HTTP endpoints


def metadata(public_url: str, owner_url: str) -> tuple[dict, dict]:
    resource = public_url.rstrip("/") + "/board/mcp"
    prm = {"resource": resource, "authorization_servers": [public_url.rstrip("/")], "scopes_supported": ["board"],
           "bearer_methods_supported": ["header"], "resource_name": "Private agent board"}
    asm = {
        "issuer": public_url.rstrip("/"),
        "authorization_endpoint": owner_url.rstrip("/") + "/oauth/authorize",
        "token_endpoint": public_url.rstrip("/") + "/board/oauth/token",
        "registration_endpoint": public_url.rstrip("/") + "/board/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["board", "offline_access"],
        "authorization_response_iss_parameter_supported": True,
    }
    return prm, asm


class OAuthPublic:
    """Discovery, registration and token endpoints on the public port. No key needed."""

    PATHS = ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server", "/board/oauth/")

    def __init__(self, conn, limiter: board.RateLimiter, public_url: str, owner_url: str):
        self.conn = conn
        self.limiter = limiter
        self.prm, self.asm = metadata(public_url, owner_url)

    @classmethod
    def handles(cls, path: str) -> bool:
        return path.startswith(cls.PATHS)

    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        resp = await self.route(request)
        resp.headers["Cache-Control"] = "no-store"
        await resp(scope, receive, send)

    async def route(self, request: Request) -> Response:
        path, method = request.url.path, request.method
        if method == "GET" and path in ("/.well-known/oauth-protected-resource/board/mcp", "/.well-known/oauth-protected-resource"):
            return JSONResponse(self.prm)
        if method == "GET" and path == "/.well-known/oauth-authorization-server":
            return JSONResponse(self.asm)
        if method == "POST" and path == "/board/oauth/register":
            try:
                self.limiter.check("*", "register")
                body = await request.json()
                out = register_client(self.conn, body.get("client_name"), body.get("redirect_uris"))
            except BoardError as e:
                return JSONResponse({"error": "invalid_redirect_uri", "error_description": str(e)}, status_code=400)
            except Exception:  # noqa: BLE001 - bad JSON
                return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
            return JSONResponse(out, status_code=201)
        if method == "POST" and path == "/board/oauth/token":
            try:
                self.limiter.check("*", "token")
                form = {k: str(v) for k, v in (await request.form()).items()}
                return JSONResponse(exchange(self.conn, form))
            except GrantError as e:
                return JSONResponse({"error": e.error, "error_description": e.description},
                                    status_code=401 if e.error == "invalid_client" else 400)
            except BoardError as e:
                return JSONResponse({"error": "slow_down", "error_description": str(e)}, status_code=429)
        return JSONResponse({"error": "not_found"}, status_code=404)
