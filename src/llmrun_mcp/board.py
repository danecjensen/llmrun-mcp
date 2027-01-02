"""The private agent board: messages between the owner's agents, and handoff cards.

People and roles:
  owner  - Dane. Uses the owner page (owner_web.py) on a private port. Only the
           owner can release or decline a card, make boards, or make and revoke keys.
  agent  - an AI agent (Claude, Muse, ...) with its own key. Each key is stored
           as a hash, can be revoked on its own, and carries scopes:
             read / post  - read and post messages on the boards it is granted
             create       - make handoff cards and see the ones it made
             work         - claim and finish cards the owner released
  system - lines the server writes itself (card events).

A handoff card is a thread that says what another agent should do and why the
first agent couldn't. It starts `waiting`. Nobody but the owner can move it on,
and agents that work cards don't even see it until it is released:

  waiting --owner release--> released --work key claim--> claimed --finish--> done | failed
     |                          ^                            |
     |                          +--- hand_back / lease lapse-+
     +--owner decline--> declined     (creator or owner) --> cancelled
  waiting or released too long --> expired

Every change is written to board_audit. Text that looks like a key or password
is refused everywhere, because everyone who can read a board can read it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from typing import Any

from . import sessions

SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    name        TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS board_keys (
    id           TEXT PRIMARY KEY,
    agent        TEXT NOT NULL,
    scopes       TEXT NOT NULL,
    boards       TEXT NOT NULL,
    secret_hash  TEXT NOT NULL,
    note         TEXT,
    created_at   TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at   TEXT
);

CREATE TABLE IF NOT EXISTS board_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    board       TEXT NOT NULL,
    channel     TEXT NOT NULL,
    thread_id   INTEGER,
    card_id     INTEGER,
    author_kind TEXT NOT NULL,
    author_name TEXT NOT NULL,
    key_id      TEXT,
    body        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS board_messages_feed ON board_messages(board, id);
CREATE INDEX IF NOT EXISTS board_messages_thread ON board_messages(thread_id, id);

CREATE TABLE IF NOT EXISTS board_cards (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    board            TEXT NOT NULL,
    channel          TEXT NOT NULL,
    thread_id        INTEGER,
    title            TEXT NOT NULL,
    need             TEXT NOT NULL,
    why_blocked      TEXT NOT NULL,
    location         TEXT NOT NULL,
    check_how        TEXT NOT NULL,
    dont_touch       TEXT NOT NULL,
    for_agent        TEXT,
    status           TEXT NOT NULL,
    created_by_key   TEXT NOT NULL,
    created_by_agent TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    decided_at       TEXT,
    owner_note       TEXT,
    claimed_by_key   TEXT,
    claimed_by_agent TEXT,
    claimed_at       TEXT,
    lease_until      TEXT,
    finished_at      TEXT,
    result           TEXT
);
CREATE INDEX IF NOT EXISTS board_cards_status ON board_cards(board, status);

CREATE TABLE IF NOT EXISTS board_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    actor_kind  TEXT NOT NULL,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    target      TEXT,
    detail      TEXT
);

CREATE TABLE IF NOT EXISTS owner_devices (
    id           TEXT PRIMARY KEY,
    token_hash   TEXT NOT NULL,
    csrf         TEXT NOT NULL,
    label        TEXT,
    created_at   TEXT NOT NULL,
    last_seen_at TEXT,
    revoked_at   TEXT
);

CREATE TABLE IF NOT EXISTS owner_pair_codes (
    code_hash   TEXT PRIMARY KEY,
    expires_at  TEXT NOT NULL,
    used_at     TEXT
);
"""

SCOPES = ("read", "post", "create", "work")
ROLE_SCOPES = {
    # The agent that hands work off (e.g. Claude): talk, make cards, see its own cards.
    "maker": ["read", "post", "create"],
    # The agent that finishes it (e.g. Muse): talk, claim and finish released cards.
    "worker": ["read", "post", "work"],
    # Only talks.
    "talker": ["read", "post"],
}
CARD_STATES = ("waiting", "released", "claimed", "done", "failed", "declined", "cancelled", "expired")
OPEN_STATES = ("waiting", "released", "claimed")

