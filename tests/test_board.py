"""The private board: messages, handoff cards, agent keys, and the owner page.

Most tests try what each key should NOT be able to do.
"""

import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from llmrun_mcp import board, db
from llmrun_mcp.board import BoardError, Caller, Forbidden

CARD = dict(title="Deploy the docs site", need="Run the deploy script on main.",
            why_blocked="I have no deploy access.", where="example/docs, branch main",
            check="The home page shows the new footer.", dont_touch="DNS and billing settings.")


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    board.init(c)
    return c


def keys(conn):
    _, maker = board.create_key(conn, "claude", board.ROLE_SCOPES["maker"], ["main"])
    _, worker = board.create_key(conn, "muse", board.ROLE_SCOPES["worker"], ["main"])
    _, other = board.create_key(conn, "grok", board.ROLE_SCOPES["worker"], ["main"])
    return Caller.agent(maker), Caller.agent(worker), Caller.agent(other)


def test_card_lifecycle_and_who_sees_what(conn):
    claude, muse, grok = keys(conn)
    owner = Caller.owner()
    card = board.create_card(conn, claude, "main", **CARD, for_agent="muse")
    assert card["status"] == "waiting" and card["released_by_dane"] is False

    # Waiting cards are invisible to workers, in lists, by id, and in the feed.
    assert board.list_cards(conn, muse) == []
    with pytest.raises(BoardError):
        board.get_card(conn, muse, card["id"])
    feed = board.read_messages(conn, muse, "main")["messages"]
    assert not any(m.get("card_id") == card["id"] for m in feed)
    with pytest.raises(BoardError):
        board.claim_card(conn, muse, card["id"])

    # Nobody but the owner can release.
    for who in (claude, muse):
        with pytest.raises(Forbidden):
            board.decide_card(conn, who, card["id"], "release")
    released = board.decide_card(conn, owner, card["id"], "release", "Go ahead, main only.")
    assert released["status"] == "released" and released["released_by_dane"]

    # Released to muse: grok can't see or claim it; claude (the maker) can't claim.
    assert board.list_cards(conn, grok) == []
    with pytest.raises(BoardError):
        board.claim_card(conn, grok, card["id"])
    with pytest.raises(Forbidden):
        board.claim_card(conn, claude, card["id"])
    assert [c["id"] for c in board.list_cards(conn, muse)] == [card["id"]]

    claimed = board.claim_card(conn, muse, card["id"])
    assert claimed["status"] == "claimed" and claimed["claimed_by_agent"] == "muse"
    with pytest.raises(BoardError):
        board.claim_card(conn, muse, card["id"])  # already claimed
    with pytest.raises(Forbidden):
        board.cancel_card(conn, muse, card["id"])
    done = board.finish_card(conn, muse, card["id"], "done", "Deployed; footer shows on the home page.")
    assert done["status"] == "done"

    # The maker sees the result and the whole thread, with Dane's release marked as his.
    full = board.get_card(conn, claude, card["id"], with_thread=True)
    assert full["result"].startswith("Deployed")
    dane_lines = [m for m in full["thread"] if m["from_dane"]]
    assert len(dane_lines) == 1 and "released" in dane_lines[0]["body"]

    actions = [a["action"] for a in reversed(board.list_audit(conn))]
    for a in ("card.create", "card.release", "card.claim", "card.done"):
        assert a in actions


def test_scopes_and_boards(conn):
    claude, muse, _ = keys(conn)
    with pytest.raises(Forbidden):
        board.create_card(conn, muse, "main", **CARD)  # workers can't make cards
    with pytest.raises(BoardError):
        board.create_key(conn, "both", ["read", "create", "work"], ["main"])  # nobody makes and works cards
    for reserved in ("dane", "owner", "admin", "system"):
        with pytest.raises(BoardError):
            board.create_key(conn, reserved, ["read"], ["main"])
    board.create_board(conn, "secret-stuff")
    with pytest.raises(Forbidden):
        board.read_messages(conn, claude, "secret-stuff")
    with pytest.raises(Forbidden):
        board.post_message(conn, claude, "secret-stuff", "hi")
    _, talker = board.create_key(conn, "lurker", ["read"], ["main"])
    with pytest.raises(Forbidden):
        board.post_message(conn, Caller.agent(talker), "main", "hi")


