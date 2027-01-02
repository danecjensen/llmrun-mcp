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


def test_batch_release_is_owner_only_and_all_or_nothing(conn):
    claude, muse, _ = keys(conn)
    owner = Caller.owner()
    a = board.create_card(conn, claude, "main", **CARD, for_agent="muse")
    b = board.create_card(conn, claude, "main", **{**CARD, "title": "Second step"}, for_agent="muse")

    seen = {str(c["id"]): c["fp"] for c in board.list_cards(conn, owner, "main")}
    assert "fp" not in a  # agents never see fingerprints

    # No agent key can release in a batch, whatever it claims Dane said.
    for who in (claude, muse):
        with pytest.raises(Forbidden):
            board.release_cards(conn, who, [a["id"], b["id"]], "Dane said yes on his other board", seen)
    assert {c["status"] for c in board.list_cards(conn, owner, "main")} == {"waiting"}

    # Bad input releases nothing.
    for bad in ([], [True], ["1"], list(range(1, 60))):
        with pytest.raises(BoardError):
            board.release_cards(conn, owner, bad, fingerprints=seen)
    # Without the fingerprint of the card as read, or with another card's, nothing is released.
    for fps in (None, {}, {str(a["id"]): seen[str(b["id"])]}, {str(a["id"]): "0" * 24}):
        with pytest.raises(BoardError):
            board.release_cards(conn, owner, [a["id"]], fingerprints=fps)
    with pytest.raises(BoardError):
        board.decide_card(conn, owner, a["id"], "release", expect_fp=seen[str(b["id"])])
    board.decide_card(conn, owner, b["id"], "decline")
    with pytest.raises(BoardError):
        board.release_cards(conn, owner, [a["id"], b["id"]], fingerprints=seen)
    assert board.get_card(conn, owner, a["id"])["status"] == "waiting"

    c = board.create_card(conn, claude, "main", **{**CARD, "title": "Third step"}, for_agent="muse")
    seen[str(c["id"])] = board.get_card(conn, owner, c["id"])["fp"]
    out = board.release_cards(conn, owner, [a["id"], c["id"], a["id"]], "Both fine.", seen)
    assert out["released"] == [a["id"], c["id"]]
    got = {x["id"]: x for x in board.list_cards(conn, muse)}
    assert set(got) == {a["id"], c["id"]} and all(x["released_by_dane"] and x["owner_note"] == "Both fine." for x in got.values())
    assert [x for x in board.list_audit(conn, 20) if x["action"] == "card.release"]


def test_batch_release_rolls_back_if_a_write_fails(conn, monkeypatch):
    claude, _, _ = keys(conn)
    owner = Caller.owner()
    ids = [board.create_card(conn, claude, "main", **{**CARD, "title": f"Step {n}"})["id"] for n in (1, 2)]
    seen = {str(c["id"]): c["fp"] for c in board.list_cards(conn, owner, "main")}
    real, calls = board.audit, []

    def flaky(*a, **k):
        if a[3] == "card.release":
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("disk full")
        return real(*a, **k)

    monkeypatch.setattr(board, "audit", flaky)
    with pytest.raises(RuntimeError):
        board.release_cards(conn, owner, ids, fingerprints=seen)
    monkeypatch.setattr(board, "audit", real)
    assert {c["status"] for c in board.list_cards(conn, owner, "main")} == {"waiting"} and not conn.in_transaction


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
    env = {"LLMRUN_TOKEN": "main-token-1234567890", "PATH": "/usr/bin:/bin",
           "LLMRUN_PUBLIC_URL": f"http://127.0.0.1:{port}", "LLMRUN_OWNER_URL": f"http://127.0.0.1:{oport}"}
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
        assert "HttpOnly" in r.headers["set-cookie"] and "SameSite=lax" in r.headers["set-cookie"]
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
        batch = obase + "/api/cards/release"
        assert httpx.post(batch, json={"ids": [card["id"]]}, headers=ch).status_code == 403  # no CSRF
        assert httpx.post(batch, json={"ids": [card["id"]]}, headers={"Cookie": f"llmrun_owner={cookie}", "X-CSRF": s["csrf"]}).status_code == 403
        assert s["waiting_cards"][0]["id"] == card["id"]
        assert httpx.post(release, json={"decision": "release"}, headers={**ch, "X-CSRF": s["csrf"], "Origin": f"http://{host}"}).json()["ok"] is False  # no fingerprint
        ok = httpx.post(release, json={"decision": "release", "note": "main branch only", "fp": s["cards"][0]["fp"]}, headers={**ch, "X-CSRF": s["csrf"], "Origin": f"http://{host}"})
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


# ------------------------------------------------------------------ Claude app connector (OAuth)