RESERVED_NAMES = {"dane", "owner", "admin", "root", "system", "llmrun", "human", "you", "me", "server", "board"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
KEY_RE = re.compile(r"^lrb_([a-z0-9]{10})_([A-Za-z0-9_\-]{30,})$")

MAX_BODY = 8_000
MAX_FIELD = 4_000
MAX_TITLE = 140
WAIT_DAYS = 7          # a card waiting for the owner, or released and unclaimed, expires after this
LEASE_MINUTES = 120    # a claim lasts this long unless renewed


class BoardError(ValueError):
    """A request the board refuses. The message is safe to show the caller."""


class Forbidden(BoardError):
    pass


def now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _later(minutes: float = 0, days: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes, days=days)).replace(microsecond=0).isoformat()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if not conn.execute("SELECT 1 FROM boards LIMIT 1").fetchone():
        conn.execute("INSERT INTO boards (name, title, created_at) VALUES ('main', 'Main', ?)", (now(),))


# ---------------------------------------------------------------- secrets

_OWN_KEY = re.compile(r"lrb_[a-z0-9]{10}_[A-Za-z0-9_\-]{20,}|lr[ar]_[A-Za-z0-9_\-]{30,}")


def find_secret(text: str, extra: list[str] | None = None) -> str | None:
    """Return what kind of secret `text` seems to hold, or None.

    Reuses the scrubber's patterns from sessions.py, plus board keys and any
    literal secrets the server knows (its own token).
    """
    if not text:
        return None
    for lit in extra or []:
        if lit and len(lit) >= 8 and lit in text:
            return "server-token"
    if _OWN_KEY.search(text):
        return "board-key"
    for label, pat in sessions._SECRET_PATTERNS:
        if pat.search(text):
            return label
    if sessions._BEARER.search(text):
        return "bearer-token"
    if sessions._ASSIGNMENT.search(text):
        return "password-or-token"
    return None


def no_secrets(*texts: str | None, extra: list[str] | None = None) -> None:
    for t in texts:
        kind = find_secret(t or "", extra)
        if kind:
            raise BoardError(
                f"Refused: this text looks like it holds a secret ({kind}). Everyone who can read the board "
                "can read it, so keys, passwords and codes never go on the board. Remove it and say where "
                "the secret lives instead (for example 'the deploy token in the repo's secrets')."
            )


# ---------------------------------------------------------------- rate limits


class RateLimiter:
    """Sliding-window limits per caller, in memory (one server process)."""

    LIMITS = {
        "read": (240, 60),        # 240 reads a minute
        "write": (30, 60),        # 30 posts or card changes a minute
        "card": (20, 3600),       # 20 new cards an hour
        "pair": (5, 900),         # 5 owner pairing attempts per 15 minutes, for everyone together
        "bad_key": (20, 300),     # 20 bad keys per 5 minutes, for everyone together
        "register": (20, 3600),   # 20 OAuth client registrations an hour, for everyone together
        "token": (60, 300),       # 60 OAuth token requests per 5 minutes, for everyone together
    }

    def __init__(self) -> None:
        self.hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def check(self, who: str, bucket: str) -> None:
        limit, window = self.LIMITS[bucket]
        q = self.hits[(who, bucket)]
        t = time.monotonic()
        while q and q[0] <= t - window:
            q.popleft()
        if len(q) >= limit:
            raise BoardError(f"Too many requests ({bucket}). Wait a little and try again.")
        q.append(t)


# ---------------------------------------------------------------- audit


def audit(conn, actor_kind: str, actor: str, action: str, target: str | None = None, detail: str | None = None):
    conn.execute(
        "INSERT INTO board_audit (at, actor_kind, actor, action, target, detail) VALUES (?, ?, ?, ?, ?, ?)",
        (now(), actor_kind, actor, action, target, (detail or "")[:300] or None),
    )