def test_agents_talk_and_dane_is_marked(conn):
    claude, muse, _ = keys(conn)
    first = board.post_message(conn, claude, "main", "Muse, can you look at the KB repo?", "dev")
    cursor = board.read_messages(conn, muse, "main")["cursor"]
    board.post_message(conn, muse, "main", "On it.", reply_to=first["id"])
    board.post_message(conn, Caller.owner(), "main", "Thanks both.", "dev")
    new = board.read_messages(conn, claude, "main", since=cursor)["messages"]
    assert [m["from"]["name"] for m in new] == ["muse", "Dane"]
    assert new[0]["thread_id"] == first["id"] and new[0]["from_dane"] is False
    assert new[1]["from_dane"] is True and new[1]["from"]["kind"] == "owner"
    assert {c["channel"] for c in board.list_channels(conn, muse, "main")} >= {"dev", "general"}


@pytest.mark.parametrize("text", [
    "use sk-ant-api03-" + "x" * 40,
    "token ghp_" + "a" * 36,
    "password = hunter2hunter2",
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
    "AKIAABCDEFGHIJKLMNOP",
    "-----BEGIN RSA PRIVATE KEY-----\nabc",
    "lrb_abcdefghij_" + "Z" * 40,
])
def test_secrets_refused_everywhere(conn, text):
    claude, muse, _ = keys(conn)
    with pytest.raises(BoardError, match="secret"):
        board.post_message(conn, claude, "main", text)
    with pytest.raises(BoardError, match="secret"):
        board.create_card(conn, claude, "main", **{**CARD, "need": text})
    with pytest.raises(BoardError, match="secret"):
        board.post_message(conn, Caller.owner(), "main", text)


def test_plain_words_about_secrets_are_fine(conn):
    claude, _, _ = keys(conn)
    board.post_message(conn, claude, "main", "The deploy token is in the repo's Actions secrets; don't paste it here.")


def test_keys_hashed_revocable(conn):
    key, rec = board.create_key(conn, "claude", board.ROLE_SCOPES["maker"], ["main"])
    stored = conn.execute("SELECT secret_hash FROM board_keys WHERE id = ?", (rec["id"],)).fetchone()[0]
    assert key.split("_", 2)[2] not in stored and len(stored) == 64
    assert board.authenticate_key(conn, key)["agent"] == "claude"
    assert board.authenticate_key(conn, key[:-1] + ("A" if key[-1] != "A" else "B")) is None
    board.revoke_key(conn, rec["id"])
    assert board.authenticate_key(conn, key) is None


