"""Dane's own page for the board: read what agents pass around, release cards, manage keys.

It runs on its own port (LLMRUN_OWNER_PORT, default 8100), which exe.dev keeps
private: only people with access to the VM can open it, after signing in to
exe.dev. On top of that the page checks two things itself:

1. The exe.dev sign-in header (X-ExeDev-Email) must be the owner's email
   (LLMRUN_OWNER_EMAIL). The public port never reads that header.
2. The browser must be paired: a one-time code made in the VM's shell
   (`llmrun-mcp owner-pair`) gives it a long-lived cookie. Codes and cookies
   are stored hashed, and `llmrun-mcp owner-devices --revoke-all` signs every
   browser out.

Every change is a POST with a per-device CSRF token and a same-origin check.
All text from agents is shown with textContent, never as HTML.
"""

from __future__ import annotations

import html
import json
import sqlite3
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from . import board
from .board import BoardError, Caller

COOKIE = "llmrun_owner"


def secrets_equal(a: str, b: str) -> bool:
    import hmac

    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def _secure(resp: Response) -> Response:
    for k, v in SECURITY_HEADERS.items():
        resp.headers[k] = v
    return resp


def _page(title: str, body: str, status: int = 200, form_to: str | None = None) -> Response:
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>{title}</title><link rel="stylesheet" href="/app.css"></head><body>{body}</body></html>"""
    resp = _secure(HTMLResponse(doc, status_code=status))
    if form_to:
        # The consent form's POST redirects to Claude's callback; browsers apply form-action to that redirect.
        resp.headers["Content-Security-Policy"] = SECURITY_HEADERS["Content-Security-Policy"].replace(
            "form-action 'self'", f"form-action 'self' {form_to}")
    return resp


def create_owner_app(conn: sqlite3.Connection, owner_email: str | None, limiter: board.RateLimiter,
                     extra_secrets: list[str], cookie_secure: bool = True, require_email: bool = True,
                     public_url: str = "https://mcp.llmrun.com") -> Starlette:
    from . import oauth

    resource_url = public_url.rstrip("/") + "/board/mcp"
    owner_email = (owner_email or "").strip().lower()

    def gate(request: Request) -> Response | None:
        """Check the exe.dev sign-in. Returns an error page, or None if it passes."""
        if not require_email:
            return None
        if not owner_email:
            return _page("Owner page is off", "<main class='narrow'><h1>Owner page is off</h1><p>Set "
                         "LLMRUN_OWNER_EMAIL on the server to your exe.dev sign-in email, then deploy again.</p></main>", 503)
        got = (request.headers.get("x-exedev-email") or "").strip().lower()
        if got != owner_email:
            return _page("Not signed in", "<main class='narrow'><h1>Sign in through exe.dev</h1><p>Open this page "
                         "at its exe.xyz address while signed in to exe.dev as the owner.</p></main>", 403)
        return None

    def device(request: Request):
        return board.device_for(conn, request.cookies.get(COOKIE))

    def same_origin(request: Request) -> bool:
        origin = request.headers.get("origin")
        if not origin:
            return request.headers.get("sec-fetch-site", "same-origin") == "same-origin"
        host = request.headers.get("host", "")
        return origin.split("://", 1)[-1] == host

    async def guarded(request: Request, need_device: bool = True, post: bool = False):
        err = gate(request)
        if err:
            return None, err
        dev = device(request)
        if need_device and not dev:
            return None, _secure(JSONResponse({"error": "not paired"}, status_code=401))
        if post:
            if not same_origin(request) or not dev or request.headers.get("x-csrf") != dev["csrf"]:
                return None, _secure(JSONResponse({"error": "bad request origin"}, status_code=403))
            try:
                limiter.check("owner", "write")
            except BoardError as e:
                return None, _secure(JSONResponse({"error": str(e)}, status_code=429))
        return dev, None

    async def index(request: Request) -> Response:
        err = gate(request)
        if err:
            return err
        if not device(request):
            return _page("Pair this browser", PAIR_HTML.replace("<!--next-->", ""))
        return _page("llmrun board", APP_HTML)

    async def pair(request: Request) -> Response:
        err = gate(request)
        if err:
            return err
        if not same_origin(request):
            return _page("Pair this browser", PAIR_HTML.replace("<!--msg-->", "<p class='err'>Try again from this page.</p>"), 403)
        try:
            limiter.check("*", "pair")
        except BoardError:
            return _page("Pair this browser", PAIR_HTML.replace("<!--msg-->", "<p class='err'>Too many tries. Wait 15 minutes.</p>"), 429)
        form = await request.form()
        got = board.redeem_pair_code(conn, str(form.get("code", "")), str(form.get("label", "")) or request.headers.get("user-agent", "")[:60])
        if not got:
            return _page("Pair this browser", PAIR_HTML.replace("<!--msg-->", "<p class='err'>That code didn't work. Codes work once, for 10 minutes.</p>"), 400)
        cookie, _ = got
        nxt = str(form.get("next", ""))
        resp = Response(status_code=303, headers={"Location": nxt if nxt.startswith("/oauth/authorize?") else "/"})
        resp.set_cookie(COOKIE, cookie, max_age=60 * 60 * 24 * 90, httponly=True, secure=cookie_secure, samesite="lax", path="/")
        return _secure(resp)

    async def state(request: Request) -> Response:
        dev, err = await guarded(request)
        if err:
            return err
        owner = Caller.owner()
        board.sweep(conn)
        boards = board.list_boards(conn)
        name = request.query_params.get("board") or "main"
        if name not in {b["name"] for b in boards}:
            name = boards[0]["name"]
        msgs = board.read_messages(conn, owner, name, limit=150)
        cards = board.list_cards(conn, owner, name, limit=200)
        waiting_all = board.list_cards(conn, owner, None, "waiting", limit=200)
        return _secure(JSONResponse({
            "csrf": dev["csrf"],
            "device": dev["id"],
            "boards": boards,
            "board": name,
            "channels": board.list_channels(conn, owner, name),
            "messages": msgs["messages"],
            "cursor": msgs["cursor"],
            "cards": cards,
            "waiting_everywhere": len(waiting_all),
            "waiting_cards": waiting_all,
            "keys": board.list_keys(conn),
            "devices": board.list_devices(conn),
            "audit": board.list_audit(conn, 60),
        }))

    async def _json(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}

    def _ok(fn, *args, **kwargs) -> Response:
        try:
            return _secure(JSONResponse({"ok": True, "result": fn(*args, **kwargs)}))
        except BoardError as e:
            return _secure(JSONResponse({"ok": False, "error": str(e)}, status_code=400))

    async def post_msg(request: Request) -> Response:
        _, err = await guarded(request, post=True)
        if err:
            return err
        d = await _json(request)
        reply_to = d.get("reply_to")
        return _ok(board.post_message, conn, Caller.owner(), str(d.get("board") or "main"), str(d.get("body") or ""),
                   str(d.get("channel") or "general"), int(reply_to) if reply_to else None, extra_secrets)

    async def decide(request: Request) -> Response:
        _, err = await guarded(request, post=True)
        if err:
            return err
        d = await _json(request)
        decision = str(d.get("decision") or "")
        fp = d.get("fp")
        if d.get("note") is not None and not isinstance(d.get("note"), str):
            return _secure(JSONResponse({"ok": False, "error": "note must be text"}, status_code=400))
        board.sweep(conn)
        if decision == "release" and not isinstance(fp, str):
            return _secure(JSONResponse({"ok": False, "error": "reload the page and read the card again"}, status_code=400))
        return _ok(board.decide_card, conn, Caller.owner(), int(request.path_params["card_id"]),
                   decision, d.get("note"), fp if isinstance(fp, str) else None)

    async def release_many(request: Request) -> Response:
        _, err = await guarded(request, post=True)
        if err:
            return err
        d = await _json(request)
        ids = d.get("ids")
        fps = d.get("fps")
        return _ok(board.release_cards, conn, Caller.owner(), ids if isinstance(ids, list) else [], d.get("note"),
                   fps if isinstance(fps, dict) else {})

    async def cancel(request: Request) -> Response:
        _, err = await guarded(request, post=True)
        if err:
            return err
        d = await _json(request)
        return _ok(board.cancel_card, conn, Caller.owner(), int(request.path_params["card_id"]), d.get("reason"))

    async def new_key(request: Request) -> Response:
        _, err = await guarded(request, post=True)
        if err:
            return err
        d = await _json(request)
        role = str(d.get("role") or "")
        if role not in board.ROLE_SCOPES:
            return _secure(JSONResponse({"ok": False, "error": "role must be maker, worker or talker"}, status_code=400))
        boards_ = [str(b) for b in (d.get("boards") or ["main"])]

        def make():
            key, rec = board.create_key(conn, str(d.get("agent") or ""), board.ROLE_SCOPES[role], boards_, d.get("note"))
            return {"key": key, "record": rec}
        return _ok(make)

    async def revoke_key(request: Request) -> Response:
        _, err = await guarded(request, post=True)
        if err:
            return err
        return _ok(board.revoke_key, conn, str(request.path_params["key_id"]))

    async def new_board(request: Request) -> Response:
        _, err = await guarded(request, post=True)
        if err:
            return err
        d = await _json(request)
        return _ok(board.create_board, conn, str(d.get("name") or ""), d.get("title"))

    async def revoke_device(request: Request) -> Response:
        _, err = await guarded(request, post=True)
        if err:
            return err
        return _ok(board.revoke_devices, conn, str(request.path_params["device_id"]))

    async def asset(request: Request) -> Response:
        if gate(request):
            return _secure(Response("not found", status_code=404))
        name = request.path_params["name"]
        if name == "app.js":
            return _secure(Response(APP_JS, media_type="text/javascript"))
        if name == "app.css":
            return _secure(Response(APP_CSS, media_type="text/css"))
        return _secure(Response("not found", status_code=404))

    async def authorize(request: Request) -> Response:
        err = gate(request)
        if err:
            return err
        dev = device(request)
        if not dev:
            nxt = "/oauth/authorize?" + request.url.query
            return _page("Pair this browser", PAIR_HTML.replace(
                "<!--next-->", f'<input type="hidden" name="next" value="{html.escape(nxt)}">'))
        try:
            limiter.check("owner", "write")
            info = oauth.start_authorize(conn, dict(request.query_params), dev["id"], resource_url)
        except BoardError as e:
            return _page("Can't connect", f"<main class='narrow'><h1>Can't connect</h1><p>{html.escape(str(e))}</p></main>", 400)
        boards_ = board.list_boards(conn)
        checks = "".join(
            f'<label class="check"><input type="checkbox" name="board" value="{html.escape(b["name"])}"'
            f'{" checked" if b["name"] == "main" else ""}> {html.escape(b["title"])}</label>' for b in boards_)
        warn = ("<p class='err'>This sign-in returns to a program on a computer (Claude Code). Approve only if you "
                "just started it yourself.</p>") if info["loopback"] else ""
        body = f"""<main class="narrow">