CALLBACK = "https://claude.ai/api/mcp/auth_callback"


def _pkce():
    import base64
    import hashlib
    import secrets as s_
    v = s_.token_urlsafe(48)
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def _paired(tmp_path, obase):
    import httpx
    oh = {"X-ExeDev-Email": "owner@example.com"}
    code = re.search(r"([A-Z0-9]{5}-[A-Z0-9]{5})", _cli(tmp_path, "owner-pair")).group(1)
    r = httpx.post(obase + "/pair", data={"code": code}, headers={**oh, "Origin": obase})
    cookie = re.search(r"llmrun_owner=([^;]+)", r.headers["set-cookie"]).group(1)
    return {**oh, "Cookie": f"llmrun_owner={cookie}"}


def _consent(obase, headers, client_id, challenge, state="st-1"):
    import httpx
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "code_challenge": challenge,
         "code_challenge_method": "S256", "state": state, "scope": "board"}
    r = httpx.get(obase + "/oauth/authorize", params=q, headers=headers)
    return r, q


def _fields(page):
    return dict(re.findall(r'name="(pending|csrf)" value="([^"]+)"', page))


def _approve(obase, headers, f, decision="approve"):
    import httpx
    return httpx.post(obase + "/oauth/decide", data={**f, "decision": decision, "agent": "claude", "board": "main"},
                      headers={**headers, "Origin": obase})


def _code(location):
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(location).query)
    return q.get("code", [None])[0], q