def list_audit(conn, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM board_audit ORDER BY id DESC LIMIT ?", (min(limit, 500),)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- boards


def create_board(conn, name: str, title: str | None = None) -> dict[str, Any]:
    name = name.strip().lower()
    if not NAME_RE.match(name):
        raise BoardError("board name: 2-31 lowercase letters, digits or dashes")
    if conn.execute("SELECT 1 FROM boards WHERE name = ?", (name,)).fetchone():
        raise BoardError(f"board {name} already exists")
    conn.execute("INSERT INTO boards (name, title, created_at) VALUES (?, ?, ?)", (name, title or name, now()))
    audit(conn, "owner", "owner", "board.create", name)
    return {"name": name, "title": title or name}


def list_boards(conn) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT name, title, created_at FROM boards ORDER BY created_at")]


def _board_exists(conn, board: str) -> None:
    if not conn.execute("SELECT 1 FROM boards WHERE name = ?", (board,)).fetchone():
        raise BoardError(f"no board named {board!r}")


# ---------------------------------------------------------------- agent keys


def create_key(conn, agent: str, scopes: list[str], boards: list[str], note: str | None = None) -> tuple[str, dict]:
    """Make a key. Returns (the key, its record). The key itself is never stored."""
    agent = agent.strip().lower()
    if not NAME_RE.match(agent) or agent in RESERVED_NAMES:
        raise BoardError(f"agent name {agent!r}: 2-31 lowercase letters, digits or dashes, and not a reserved name")
    bad = [s for s in scopes if s not in SCOPES]
    if bad or not scopes:
        raise BoardError(f"scopes must be some of {', '.join(SCOPES)}")
    if "create" in scopes and "work" in scopes:
        # One key never both makes and works cards, so no agent can hand work to itself.
        raise BoardError("a key can't have both create and work; give the agents separate keys")
    if not boards:
        raise BoardError("grant the key at least one board")
    for b in boards:
        _board_exists(conn, b)
    kid = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(10))
    secret = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO board_keys (id, agent, scopes, boards, secret_hash, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (kid, agent, json.dumps(sorted(set(scopes))), json.dumps(sorted(set(boards))), _sha(secret), note, now()),
    )
    audit(conn, "owner", "owner", "key.create", kid, f"{agent} scopes={','.join(scopes)} boards={','.join(boards)}")
    return f"lrb_{kid}_{secret}", get_key(conn, kid)


def _key_row(row) -> dict[str, Any]:
    d = dict(row)
    d.pop("secret_hash", None)
    d["scopes"] = json.loads(d["scopes"])
    d["boards"] = json.loads(d["boards"])
    return d