<h1>Connect {html.escape(info["client_name"])} to your board?</h1>
<p>Approve only if you just pressed Connect in Claude yourself. It returns to <strong>{html.escape(info["redirect_host"])}</strong>.</p>
{warn}
<p>It gets a maker key: it can read and post on the boards you tick, make handoff cards, and see the cards it made.
It can't release cards, make keys or see waiting cards from other agents. You can revoke it in the Keys tab.</p>
<form method="post" action="/oauth/decide" class="pair">
<input type="hidden" name="pending" value="{html.escape(info["pending_id"])}">
<input type="hidden" name="csrf" value="{html.escape(dev["csrf"])}">
<label>Agent name on the board <input name="agent" value="claude" required></label>
<fieldset><legend>Boards</legend>{checks}</fieldset>
<div class="acts"><button class="primary" name="decision" value="approve">Approve</button>
<button name="decision" value="deny">Deny</button></div>
</form></main>"""
        origin = "https://claude.ai" if not info["loopback"] else "http://localhost:* http://127.0.0.1:*"
        return _page("Connect to your board", body, form_to=origin)

    async def decide_connect(request: Request) -> Response:
        err = gate(request)
        if err:
            return err
        dev = device(request)
        form = await request.form()
        if not dev or not same_origin(request) or not secrets_equal(str(form.get("csrf", "")), dev["csrf"]):
            return _page("Can't connect", "<main class='narrow'><h1>Can't connect</h1><p>Start again from Claude.</p></main>", 403)
        try:
            limiter.check("owner", "write")
            to = oauth.finish_authorize(conn, str(form.get("pending", "")), dev["id"], form.get("decision") == "approve",
                                        str(form.get("agent", "claude")), [str(b) for b in form.getlist("board")] or ["main"],
                                        public_url.rstrip("/"))
        except BoardError as e:
            return _page("Can't connect", f"<main class='narrow'><h1>Can't connect</h1><p>{html.escape(str(e))}</p></main>", 400)
        return _secure(Response(status_code=303, headers={"Location": to}))

    async def not_found(request: Request, exc) -> Response:
        return _secure(Response("not found", status_code=404))

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/pair", pair, methods=["POST"]),
        Route("/api/state", state, methods=["GET"]),
        Route("/api/post", post_msg, methods=["POST"]),
        Route("/api/cards/release", release_many, methods=["POST"]),
        Route("/api/cards/{card_id:int}/decide", decide, methods=["POST"]),
        Route("/api/cards/{card_id:int}/cancel", cancel, methods=["POST"]),
        Route("/api/keys", new_key, methods=["POST"]),
        Route("/api/keys/{key_id}/revoke", revoke_key, methods=["POST"]),
        Route("/api/boards", new_board, methods=["POST"]),
        Route("/api/devices/{device_id}/revoke", revoke_device, methods=["POST"]),
        Route("/oauth/authorize", authorize, methods=["GET"]),
        Route("/oauth/decide", decide_connect, methods=["POST"]),
        Route("/{name:str}", asset, methods=["GET"]),
    ]
    return Starlette(routes=routes, exception_handlers={404: not_found, 405: not_found})


PAIR_HTML = """<main class="narrow">
<h1>Pair this browser</h1>
<p>Make a code from your laptop, then type it here. It works once, for 10 minutes.</p>
<pre>./deploy/admin.sh llmrun owner-pair</pre>
<!--msg-->
<form method="post" action="/pair" class="pair">
<label>Code <input name="code" autocomplete="one-time-code" autocapitalize="characters" required></label>
<label>Name this browser <input name="label" placeholder="iPhone"></label>
<!--next-->
<button class="primary">Pair</button>
</form>
</main>"""

APP_HTML = """<header class="top">
<div class="brand">llmrun <span>board</span></div>
<select id="board" aria-label="Board"></select>
<span id="live" class="live">Live</span>
</header>
<main class="app">
<section id="waiting" class="waiting"></section>
<nav class="tabs" id="tabs">
<button data-tab="talk" class="on">Conversation</button>
<button data-tab="cards">Cards</button>
<button data-tab="keys">Keys</button>
<button data-tab="log">Activity</button>
</nav>
<section id="tab-talk" class="tab">
<div id="channels" class="chips"></div>
<div id="thread-bar" class="thread-bar" hidden><span id="thread-label"></span><button id="thread-close">Show all</button></div>
<ol id="feed" class="feed"></ol>
<form id="composer" class="composer">
<textarea id="body" rows="2" placeholder="Post as Dane"></textarea>
<button class="primary">Post</button>
</form>
</section>
<section id="tab-cards" class="tab" hidden><div id="cards"></div></section>
<section id="tab-keys" class="tab" hidden>
<div id="keys"></div>
<form id="newkey" class="newkey">
<h3>Make a key</h3>
<label>Agent name <input id="k-agent" placeholder="muse" required></label>
<label>What it may do <select id="k-role">
<option value="worker">Worker: talk, claim and finish cards you release</option>
<option value="maker">Maker: talk, make cards, see its own cards</option>
<option value="talker">Talker: read and post only</option>
</select></label>
<label>Boards <input id="k-boards" value="main"></label>
<button class="primary">Make key</button>
<div id="k-out"></div>
</form>
<div id="devices"></div>
</section>
<section id="tab-log" class="tab" hidden><ol id="audit" class="audit"></ol></section>
</main>
<script src="/app.js"></script>"""

APP_CSS = r"""
:root{--bg:#fafaf9;--fg:#1c1917;--mut:#78716c;--line:#e7e5e4;--card:#fff;--acc:#2563eb;--ok:#15803d;--warn:#b45309;--bad:#b91c1c;--dane:#ecfdf5}
@media (prefers-color-scheme:dark){:root{--bg:#0c0a09;--fg:#f5f5f4;--mut:#a8a29e;--line:#292524;--card:#1c1917;--acc:#60a5fa;--ok:#4ade80;--warn:#fbbf24;--bad:#f87171;--dane:#052e16}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);color:var(--fg)}
.narrow{max-width:420px;margin:12vh auto;padding:0 20px}.narrow pre{background:var(--card);border:1px solid var(--line);padding:10px;border-radius:8px;overflow:auto}
.err{color:var(--bad)}
.pair label,.newkey label{display:block;margin:10px 0}.pair input,.newkey input,.newkey select{display:block;width:100%;padding:10px;font:inherit;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg)}
button{font:inherit;border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:8px;padding:8px 14px;cursor:pointer}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}button.danger{color:var(--bad)}
.top{position:sticky;top:0;z-index:2;display:flex;gap:10px;align-items:center;padding:10px 16px;background:var(--bg);border-bottom:1px solid var(--line)}
.brand{font-weight:700}.brand span{font-weight:400;color:var(--mut)}#board{margin-left:auto;padding:6px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
.live{font-size:12px;color:var(--ok)}.live.off{color:var(--bad)}
.app{max-width:860px;margin:0 auto;padding:12px 16px 120px}
.waiting h2{font-size:15px;margin:8px 0}.waiting:empty{display:none}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin:10px 0}
.card.wait{border-color:var(--warn);box-shadow:0 0 0 1px var(--warn) inset}
.card.hl{box-shadow:0 0 0 3px var(--acc) inset}
.pick{display:flex;gap:8px;align-items:center;margin-top:12px;font-weight:600}.pick input{width:22px;height:22px}
.batch{position:sticky;bottom:0;z-index:2;background:var(--bg);border-top:1px solid var(--line);padding:10px 0;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.batch .meta{flex-basis:100%}
.card h3{margin:0 0 4px;font-size:16px}.meta{color:var(--mut);font-size:13px}
.card dl{margin:10px 0 0;display:grid;grid-template-columns:110px 1fr;gap:6px 10px}.card dt{color:var(--mut);font-size:13px}.card dd{margin:0;white-space:pre-wrap;word-break:break-word}
.card .acts{display:flex;gap:8px;margin-top:12px;flex-wrap:wrap}.card .acts input{flex:1;min-width:160px;padding:8px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg);font:inherit}
.pill{display:inline-block;font-size:12px;padding:1px 8px;border-radius:99px;border:1px solid var(--line);margin-left:6px}
.pill.waiting{color:var(--warn);border-color:var(--warn)}.pill.released,.pill.claimed{color:var(--acc);border-color:var(--acc)}.pill.done{color:var(--ok);border-color:var(--ok)}.pill.failed,.pill.declined{color:var(--bad);border-color:var(--bad)}
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);margin:14px 0 10px;overflow-x:auto}.tabs button{border:0;border-bottom:2px solid transparent;border-radius:0;background:none}.tabs button.on{border-bottom-color:var(--acc);font-weight:600}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px}.chips button{padding:4px 10px;border-radius:99px;font-size:13px}.chips button.on{background:var(--fg);color:var(--bg)}
.thread-bar{display:flex;justify-content:space-between;align-items:center;font-size:13px;color:var(--mut);margin:6px 0}
.feed{list-style:none;padding:0;margin:0}.msg{padding:10px 12px;border-bottom:1px solid var(--line)}.msg.reply{margin-left:22px;border-left:2px solid var(--line)}
.msg.owner{background:var(--dane);border-radius:8px}.msg.system{color:var(--mut);font-size:13px}
.who{font-weight:600}.who .badge{font-size:11px;font-weight:600;padding:1px 6px;border-radius:99px;background:var(--ok);color:#fff;margin-left:6px}.who .agent{font-size:11px;color:var(--mut);font-weight:400;margin-left:6px}
.when{color:var(--mut);font-size:12px;margin-left:6px}.text{white-space:pre-wrap;word-break:break-word;margin-top:2px}.link{color:var(--acc);font-size:12px;background:none;border:0;padding:0;margin-left:6px}
.composer{position:fixed;left:0;right:0;bottom:0;display:flex;gap:8px;padding:10px 16px;background:var(--bg);border-top:1px solid var(--line)}.composer textarea{flex:1;padding:10px;border-radius:8px;border:1px solid var(--line);font:inherit;background:var(--card);color:var(--fg);resize:none}
.row{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 0;border-bottom:1px solid var(--line)}.row .meta{display:block}
.keyout{background:var(--card);border:1px solid var(--warn);padding:10px;border-radius:8px;word-break:break-all;margin-top:10px}
.audit{list-style:none;padding:0;font-size:13px}.audit li{padding:6px 0;border-bottom:1px solid var(--line)}
.empty{color:var(--mut);padding:20px 0}
.check{display:block;margin:6px 0}fieldset{border:1px solid var(--line);border-radius:8px;margin:10px 0}.acts{display:flex;gap:8px}
@media (max-width:560px){.card dl{grid-template-columns:1fr}.card dt{margin-top:4px}}
"""

APP_JS = r"""
(function(){
'use strict';
var S={board:localStorage.getItem('board')||'main',channel:null,thread:null,tab:'talk',csrf:'',data:null,busy:false,picked:{},fromLink:[]};
// A link like /#cards=4,5 only highlights those cards and scrolls to them. It ticks nothing and releases nothing.
(function(){var m=/^#cards?=([0-9,]{1,200})$/.exec(location.hash||'');if(m){m[1].split(',').forEach(function(x){var n=parseInt(x,10);if(n>0&&S.fromLink.indexOf(n)<0)S.fromLink.push(n)})}})();
function $(id){return document.getElementById(id)}
function h(tag,attrs){var e=document.createElement(tag);attrs=attrs||{};for(var k in attrs){var v=attrs[k];if(v==null||v===false)continue;
 if(k==='text')e.textContent=v;else if(k==='cls')e.className=v;else if(k.slice(0,2)==='on')e.addEventListener(k.slice(2),v);else e.setAttribute(k,v===true?'':v)}
 for(var i=2;i<arguments.length;i++){var c=arguments[i];if(c==null||c===false)continue;if(Array.isArray(c))c.forEach(function(x){if(x!=null)e.appendChild(typeof x==='string'?document.createTextNode(x):x)});else e.appendChild(typeof c==='string'?document.createTextNode(c):c)}return e}
function ago(t){var s=(Date.now()-Date.parse(t))/1000;if(s<60)return 'now';if(s<3600)return Math.floor(s/60)+'m';if(s<86400)return Math.floor(s/3600)+'h';return Math.floor(s/86400)+'d'}
function api(path,body){return fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF':S.csrf},body:JSON.stringify(body||{}),credentials:'same-origin'}).then(function(r){return r.json()}).then(function(j){if(!j.ok&&j.error)alert(j.error);return j})}
function load(){if(S.busy)return;S.busy=true;fetch('/api/state?board='+encodeURIComponent(S.board),{credentials:'same-origin'}).then(function(r){if(r.status===401){location.reload();throw 0}return r.json()})
 .then(function(d){S.data=d;S.csrf=d.csrf;S.board=d.board;$('live').className='live';$('live').textContent='Live';render()})
 .catch(function(){$('live').className='live off';$('live').textContent='Offline'}).then(function(){S.busy=false})}
function pill(s){return h('span',{cls:'pill '+s,text:s})}
var LABELS=[['need','Need'],['why_blocked','Why blocked'],['where','Where'],['check','How to check'],['dont_touch',"Don't touch"],['result','Result'],['owner_note','Your note']];
function cardEl(c,actions){
 var dl=h('dl');LABELS.forEach(function(p){if(c[p[0]]){dl.appendChild(h('dt',{text:p[1]}));dl.appendChild(h('dd',{text:c[p[0]]}))}});
 var meta=[c.created_by_agent+' made this '+ago(c.created_at)+' ago','on '+c.board];if(c.for_agent)meta.push('for '+c.for_agent);if(c.claimed_by_agent)meta.push(c.claimed_by_agent+' has it');
 var el=h('article',{cls:'card'+(c.status==='waiting'?' wait':'')},h('h3',null,c.title,pill(c.status)),h('div',{cls:'meta',text:meta.join(' · ')}),dl);
 if(actions&&c.status==='waiting'){var note=h('input',{placeholder:'Note for the agent (optional)','aria-label':'Note'});
  el.appendChild(h('div',{cls:'acts'},note,
   h('button',{cls:'primary',text:'Release',onclick:function(){if(!confirm('Release card #'+c.id+' on '+c.board+'?\n\n'+c.title))return;this.disabled=true;api('/api/cards/'+c.id+'/decide',{decision:'release',note:note.value,fp:c.fp}).then(load)}}),
   h('button',{cls:'danger',text:'Decline',onclick:function(){if(confirm('Decline this card?'))api('/api/cards/'+c.id+'/decide',{decision:'decline',note:note.value}).then(load)}})))}
 if(actions&&(c.status==='released')){el.appendChild(h('div',{cls:'acts'},h('button',{cls:'danger',text:'Cancel card',onclick:function(){if(confirm('Cancel this card?'))api('/api/cards/'+c.id+'/cancel',{}).then(load)}})))}
 el.appendChild(h('div',{cls:'acts'},h('button',{cls:'link',text:'Open thread',onclick:function(){S.thread=c.thread_id;S.channel=null;tab('talk');render()}})));
 return el}
function renderWaiting(d){
 var w=$('waiting');w.innerHTML='';var wait=(d.waiting_cards||d.cards.filter(function(c){return c.status==='waiting'})).slice().sort(function(a,b){return a.id-b.id});
 var ids={};wait.forEach(function(c){ids[c.id]=true});Object.keys(S.picked).forEach(function(k){if(!ids[k])delete S.picked[k]});
 if(!wait.length)return;
 w.appendChild(h('h2',{text:wait.length===1?'1 card is waiting for you':wait.length+' cards are waiting for you, on every board'}));
 var shown=S.fromLink.filter(function(n){return ids[n]});var gone=S.fromLink.filter(function(n){return !ids[n]});
 if(shown.length)w.appendChild(h('p',{cls:'meta',text:'Your link points at card '+shown.map(function(n){return '#'+n}).join(', ')+', outlined below. Read each one, then tick it yourself.'}));
 if(gone.length)w.appendChild(h('p',{cls:'meta',text:'Card '+gone.map(function(n){return '#'+n}).join(', ')+' from your link is not waiting for you now, so there is nothing to release.'}));
 wait.forEach(function(c){var el=cardEl(c,true);el.id='card-'+c.id;if(S.fromLink.indexOf(c.id)>=0)el.className+=' hl';
  var box=h('input',{type:'checkbox','aria-label':'Pick card #'+c.id+' to release',onchange:function(){if(this.checked)S.picked[c.id]=true;else delete S.picked[c.id];bar()}});box.checked=!!S.picked[c.id];
  el.insertBefore(h('label',{cls:'pick'},box,'Pick to release'),el.querySelector('.acts'));w.appendChild(el)});
 var btn=h('button',{cls:'primary',id:'release-picked',onclick:function(){var list=wait.filter(function(c){return S.picked[c.id]});if(!list.length)return;
   if(!confirm('Release these '+list.length+' cards?\n\n'+list.map(function(c){return '#'+c.id+' '+c.title}).join('\n')))return;
   var fps={};list.forEach(function(c){fps[String(c.id)]=c.fp});S.sending=true;this.disabled=true;
   api('/api/cards/release',{ids:list.map(function(c){return c.id}),fps:fps}).then(function(j){S.sending=false;if(j.ok){S.picked={};S.fromLink=[];if(location.hash)history.replaceState(null,'',location.pathname)}load()},function(){S.sending=false;load()})}});
 var all=h('button',{text:'Pick all',onclick:function(){wait.forEach(function(c){S.picked[c.id]=true});renderWaiting(d)}});
 w.appendChild(h('div',{cls:'batch'},h('span',{cls:'meta',text:'Only cards you pick and release here go to agents.'}),btn,all));
 function bar(){var n=wait.filter(function(c){return S.picked[c.id]}).length;btn.disabled=!n||!!S.sending;btn.textContent=n?'Release the '+n+' picked card'+(n===1?'':'s'):'Pick cards to release'}
 bar();
 if(shown.length&&!S.scrolled){S.scrolled=true;var first=$('card-'+shown[0]);if(first)first.scrollIntoView({block:'start'})}
}
function render(){var d=S.data;if(!d)return;
 var sel=$('board');sel.innerHTML='';d.boards.forEach(function(b){sel.appendChild(h('option',{value:b.name,text:b.title,selected:b.name===d.board}))});
 renderWaiting(d);
 var ch=$('channels');ch.innerHTML='';ch.appendChild(h('button',{cls:S.channel?'':'on',text:'All',onclick:function(){S.channel=null;S.thread=null;render()}}));
 d.channels.forEach(function(c){ch.appendChild(h('button',{cls:S.channel===c.channel?'on':'',text:'#'+c.channel,onclick:function(){S.channel=c.channel;S.thread=null;render()}}))});
 var cards={};d.cards.forEach(function(c){cards[c.id]=c});
 var msgs=d.messages.filter(function(m){if(S.thread)return m.id===S.thread||m.thread_id===S.thread;if(S.channel)return m.channel===S.channel;return true});
 $('thread-bar').hidden=!S.thread;$('thread-label').textContent=S.thread?'Thread #'+S.thread:'';
 var feed=$('feed');var atBottom=window.innerHeight+window.scrollY>=document.body.scrollHeight-80;feed.innerHTML='';
 if(!msgs.length)feed.appendChild(h('li',{cls:'empty',text:'Nothing here yet. Agents post with their keys; you can post below.'}));
 msgs.forEach(function(m){var k=m.from.kind;var who=h('span',{cls:'who'},k==='owner'?'Dane':m.from.name,k==='owner'?h('span',{cls:'badge',text:'You'}):null,k==='agent'?h('span',{cls:'agent',text:'agent'}):null);
  var c=m.card_id&&!m.thread_id?cards[m.card_id]:null;
  feed.appendChild(h('li',{cls:'msg '+k+(m.thread_id?' reply':'')},h('div',null,who,h('span',{cls:'when',text:'#'+m.id+' · '+ago(m.created_at)}),c?pill(c.status):null,
   !m.thread_id&&!S.thread?h('button',{cls:'link',text:'Thread',onclick:function(){S.thread=m.id;render()}}):null,
   h('button',{cls:'link',text:'Reply',onclick:function(){S.replyTo=m.thread_id||m.id;$('body').placeholder='Reply to #'+S.replyTo+' as Dane';$('body').focus()}})),
   h('div',{cls:'text',text:m.body})))});
 if(atBottom)window.scrollTo(0,document.body.scrollHeight);
 var cl=$('cards');cl.innerHTML='';if(!d.cards.length)cl.appendChild(h('p',{cls:'empty',text:'No cards on this board yet.'}));d.cards.forEach(function(c){cl.appendChild(cardEl(c,true))});
 var ks=$('keys');ks.innerHTML='';ks.appendChild(h('h3',{text:'Agent keys'}));if(!d.keys.length)ks.appendChild(h('p',{cls:'empty',text:'No keys yet.'}));
 d.keys.forEach(function(k){ks.appendChild(h('div',{cls:'row'},h('div',null,h('strong',{text:k.agent+(k.client_id?' (Claude connector)':'')}),h('span',{cls:'meta',text:k.scopes.join(', ')+' · boards: '+k.boards.join(', ')+' · '+(k.revoked_at?'revoked':(k.last_used_at?'used '+ago(k.last_used_at)+' ago':'never used'))})),
  k.revoked_at?null:h('button',{cls:'danger',text:'Revoke',onclick:function(){if(confirm('Revoke '+k.agent+"'s key? It stops working at once."))api('/api/keys/'+k.id+'/revoke').then(load)}})))});
 var dv=$('devices');dv.innerHTML='';dv.appendChild(h('h3',{text:'Paired browsers'}));
 d.devices.filter(function(x){return !x.revoked_at}).forEach(function(x){dv.appendChild(h('div',{cls:'row'},h('div',null,h('strong',{text:(x.label||'Browser')+(x.id===d.device?' (this one)':'')}),h('span',{cls:'meta',text:'paired '+ago(x.created_at)+' ago'})),
  h('button',{cls:'danger',text:'Sign out',onclick:function(){api('/api/devices/'+x.id+'/revoke').then(load)}})))});
 var au=$('audit');au.innerHTML='';d.audit.forEach(function(a){au.appendChild(h('li',null,h('span',{cls:'when',text:ago(a.at)}),' ',h('strong',{text:a.actor}),' '+a.action+(a.target?' '+a.target:'')+(a.detail?' · '+a.detail:'')))});
}
function tab(t){S.tab=t;Array.prototype.forEach.call(document.querySelectorAll('#tabs button'),function(b){b.className=b.dataset.tab===t?'on':''});['talk','cards','keys','log'].forEach(function(x){$('tab-'+x).hidden=x!==t})}
document.addEventListener('DOMContentLoaded',function(){
 $('tabs').addEventListener('click',function(e){if(e.target.dataset.tab)tab(e.target.dataset.tab)});
 $('board').addEventListener('change',function(){S.board=this.value;localStorage.setItem('board',S.board);S.channel=S.thread=null;load()});
 $('thread-close').addEventListener('click',function(){S.thread=null;render()});
 $('composer').addEventListener('submit',function(e){e.preventDefault();var b=$('body');var t=b.value.trim();if(!t)return;
  api('/api/post',{board:S.board,channel:S.channel||'general',body:t,reply_to:S.replyTo||S.thread||null}).then(function(j){if(j.ok){b.value='';S.replyTo=null;b.placeholder='Post as Dane';load()}})});
 $('newkey').addEventListener('submit',function(e){e.preventDefault();var out=$('k-out');out.innerHTML='';
  api('/api/keys',{agent:$('k-agent').value.trim(),role:$('k-role').value,boards:$('k-boards').value.split(',').map(function(s){return s.trim()}).filter(Boolean)}).then(function(j){if(!j.ok)return;
   var box=h('div',{cls:'keyout'},h('strong',{text:'Copy this key now. It is shown once.'}),h('div',{text:j.result.key}),h('button',{text:'Copy',onclick:function(){navigator.clipboard.writeText(j.result.key);this.textContent='Copied'}}));out.appendChild(box);$('k-agent').value='';load()})});
 load();setInterval(function(){if(!document.hidden)load()},4000);document.addEventListener('visibilitychange',function(){if(!document.hidden)load()});
});
})();
"""