def test_claude_connector_oauth(server, tmp_path):
    import httpx

    base, obase = server
    hdrs = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}

    # Discovery: a 401 that points at the metadata, as the Claude apps require.
    r = httpx.post(base + "/board/mcp", json=init, headers=hdrs)
    assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
    prm = httpx.get(base + "/.well-known/oauth-protected-resource/board/mcp").json()
    assert prm["resource"] == base + "/board/mcp" and prm["authorization_servers"] == [base]
    asm = httpx.get(base + "/.well-known/oauth-authorization-server").json()
    assert asm["authorization_endpoint"] == obase + "/oauth/authorize"  # on the private owner port
    assert asm["code_challenge_methods_supported"] == ["S256"]

    # Registration: only Claude's callbacks.
    assert httpx.post(base + asm["registration_endpoint"][len(base):], json={"redirect_uris": ["https://evil.example/cb"]}).status_code == 400
    assert httpx.post(base + "/board/oauth/register", json={"redirect_uris": ["http://localhost:4000/callback"]}).status_code == 201
    client = httpx.post(base + "/board/oauth/register", json={"client_name": "Claude", "redirect_uris": [CALLBACK]}).json()
    cid = client["client_id"]

    # A stranger: no exe.dev sign-in, the wrong one, or not paired, never sees the approval.
    verifier, challenge = _pkce()
    assert _consent(obase, {}, cid, challenge)[0].status_code == 403
    assert _consent(obase, {"X-ExeDev-Email": "stranger@example.com"}, cid, challenge)[0].status_code == 403
    unpaired = _consent(obase, {"X-ExeDev-Email": "owner@example.com"}, cid, challenge)[0]
    assert "Pair this browser" in unpaired.text and 'name="pending"' not in unpaired.text
    # A made-up code at the token endpoint goes nowhere.
    bad = httpx.post(base + "/board/oauth/token", data={"grant_type": "authorization_code", "code": "x" * 43,
                     "client_id": cid, "redirect_uri": CALLBACK, "code_verifier": verifier})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"

    dane = _paired(tmp_path, obase)
    other_browser = _paired(tmp_path, obase)
    # Bad requests are refused before any approval page: no PKCE, wrong redirect, other server.
    for change in ({"code_challenge_method": "plain"}, {"redirect_uri": "https://evil.example/cb"},
                   {"resource": "https://other.example/mcp"}, {"client_id": "lrc_nope"}):
        r, q = _consent(obase, dane, cid, challenge)
        assert httpx.get(obase + "/oauth/authorize", params={**q, **change}, headers=dane).status_code == 400

    page, _ = _consent(obase, dane, cid, challenge)
    assert page.status_code == 200 and "claude.ai" in page.text
    assert "form-action 'self' https://claude.ai" in page.headers["content-security-policy"]
    f = _fields(page.text)
    # Altered approvals: wrong CSRF, a different paired browser, a made-up request id, another origin.
    assert _approve(obase, dane, {**f, "csrf": "forged"}).status_code == 403
    assert _approve(obase, other_browser, {**f, "csrf": re.search(r'name="csrf" value="([^"]+)"', _consent(obase, other_browser, cid, challenge)[0].text).group(1)}).status_code == 400
    assert _approve(obase, dane, {**f, "pending": "made-up"}).status_code == 400
    assert httpx.post(obase + "/oauth/decide", data={**f, "decision": "approve"}, headers={**dane, "Origin": "https://evil.example"}).status_code == 403
    ok = _approve(obase, dane, f)
    assert ok.status_code == 303 and ok.headers["location"].startswith(CALLBACK + "?")
    code, q = _code(ok.headers["location"])
    assert q["state"] == ["st-1"] and q["iss"] == [base]
    assert _approve(obase, dane, f).status_code == 400  # the same approval can't be replayed

    tok = httpx.post(base + "/board/oauth/token", data={"grant_type": "authorization_code", "code": code,
                     "client_id": cid, "redirect_uri": CALLBACK, "code_verifier": verifier}).json()
    access, refresh = tok["access_token"], tok["refresh_token"]
    auth = {**hdrs, "Authorization": f"Bearer {access}"}
    assert httpx.post(base + "/board/mcp", json=init, headers=auth).status_code == 200
    assert httpx.post(base + "/mcp", json=init, headers=auth).status_code == 401  # not the sessions server
    who = httpx.post(base + "/board/mcp", headers=auth, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "whoami", "arguments": {}}}).json()["result"]["structuredContent"]
    assert who["agent"] == "claude" and sorted(who["scopes"]) == ["create", "post", "read"]
    claim = httpx.post(base + "/board/mcp", headers=auth, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "claim_card", "arguments": {"card_id": 1}}}).json()["result"]
    assert claim["isError"]

    # It shows on Dane's Keys tab as a connector.
    st = httpx.get(obase + "/api/state", headers=dane).json()
    conn_key = next(k for k in st["keys"] if k["client_id"] == cid)
    assert conn_key["agent"] == "claude" and not conn_key["revoked_at"]

    # Refresh rotates; using the old refresh token again revokes the whole connection.
    new = httpx.post(base + "/board/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": cid}).json()
    assert new["refresh_token"] != refresh
    again = httpx.post(base + "/board/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": cid})
    assert again.json()["error"] == "invalid_grant"
    assert httpx.post(base + "/board/mcp", json=init, headers={**hdrs, "Authorization": f"Bearer {new['access_token']}"}).status_code == 401

    # A code used twice revokes its connection too; a wrong verifier gets nothing.
    for second_try in ("same", "wrong-verifier"):
        v2, c2 = _pkce()
        p2, _ = _consent(obase, dane, cid, c2, state="st-2")
        code2, _ = _code(_approve(obase, dane, _fields(p2.text)).headers["location"])
        form = {"grant_type": "authorization_code", "code": code2, "client_id": cid, "redirect_uri": CALLBACK,
                "code_verifier": v2 if second_try == "same" else _pkce()[0]}
        first = httpx.post(base + "/board/oauth/token", data=form)
        if second_try == "same":
            t2 = first.json()["access_token"]
            assert httpx.post(base + "/board/oauth/token", data=form).json()["error"] == "invalid_grant"
            assert httpx.post(base + "/board/mcp", json=init, headers={**hdrs, "Authorization": f"Bearer {t2}"}).status_code == 401
        else:
            assert first.json()["error"] == "invalid_grant"

    # Deny sends Claude an error, and revoking from the Keys tab ends a working connection.
    v3, c3 = _pkce()
    p3, _ = _consent(obase, dane, cid, c3)
    assert "error=access_denied" in _approve(obase, dane, _fields(p3.text), "deny").headers["location"]
    p4, _ = _consent(obase, dane, cid, c3)
    code4, _ = _code(_approve(obase, dane, _fields(p4.text)).headers["location"])
    t4 = httpx.post(base + "/board/oauth/token", data={"grant_type": "authorization_code", "code": code4, "client_id": cid,
                    "redirect_uri": CALLBACK, "code_verifier": v3}).json()
    a4 = {**hdrs, "Authorization": f"Bearer {t4['access_token']}"}
    assert httpx.post(base + "/board/mcp", json=init, headers=a4).status_code == 200
    st = httpx.get(obase + "/api/state", headers=dane).json()
    kid = next(k["id"] for k in st["keys"] if k["client_id"] == cid and not k["revoked_at"])
    httpx.post(obase + f"/api/keys/{kid}/revoke", headers={**dane, "X-CSRF": st["csrf"]})
    assert httpx.post(base + "/board/mcp", json=init, headers=a4).status_code == 401
    assert httpx.post(base + "/board/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t4["refresh_token"],
                      "client_id": cid}).json()["error"] == "invalid_grant"
    actions = {a["action"] for a in httpx.get(obase + "/api/state", headers=dane).json()["audit"]}
    assert {"connector.approve", "connector.deny", "connector.revoke"} <= actions