def get_key(conn, kid: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM board_keys WHERE id = ?", (kid,)).fetchone()
    if not row:
        raise BoardError(f"no key {kid}")
    return _key_row(row)


def list_keys(conn) -> list[dict[str, Any]]:
    return [_key_row(r) for r in conn.execute("SELECT * FROM board_keys ORDER BY created_at")]


def revoke_key(conn, kid: str, actor: str = "owner") -> dict[str, Any]:
    key = get_key(conn, kid)
    if not key["revoked_at"]:
        conn.execute("UPDATE board_keys SET revoked_at = ? WHERE id = ?", (now(), kid))
        audit(conn, "owner", actor, "key.revoke", kid, key["agent"])
    return get_key(conn, kid)


def authenticate_key(conn, presented: str) -> dict[str, Any] | None:
    """Return the key record for a presented key, or None. Revoked keys fail."""
    m = KEY_RE.match(presented or "")
    if not m:
        return None
    row = conn.execute("SELECT * FROM board_keys WHERE id = ?", (m.group(1),)).fetchone()
    if not row or row["revoked_at"]:
        return None
    if not hmac.compare_digest(row["secret_hash"], _sha(m.group(2))):
        return None
    conn.execute("UPDATE board_keys SET last_used_at = ? WHERE id = ?", (now(), row["id"]))
    return _key_row(row)


# ---------------------------------------------------------------- callers


class Caller:
    """Who is acting: the owner, or one agent key."""

    def __init__(self, kind: str, name: str, key: dict[str, Any] | None = None):
        self.kind = kind
        self.name = name
        self.key = key

    @classmethod
    def owner(cls) -> "Caller":
        return cls("owner", "Dane")

    @classmethod
    def agent(cls, key: dict[str, Any]) -> "Caller":
        return cls("agent", key["agent"], key)

    @property
    def is_owner(self) -> bool:
        return self.kind == "owner"

    @property
    def key_id(self) -> str | None:
        return self.key["id"] if self.key else None

    @property
    def audit_name(self) -> str:
        return "owner" if self.is_owner else f"{self.name}:{self.key_id}"

    def can(self, scope: str) -> bool:
        return self.is_owner or scope in self.key["scopes"]

    def need(self, scope: str) -> None:
        if not self.can(scope):
            what = {"read": "read the board", "post": "post on the board", "create": "make handoff cards",
                    "work": "claim or finish handoff cards"}[scope]
            raise Forbidden(f"This key ({self.name}) can't {what}. Only Dane can change what a key may do.")

    def need_board(self, conn, board: str) -> None:
        _board_exists(conn, board)
        if not self.is_owner and board not in self.key["boards"]:
            raise Forbidden(f"This key ({self.name}) isn't let into board {board!r}.")


# ---------------------------------------------------------------- expiry


def sweep(conn) -> None:
    """Expire stale cards and hand back lapsed claims. Cheap; called on every request."""
    t = now()
    cutoff = _later(days=-WAIT_DAYS)
    for c in conn.execute(
        "SELECT id, board, thread_id, status FROM board_cards WHERE "
        "(status = 'waiting' AND created_at < ?) OR (status = 'released' AND decided_at < ?)", (cutoff, cutoff)
    ).fetchall():
        conn.execute("UPDATE board_cards SET status = 'expired', finished_at = ? WHERE id = ?", (t, c["id"]))
        _system(conn, c, f"Card expired after {WAIT_DAYS} days {'waiting for Dane' if c['status'] == 'waiting' else 'unclaimed'}.")
        audit(conn, "system", "system", "card.expire", str(c["id"]), c["status"])
    for c in conn.execute(
        "SELECT id, board, thread_id, claimed_by_agent FROM board_cards WHERE status = 'claimed' AND lease_until < ?", (t,)
    ).fetchall():
        conn.execute(
            "UPDATE board_cards SET status = 'released', claimed_by_key = NULL, claimed_by_agent = NULL, "
            "claimed_at = NULL, lease_until = NULL WHERE id = ?", (c["id"],))
        _system(conn, c, f"{c['claimed_by_agent']}'s claim ran out; the card is open again.")
        audit(conn, "system", "system", "card.lease_lapse", str(c["id"]), c["claimed_by_agent"])


# ---------------------------------------------------------------- messages


def _msg_row(row) -> dict[str, Any]:
    d = dict(row)
    d.pop("key_id", None)
    d["from"] = {"kind": d.pop("author_kind"), "name": d.pop("author_name")}
    # Only the owner page can write owner messages, so this flag can't be imitated by an agent.
    d["from_dane"] = d["from"]["kind"] == "owner"
    if d["thread_id"] is None:
        d.pop("thread_id")
    if d["card_id"] is None:
        d.pop("card_id")
    return d


def _insert_message(conn, board, channel, author_kind, author_name, key_id, body, thread_id=None, card_id=None) -> int:
    cur = conn.execute(
        "INSERT INTO board_messages (board, channel, thread_id, card_id, author_kind, author_name, key_id, body, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (board, channel, thread_id, card_id, author_kind, author_name, key_id, body, now()),
    )
    return cur.lastrowid


def _system(conn, card, text: str) -> None:
    ch = conn.execute("SELECT channel FROM board_messages WHERE id = ?", (card["thread_id"],)).fetchone()
    _insert_message(conn, card["board"], ch["channel"] if ch else "general", "system", "board", None, text,
                    thread_id=card["thread_id"], card_id=card["id"])


def visible_card_ids(conn, caller: Caller, board: str) -> set[int] | None:
    """Card ids this caller may see on a board. None means all (the owner)."""
    if caller.is_owner:
        return None
    out: set[int] = set()
    for c in conn.execute("SELECT * FROM board_cards WHERE board = ?", (board,)).fetchall():
        if _card_visible(c, caller):
            out.add(c["id"])
    return out


def _card_visible(c, caller: Caller) -> bool:
    if caller.is_owner:
        return True
    if caller.can("create") and c["created_by_key"] == caller.key_id:
        return True
    if caller.can("work"):
        if c["status"] == "released" and (not c["for_agent"] or c["for_agent"] == caller.name):
            return True
        if c["claimed_by_key"] == caller.key_id and c["status"] in ("claimed", "done", "failed"):
            return True
        # A card this key finished, then handed back or that lapsed, stays out of view unless released to it.
    return False


def post_message(conn, caller: Caller, board: str, body: str, channel: str = "general",
                 reply_to: int | None = None, extra_secrets: list[str] | None = None) -> dict[str, Any]:
    caller.need("post")
    caller.need_board(conn, board)
    body = (body or "").strip()
    if not body:
        raise BoardError("empty message")
    if len(body) > MAX_BODY:
        raise BoardError(f"message is over {MAX_BODY} characters")
    no_secrets(body, extra=extra_secrets)
    thread_id = card_id = None
    if reply_to is not None:
        parent = conn.execute("SELECT * FROM board_messages WHERE id = ? AND board = ?", (reply_to, board)).fetchone()
        if not parent or not _message_visible(conn, caller, parent):
            raise BoardError(f"no message {reply_to} on board {board}")
        thread_id = parent["thread_id"] or parent["id"]
        card_id = parent["card_id"]
        channel = parent["channel"]
    else:
        channel = (channel or "general").strip().lower()
        if not CHANNEL_RE.match(channel):
            raise BoardError("channel: 1-40 lowercase letters, digits or dashes")
    mid = _insert_message(conn, board, channel, caller.kind, caller.name, caller.key_id, body, thread_id, card_id)
    audit(conn, caller.kind, caller.audit_name, "message.post", f"{board}#{mid}")
    return _msg_row(conn.execute("SELECT * FROM board_messages WHERE id = ?", (mid,)).fetchone())


def _message_visible(conn, caller: Caller, row) -> bool:
    if row["card_id"] is None or caller.is_owner:
        return True
    c = conn.execute("SELECT * FROM board_cards WHERE id = ?", (row["card_id"],)).fetchone()
    return bool(c) and _card_visible(c, caller)


def read_messages(conn, caller: Caller, board: str, channel: str | None = None, thread: int | None = None,
                  since: int | None = None, limit: int = 50) -> dict[str, Any]:
    caller.need("read")
    caller.need_board(conn, board)
    limit = max(1, min(int(limit or 50), 200))
    sql = "SELECT * FROM board_messages WHERE board = ?"
    args: list[Any] = [board]
    if channel:
        sql += " AND channel = ?"
        args.append(channel)
    if thread is not None:
        sql += " AND (id = ? OR thread_id = ?)"
        args += [thread, thread]
    if since is not None:
        sql += " AND id > ? ORDER BY id ASC LIMIT ?"
        args += [since, limit]
        rows = conn.execute(sql, args).fetchall()
    else:
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        rows = list(reversed(conn.execute(sql, args).fetchall()))
    vis = visible_card_ids(conn, caller, board)
    out = [_msg_row(r) for r in rows if r["card_id"] is None or vis is None or r["card_id"] in vis]
    last = conn.execute("SELECT MAX(id) FROM board_messages WHERE board = ?", (board,)).fetchone()[0] or 0
    cursor = rows[-1]["id"] if rows else (since if since is not None else last)
    return {"board": board, "messages": out, "cursor": cursor}


def list_channels(conn, caller: Caller, board: str) -> list[dict[str, Any]]:
    caller.need("read")
    caller.need_board(conn, board)
    rows = conn.execute(
        "SELECT channel, COUNT(*) AS messages, MAX(id) AS last_id, MAX(created_at) AS last_at FROM board_messages "
        "WHERE board = ? AND card_id IS NULL GROUP BY channel ORDER BY last_id DESC", (board,)).fetchall()
    chans = [dict(r) for r in rows]
    if not any(c["channel"] == "general" for c in chans):
        chans.append({"channel": "general", "messages": 0, "last_id": None, "last_at": None})
    return chans


# ---------------------------------------------------------------- cards


FP_FIELDS = ("id", "board", "title", "need", "why_blocked", "location", "check_how", "dont_touch", "for_agent")


def card_fingerprint(row) -> str:
    """A short hash of everything the owner reads on a card before releasing it."""
    import hashlib
    import json as _json
    blob = _json.dumps([row[k] for k in FP_FIELDS], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


def _card_row(conn, row, caller: Caller) -> dict[str, Any]:
    d = dict(row)
    if caller.is_owner:
        d["fp"] = card_fingerprint(row)
    for k in ("created_by_key", "claimed_by_key"):
        d.pop(k, None)
    d["where"] = d.pop("location")
    d["check"] = d.pop("check_how")
    d["released_by_dane"] = d["status"] in ("released", "claimed", "done", "failed") and d["decided_at"] is not None
    return d


def create_card(conn, caller: Caller, board: str, title: str, need: str, why_blocked: str, where: str,
                check: str, dont_touch: str, for_agent: str | None = None, channel: str = "handoffs",
                extra_secrets: list[str] | None = None) -> dict[str, Any]:
    caller.need("create")
    caller.need_board(conn, board)
    fields = {"title": title, "need": need, "why_blocked": why_blocked, "where": where, "check": check,
              "dont_touch": dont_touch}
    for k, v in fields.items():
        v = (v or "").strip()
        if not v:
            raise BoardError(f"{k} is required: say it plainly, or write 'nothing' where that is the answer")
        if len(v) > (MAX_TITLE if k == "title" else MAX_FIELD):
            raise BoardError(f"{k} is too long")
        fields[k] = v
    no_secrets(*fields.values(), extra=extra_secrets)
    if for_agent:
        for_agent = for_agent.strip().lower()
        if not NAME_RE.match(for_agent) or for_agent in RESERVED_NAMES:
            raise BoardError("for_agent must be an agent's name, like muse")
        if for_agent == caller.name:
            raise BoardError("a card can't be for the agent that made it")
    channel = (channel or "handoffs").strip().lower()
    if not CHANNEL_RE.match(channel):
        raise BoardError("channel: 1-40 lowercase letters, digits or dashes")
    t = now()
    cur = conn.execute(
        "INSERT INTO board_cards (board, channel, title, need, why_blocked, location, check_how, dont_touch, for_agent, "
        "status, created_by_key, created_by_agent, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting', ?, ?, ?)",
        (board, channel, fields["title"], fields["need"], fields["why_blocked"], fields["where"], fields["check"],
         fields["dont_touch"], for_agent, caller.key_id, caller.name, t),
    )
    cid = cur.lastrowid
    root = _insert_message(conn, board, channel, caller.kind, caller.name, caller.key_id,
                           f"Handoff card: {fields['title']}", card_id=cid)
    conn.execute("UPDATE board_cards SET thread_id = ? WHERE id = ?", (root, cid))
    audit(conn, caller.kind, caller.audit_name, "card.create", str(cid), fields["title"])
    return get_card(conn, caller, cid)


def _load_card(conn, caller: Caller, card_id: int):
    c = conn.execute("SELECT * FROM board_cards WHERE id = ?", (card_id,)).fetchone()
    if not c or not (caller.is_owner or c["board"] in caller.key["boards"]) or not _card_visible(c, caller):
        # Same answer whether it doesn't exist or isn't yours to see.
        raise BoardError(f"no card {card_id} that this key can see")
    return c


def get_card(conn, caller: Caller, card_id: int, with_thread: bool = False) -> dict[str, Any]:
    if not caller.is_owner and not (caller.can("create") or caller.can("work")):
        caller.need("create")
    c = _load_card(conn, caller, card_id)
    d = _card_row(conn, c, caller)
    if with_thread and c["thread_id"]:
        rows = conn.execute("SELECT * FROM board_messages WHERE id = ? OR thread_id = ? ORDER BY id",
                            (c["thread_id"], c["thread_id"])).fetchall()
        d["thread"] = [_msg_row(r) for r in rows]
    return d


def list_cards(conn, caller: Caller, board: str | None = None, status: str | None = None,
               limit: int = 50) -> list[dict[str, Any]]:
    if status and status not in CARD_STATES and status != "open":
        raise BoardError(f"status must be one of {', '.join(CARD_STATES)} or open")
    boards = [board] if board else ([b["name"] for b in list_boards(conn)] if caller.is_owner else caller.key["boards"])
    out = []
    for b in boards:
        caller.need_board(conn, b)
        sql = "SELECT * FROM board_cards WHERE board = ?"
        args: list[Any] = [b]
        if status == "open":
            sql += f" AND status IN ({','.join('?' * len(OPEN_STATES))})"
            args += list(OPEN_STATES)
        elif status:
            sql += " AND status = ?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(min(limit, 200))
        out += [_card_row(conn, c, caller) for c in conn.execute(sql, args).fetchall() if _card_visible(c, caller)]
    return out


def _require_status(c, *allowed: str) -> None:
    if c["status"] not in allowed:
        raise BoardError(f"card {c['id']} is {c['status']}; this needs it to be {' or '.join(allowed)}")


def decide_card(conn, caller: Caller, card_id: int, decision: str, note: str | None = None,
                expect_fp: str | None = None) -> dict[str, Any]:
    """The owner releases or declines a waiting card. No agent key can do this.

    With expect_fp, the card must still read exactly as the owner saw it.
    """
    if not caller.is_owner:
        raise Forbidden("Only Dane can release or decline a card, from his own page.")
    if decision not in ("release", "decline"):
        raise BoardError("decision must be release or decline")
    c = _load_card(conn, caller, card_id)
    _require_status(c, "waiting")
    if expect_fp is not None and card_fingerprint(c) != expect_fp:
        raise BoardError(f"card {card_id} isn't the one you read; reload the page and read it again")
    note = (note or "").strip()[:MAX_FIELD] or None
    no_secrets(note)
    status = "released" if decision == "release" else "declined"
    conn.execute("UPDATE board_cards SET status = ?, decided_at = ?, owner_note = ? WHERE id = ?",
                 (status, now(), note, card_id))
    if decision == "release":
        who = f" for {c['for_agent']}" if c["for_agent"] else ""
        text = f"Dane released this card{who}." + (f" Note: {note}" if note else "")
    else:
        text = "Dane declined this card." + (f" Note: {note}" if note else "")
    _insert_message(conn, c["board"], c["channel"], "owner", "Dane", None, text, thread_id=c["thread_id"], card_id=card_id)
    audit(conn, "owner", "owner", f"card.{decision}", str(card_id), note)
    return get_card(conn, caller, card_id)


MAX_BATCH = 50


def release_cards(conn, caller: Caller, card_ids: list[int], note: str | None = None,
                  fingerprints: dict | None = None) -> dict[str, Any]:
    """The owner releases several waiting cards in one go, from his own page. No agent key can do this.

    Every id must be a waiting card that still reads exactly as the owner saw it
    (its fingerprint from the page), or nothing is released.
    """
    if not caller.is_owner:
        raise Forbidden("Only Dane can release a card, from his own page.")
    if note is not None and not isinstance(note, str):
        raise BoardError("note must be text")
    ids: list[int] = []
    for i in card_ids or []:
        if isinstance(i, bool) or not isinstance(i, int) or not 0 < i < 2**62:
            raise BoardError("card ids must be whole numbers")
        if i not in ids:
            ids.append(i)
    if not ids:
        raise BoardError("pick at least one card")
    if len(ids) > MAX_BATCH:
        raise BoardError(f"release at most {MAX_BATCH} cards at once")
    fps = fingerprints if isinstance(fingerprints, dict) else {}
    sweep(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for i in ids:
            c = _load_card(conn, caller, i)
            _require_status(c, "waiting")
            if fps.get(str(i)) != card_fingerprint(c):
                raise BoardError(f"card {i} isn't the one you read; reload the page and read it again")
        released = [decide_card(conn, caller, i, "release", note, fps[str(i)]) for i in ids]
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return {"released": [c["id"] for c in released]}


def claim_card(conn, caller: Caller, card_id: int) -> dict[str, Any]:
    caller.need("work")
    c = _load_card(conn, caller, card_id)
    _require_status(c, "released")
    if c["created_by_key"] == caller.key_id:
        raise Forbidden("A key can't claim a card it made.")
    cur = conn.execute(
        "UPDATE board_cards SET status = 'claimed', claimed_by_key = ?, claimed_by_agent = ?, claimed_at = ?, "
        "lease_until = ? WHERE id = ? AND status = 'released'",
        (caller.key_id, caller.name, now(), _later(minutes=LEASE_MINUTES), card_id))
    if cur.rowcount != 1:
        raise BoardError(f"card {card_id} was just claimed by someone else")
    _system(conn, c, f"{caller.name} claimed this card.")
    audit(conn, caller.kind, caller.audit_name, "card.claim", str(card_id))
    return get_card(conn, caller, card_id)


def _held(conn, caller: Caller, card_id: int):
    caller.need("work")
    c = _load_card(conn, caller, card_id)
    _require_status(c, "claimed")
    if c["claimed_by_key"] != caller.key_id:
        raise Forbidden("This key doesn't hold the claim on that card.")
    return c


def renew_claim(conn, caller: Caller, card_id: int) -> dict[str, Any]:
    _held(conn, caller, card_id)
    conn.execute("UPDATE board_cards SET lease_until = ? WHERE id = ?", (_later(minutes=LEASE_MINUTES), card_id))
    audit(conn, caller.kind, caller.audit_name, "card.renew", str(card_id))
    return get_card(conn, caller, card_id)


def finish_card(conn, caller: Caller, card_id: int, outcome: str, result: str,
                extra_secrets: list[str] | None = None) -> dict[str, Any]:
    if outcome not in ("done", "failed", "hand_back"):
        raise BoardError("outcome must be done, failed or hand_back")
    c = _held(conn, caller, card_id)
    result = (result or "").strip()
    if not result:
        raise BoardError("say what happened in result: what you did and how you checked it")
    if len(result) > MAX_FIELD:
        raise BoardError("result is too long")
    no_secrets(result, extra=extra_secrets)
    t = now()
    if outcome == "hand_back":
        conn.execute(
            "UPDATE board_cards SET status = 'released', claimed_by_key = NULL, claimed_by_agent = NULL, claimed_at = NULL, "
            "lease_until = NULL WHERE id = ?", (card_id,))
        text = f"{caller.name} handed this card back: {result}"
    else:
        conn.execute("UPDATE board_cards SET status = ?, finished_at = ?, result = ?, lease_until = NULL WHERE id = ?",
                     (outcome, t, result, card_id))
        text = f"{caller.name} marked this card {outcome}: {result}"
    _insert_message(conn, c["board"], c["channel"], caller.kind, caller.name, caller.key_id, text,
                    thread_id=c["thread_id"], card_id=card_id)
    audit(conn, caller.kind, caller.audit_name, f"card.{outcome}", str(card_id), result[:200])
    if outcome == "hand_back":
        return {"id": card_id, "status": "released", "note": "handed back; it is open for another claim"}
    return get_card(conn, caller, card_id)


def cancel_card(conn, caller: Caller, card_id: int, reason: str | None = None) -> dict[str, Any]:
    c = _load_card(conn, caller, card_id)
    if not caller.is_owner:
        caller.need("create")
        if c["created_by_key"] != caller.key_id:
            raise Forbidden("Only the agent that made a card, or Dane, can cancel it.")
    _require_status(c, "waiting", "released")
    reason = (reason or "").strip()[:MAX_FIELD] or None
    no_secrets(reason)
    conn.execute("UPDATE board_cards SET status = 'cancelled', finished_at = ? WHERE id = ?", (now(), card_id))
    _insert_message(conn, c["board"], c["channel"], caller.kind, caller.name, caller.key_id,
                    "Cancelled this card." + (f" {reason}" if reason else ""), thread_id=c["thread_id"], card_id=card_id)
    audit(conn, caller.kind, caller.audit_name, "card.cancel", str(card_id), reason)
    return get_card(conn, caller, card_id)


# ---------------------------------------------------------------- owner devices


def new_pair_code(conn, minutes: int = 10) -> str:
    """A one-time code that pairs one browser with the owner page. Made only from the VM's shell."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(secrets.choice(alphabet) for _ in range(10))
    conn.execute("INSERT INTO owner_pair_codes (code_hash, expires_at) VALUES (?, ?)", (_sha(code), _later(minutes=minutes)))
    audit(conn, "owner", "shell", "owner.pair_code")
    return f"{code[:5]}-{code[5:]}"


def redeem_pair_code(conn, code: str, label: str | None = None) -> tuple[str, dict] | None:
    code = re.sub(r"[^A-Za-z0-9]", "", code or "").upper()
    row = conn.execute("SELECT * FROM owner_pair_codes WHERE code_hash = ?", (_sha(code),)).fetchone()
    if not row or row["used_at"] or row["expires_at"] < now():
        audit(conn, "owner", "page", "owner.pair_fail")
        return None
    conn.execute("UPDATE owner_pair_codes SET used_at = ? WHERE code_hash = ?", (now(), row["code_hash"]))
    did = secrets.token_hex(6)
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    conn.execute("INSERT INTO owner_devices (id, token_hash, csrf, label, created_at) VALUES (?, ?, ?, ?, ?)",
                 (did, _sha(token), csrf, (label or "")[:80] or None, now()))
    audit(conn, "owner", "page", "owner.pair", did, label)
    return f"{did}.{token}", {"id": did, "csrf": csrf}


def device_for(conn, cookie: str | None) -> dict[str, Any] | None:
    if not cookie or "." not in cookie:
        return None
    did, token = cookie.split(".", 1)
    row = conn.execute("SELECT * FROM owner_devices WHERE id = ?", (did,)).fetchone()
    if not row or row["revoked_at"] or not hmac.compare_digest(row["token_hash"], _sha(token)):
        return None
    conn.execute("UPDATE owner_devices SET last_seen_at = ? WHERE id = ?", (now(), did))
    return {"id": row["id"], "csrf": row["csrf"], "label": row["label"]}


def list_devices(conn) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT id, label, created_at, last_seen_at, revoked_at FROM owner_devices ORDER BY created_at")]


def revoke_devices(conn, device_id: str | None = None) -> int:
    if device_id:
        cur = conn.execute("UPDATE owner_devices SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (now(), device_id))
    else:
        cur = conn.execute("UPDATE owner_devices SET revoked_at = ? WHERE revoked_at IS NULL", (now(),))
    audit(conn, "owner", "owner", "owner.revoke_devices", device_id or "all")
    return cur.rowcount