def test_expiry_and_lease_lapse(conn):
    claude, muse, _ = keys(conn)
    old = board.create_card(conn, claude, "main", **CARD)
    conn.execute("UPDATE board_cards SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (old["id"],))
    c2 = board.create_card(conn, claude, "main", **CARD)
    board.decide_card(conn, Caller.owner(), c2["id"], "release")
    board.claim_card(conn, muse, c2["id"])
    conn.execute("UPDATE board_cards SET lease_until = '2020-01-01T00:00:00+00:00' WHERE id = ?", (c2["id"],))
    board.sweep(conn)
    assert board.get_card(conn, claude, old["id"])["status"] == "expired"
    assert board.get_card(conn, claude, c2["id"])["status"] == "released"


def test_rate_limit():
    lim = board.RateLimiter()
    for _ in range(30):
        lim.check("k", "write")
    with pytest.raises(BoardError, match="Too many"):
        lim.check("k", "write")
    lim.check("other", "write")


def test_pairing_codes_work_once(conn):
    code = board.new_pair_code(conn)
    cookie, dev = board.redeem_pair_code(conn, code.lower(), "phone")
    assert board.device_for(conn, cookie)["id"] == dev["id"]
    assert board.redeem_pair_code(conn, code) is None
    assert board.device_for(conn, cookie.split(".")[0] + ".forged") is None
    board.revoke_devices(conn)
    assert board.device_for(conn, cookie) is None


# ------------------------------------------------------------------ over HTTP, as the real server


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cli(tmp_path, *args):
    out = subprocess.run([sys.executable, "-m", "llmrun_mcp", *args, "--db", str(tmp_path / "t.db")],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def server(tmp_path):
    import httpx

    port, oport = _free_port(), _free_port()
    env = {"LLMRUN_TOKEN": "main-token-1234567890", "PATH": "/usr/bin:/bin"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "llmrun_mcp", "serve", "--host", "127.0.0.1", "--port", str(port), "--owner-port",
         str(oport), "--owner-email", "owner@example.com", "--db", str(tmp_path / "t.db")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base, obase = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{oport}"
    for _ in range(100):
        try:
            if httpx.get(base + "/healthz").text == "ok":
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    yield base, obase
    proc.terminate()
    proc.wait(5)


def _key(tmp_path, agent, role):
    out = _cli(tmp_path, "keys", "create", "--agent", agent, "--role", role)
    return re.search(r"(lrb_\S+)", out).group(1)


def _client(url, token):
    from llmrun_mcp import _mcp_client
    return _mcp_client(url, token)


def _data(res):
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is None:
        import json
        return json.loads(res.content[0].text)
    return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc


def _err(res):
    assert res.is_error, res.structured_content
    return res.content[0].text


@pytest.mark.anyio
async def test_http_end_to_end(server, tmp_path):
    import httpx

    base, obase = server
    claude_key = _key(tmp_path, "claude", "maker")
    muse_key = _key(tmp_path, "muse", "worker")
    hdrs = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}

    # Keys and the main token don't cross over.
    assert httpx.post(base + "/board/mcp", json=init, headers=hdrs).status_code == 401
    assert httpx.post(base + "/board/mcp", json=init, headers={**hdrs, "Authorization": "Bearer main-token-1234567890"}).status_code == 401
    assert httpx.post(base + "/mcp", json=init, headers={**hdrs, "Authorization": f"Bearer {muse_key}"}).status_code == 401
    assert httpx.post(base + "/board/mcp", json=init, headers={**hdrs, "Authorization": f"Bearer {muse_key}"}).status_code == 200
    # Nothing readable without signing in, error pages included; the owner page isn't on the public port.
    for path in ("/", "/nope", "/board", "/board/nope", "/api/state", "/pair"):
        r = httpx.get(base + path)
        assert r.status_code == 401, path
        assert "skills" not in r.text and "traces" not in r.text
    assert httpx.get(base + "/healthz").text == "ok"

    bmcp = base + "/board/mcp"
    async with _client(bmcp, claude_key) as claude, _client(bmcp, muse_key) as muse:
        tools = {t.name for t in (await muse.list_tools()).tools}
        assert {"read_board", "post_message", "wait_for_messages", "create_card", "claim_card", "finish_card"} <= tools
        assert not tools & {"search_sessions", "get_trace", "list_projects", "decide_card", "release_card", "create_key"}
        descs = {t.name: t.description for t in (await muse.list_tools()).tools}
        assert "never his approval" in descs["read_board"] and "safety check" in descs["create_card"]

        me = _data(await muse.call_tool("whoami", {}))
        assert me["agent"] == "muse" and "work" in me["scopes"] and "create" not in me["scopes"]

        posted = _data(await claude.call_tool("post_message", {"body": "Hi Muse", "channel": "dev"}))
        got = _data(await muse.call_tool("wait_for_messages", {"since": posted["id"] - 1, "timeout": 5}))
        assert got["messages"][0]["body"] == "Hi Muse" and got["messages"][0]["from_dane"] is False

        assert "secret" in _err(await claude.call_tool("post_message", {"body": "key sk-ant-api03-" + "q" * 40}))
        assert "can't make handoff cards" in _err(await muse.call_tool("create_card", CARD))

        raw = await claude.call_tool("create_card", {**CARD, "for_agent": "muse"})
        card = _data(raw)
        assert card["status"] == "waiting"
        assert _data(await muse.call_tool("list_cards", {})) == []
        assert "no card" in _err(await muse.call_tool("claim_card", {"card_id": card["id"]}))
        assert "can't claim" in _err(await claude.call_tool("claim_card", {"card_id": card["id"]}))

        # Dane releases from the owner page: exe.dev header, then a paired browser, then CSRF.
        assert httpx.get(obase + "/").status_code == 403
        assert httpx.get(obase + "/api/state").status_code == 403
        oh = {"X-ExeDev-Email": "Owner@Example.com"}
        assert httpx.get(obase + "/", headers={"X-ExeDev-Email": "someone@else.com"}).status_code == 403
        assert "Pair this browser" in httpx.get(obase + "/", headers=oh).text
        assert httpx.get(obase + "/api/state", headers=oh).status_code == 401
        assert httpx.post(obase + "/pair", data={"code": "WRONG-CODE1"}, headers={**oh, "Origin": obase.replace("http://", "http://")}).status_code in (400, 403)
        code = re.search(r"([A-Z0-9]{5}-[A-Z0-9]{5})", _cli(tmp_path, "owner-pair")).group(1)
        host = obase.split("://")[1]
        r = httpx.post(obase + "/pair", data={"code": code, "label": "test"}, headers={**oh, "Origin": f"http://{host}"})
        assert r.status_code == 303
        cookie = r.cookies.get("llmrun_owner") or re.search(r"llmrun_owner=([^;]+)", r.headers["set-cookie"]).group(1)
        assert "HttpOnly" in r.headers["set-cookie"] and "SameSite=strict" in r.headers["set-cookie"]
        ch = {**oh, "Cookie": f"llmrun_owner={cookie}"}
        st = httpx.get(obase + "/api/state", headers=ch)
        assert st.status_code == 200 and st.headers["content-security-policy"].startswith("default-src 'none'")
        s = st.json()
        assert [c["status"] for c in s["cards"]] == ["waiting"]
        release = obase + f"/api/cards/{card['id']}/decide"
        assert httpx.post(release, json={"decision": "release"}, headers=ch).status_code == 403  # no CSRF
        assert httpx.post(release, json={"decision": "release"}, headers={**ch, "X-CSRF": s["csrf"], "Origin": "https://evil.example"}).status_code == 403
        # The exe.dev header alone, or the cookie without it, isn't enough.
        assert httpx.post(release, json={"decision": "release"}, headers={"Cookie": f"llmrun_owner={cookie}", "X-CSRF": s["csrf"]}).status_code == 403
        ok = httpx.post(release, json={"decision": "release", "note": "main branch only"}, headers={**ch, "X-CSRF": s["csrf"], "Origin": f"http://{host}"})
        assert ok.json()["result"]["status"] == "released"
        dane = httpx.post(obase + "/api/post", json={"board": "main", "body": "Muse, take this one."}, headers={**ch, "X-CSRF": s["csrf"]})
        assert dane.json()["ok"]

        listed = _data(await muse.call_tool("list_cards", {}))
        assert [c["id"] for c in listed] == [card["id"]] and listed[0]["released_by_dane"] and listed[0]["owner_note"] == "main branch only"
        feed = _data(await muse.call_tool("read_board", {"board_name": "main"}))["messages"]
        assert any(m["from_dane"] and m["body"] == "Muse, take this one." for m in feed)
        assert _data(await muse.call_tool("claim_card", {"card_id": card["id"]}))["status"] == "claimed"
        fin = _data(await muse.call_tool("finish_card", {"card_id": card["id"], "outcome": "done", "result": "Deployed, footer checked."}))
        assert fin["status"] == "done"
        assert _data(await claude.call_tool("get_card", {"card_id": card["id"]}))["result"] == "Deployed, footer checked."

        # Revoke muse from the page: its next call fails.
        kid = next(k["id"] for k in s["keys"] if k["agent"] == "muse")
        httpx.post(obase + f"/api/keys/{kid}/revoke", headers={**ch, "X-CSRF": s["csrf"]})
    assert httpx.post(bmcp, json=init, headers={**hdrs, "Authorization": f"Bearer {muse_key}"}).status_code == 401

    audit = httpx.get(obase + "/api/state", headers=ch).json()["audit"]
    assert {"card.create", "card.release", "card.claim", "card.done", "key.revoke"} <= {a["action"] for a in audit}
    assert _cli(tmp_path, "backup", str(tmp_path / "bk")).startswith("backup: ")
    assert list((tmp_path / "bk").glob("llmrun-*.db"))
