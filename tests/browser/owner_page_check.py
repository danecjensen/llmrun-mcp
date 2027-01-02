"""Drive the owner page in headless Chrome with made-up cards.

Runs in CI (see .github/workflows/test.yml). Uses only the standard library and a
Chrome already on the machine: it speaks the DevTools protocol over a tiny
WebSocket client below. Screenshots go to $SHOTS (default ./shots).

Checks: nothing ticked, a link naming a waiting card and a missing one, text
changed after the page loaded, ticking and confirming, and a double press.
"""

import base64
import json
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from llmrun_mcp import board, db  # noqa: E402
from llmrun_mcp.board import Caller  # noqa: E402

SHOTS = Path(os.environ.get("SHOTS", "shots")).resolve()
FAKE = dict(need="Made-up step for a test.", why_blocked="Test only.", where="nowhere",
            check="Nothing to check.", dont_touch="Everything.")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class WS:
    """Just enough of a WebSocket client for Chrome's DevTools protocol."""

    def __init__(self, url: str):
        assert url.startswith("ws://")
        hostport, path = url[5:].split("/", 1)
        host, port = hostport.split(":")
        self.s = socket.create_connection((host, int(port)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += self.s.recv(1)
        assert b" 101 " in head.split(b"\r\n")[0], head
        self.buf = b""

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("devtools closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text: str) -> None:
        data = text.encode()
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n)
                                 if n < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", n))
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        parts = []
        while True:
            b1, b2 = self._read(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            data = self._read(n)
            op = b1 & 0x0F
            if op == 9:  # ping
                continue
            parts.append(data)
            if b1 & 0x80:
                return b"".join(parts).decode()


class Page:
    def __init__(self, ws_url: str):
        self.ws = WS(ws_url)
        self.n = 0
        self.dialogs: list[str] = []
        self.errors: list[str] = []
        self.block_state = False

    def _event(self, m: dict) -> None:
        if m.get("method") == "Runtime.exceptionThrown":
            d = m["params"]["exceptionDetails"]
            self.errors.append(str(d.get("exception", {}).get("description") or d.get("text")))
        elif m.get("method") == "Runtime.consoleAPICalled" and m["params"].get("type") == "error":
            self.errors.append(" ".join(str(a.get("value", a.get("description", ""))) for a in m["params"]["args"]))
        if m.get("method") == "Page.javascriptDialogOpening":
            self.dialogs.append(m["params"]["message"])
            self.call("Page.handleJavaScriptDialog", accept=True, wait=False)
        elif m.get("method") == "Fetch.requestPaused":
            rid = m["params"]["requestId"]
            if self.block_state and "/api/state" in m["params"]["request"]["url"]:
                self.call("Fetch.failRequest", requestId=rid, errorReason="Failed", wait=False)
            else:
                self.call("Fetch.continueRequest", requestId=rid, wait=False)

    def call(self, method: str, wait: bool = True, **params):
        self.n += 1
        mid = self.n
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        if not wait:
            return None
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})
            self._event(m)

    def pump(self, seconds: float) -> None:
        end = time.time() + seconds
        self.ws.s.settimeout(0.2)
        try:
            while time.time() < end:
                try:
                    self._event(json.loads(self.ws.recv()))
                except (socket.timeout, TimeoutError):
                    pass
        finally:
            self.ws.s.settimeout(30)

    def js(self, expr: str):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if r.get("exceptionDetails"):
            raise RuntimeError(f"page error in {expr!r}: {r['exceptionDetails']}")
        return r["result"].get("value")

    def go(self, url: str) -> None:
        self.call("Page.navigate", url=url)
        self.pump(1.5)

    def wait_for(self, expr: str, what: str, seconds: float = 10) -> None:
        end = time.time() + seconds
        while time.time() < end:
            if self.js(expr):
                return
            self.pump(0.3)
        self.shot("failed-" + what)
        info = self.js("location.href + ' | ' + (document.body ? document.body.innerText.slice(0, 600) : '(no body)')")
        raise AssertionError(f"timed out waiting for {what}\npage: {info}\njs errors: {self.errors}\ndialogs: {self.dialogs}")

    def size(self, w: int, h: int, mobile: bool) -> None:
        self.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=2 if mobile else 1, mobile=mobile)

    def shot(self, name: str) -> None:
        SHOTS.mkdir(parents=True, exist_ok=True)
        data = self.call("Page.captureScreenshot", format="png", captureBeyondViewport=True)["data"]
        (SHOTS / f"{name}.png").write_bytes(base64.b64decode(data))


def chrome_binary() -> str:
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        p = shutil.which(name)
        if p:
            return p
    sys.exit("no Chrome found on this machine")


def status(dbp: Path, card_id: int) -> str:
    c = sqlite3.connect(dbp)
    try:
        return c.execute("SELECT status FROM board_cards WHERE id = ?", (card_id,)).fetchone()[0]
    finally:
        c.close()


def releases(dbp: Path) -> int:
    c = sqlite3.connect(dbp)
    try:
        return c.execute("SELECT count(*) FROM board_audit WHERE action = 'card.release'").fetchone()[0]
    except sqlite3.OperationalError:
        return -1
    finally:
        c.close()


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="owner-page-"))
    dbp = tmp / "t.db"
    conn = db.connect(str(dbp))
    board.init(conn)
    _, maker = board.create_key(conn, "test-maker", board.ROLE_SCOPES["maker"], ["main"])
    who = Caller.agent(maker)
    a = board.create_card(conn, who, "main", title="Test card A: rename a file", **FAKE, for_agent="test-worker")["id"]
    b = board.create_card(conn, who, "main", title="Test card B: add a footer", **FAKE)["id"]
    c = board.create_card(conn, who, "main", title="Test card C: text will change", **FAKE)["id"]
    d = board.create_card(conn, who, "main", title="Test card D: stays waiting", **FAKE)["id"]
    code = board.new_pair_code(conn)
    conn.close()

    port, oport = free_port(), free_port()
    server = subprocess.Popen([sys.executable, "-m", "llmrun_mcp", "serve", "--host", "127.0.0.1", "--port", str(port),
                               "--owner-port", str(oport), "--no-auth", "--insecure-local-owner", "--db", str(dbp)],
                              env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://localhost:{oport}"
    prof = tmp / "chrome"
    chrome = subprocess.Popen([chrome_binary(), "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run",
                               "--remote-debugging-port=0", f"--user-data-dir={prof}", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/app.css", timeout=1)
                break
            except Exception:
                time.sleep(0.1)
        for _ in range(100):
            f = prof / "DevToolsActivePort"
            if f.exists() and f.read_text().strip():
                break
            time.sleep(0.1)
        dport = int((prof / "DevToolsActivePort").read_text().split()[0])
        targets = json.load(urllib.request.urlopen(f"http://127.0.0.1:{dport}/json/list"))
        page = Page(next(t for t in targets if t["type"] == "page")["webSocketDebuggerUrl"])
        page.call("Page.enable")
        page.call("Runtime.enable")
        page.call("Fetch.enable", patterns=[{"urlPattern": "*"}])

        for label, (w, h, mobile) in {"phone": (390, 844, True), "desktop": (1280, 900, False)}.items():
            page.size(w, h, mobile)
            page.go(base + "/")
            if page.js("!!document.querySelector('form.pair')"):
                # Pair with fetch rather than the form: the page's no-referrer policy makes Chrome send
                # "Origin: null" on form posts, which the same-origin check refuses (see the PR notes).
                page.js(f"fetch('/pair',{{method:'POST',body:new URLSearchParams({{code:{json.dumps(code)},label:'ci'}}),credentials:'same-origin'}}).then(r=>r.status)")
                page.go(base + "/")
            page.wait_for("document.querySelectorAll('#waiting article.card').length>=1", label + "-cards")
            page.shot(f"{label}-1-waiting")

        page.size(390, 844, True)

        # 1. Nothing ticked: the batch button is off and says so.
        page.go(base + "/")
        page.wait_for("!!document.getElementById('release-picked')", "batch button")
        assert page.js("document.getElementById('release-picked').disabled") is True
        assert "Pick cards" in page.js("document.getElementById('release-picked').textContent")
        assert page.js("document.querySelectorAll('#waiting input[type=checkbox]:checked').length") == 0

        # 2. A link naming a waiting card and a missing one outlines the first, ticks nothing.
        page.go(base + f"/#cards={a},9999")
        page.call("Page.reload")
        page.pump(1.5)
        page.wait_for(f"!!document.querySelector('#card-{a}.hl')", "outlined card")
        text = page.js("document.getElementById('waiting').textContent")
        assert "#9999" in text and "not waiting" in text, text
        assert page.js("document.querySelectorAll('#waiting input[type=checkbox]:checked').length") == 0
        assert page.js("document.getElementById('release-picked').disabled") is True
        page.shot("phone-2-link")
        assert status(dbp, a) == "waiting"

        # 3. Text changed after the page loaded: the release is refused and the card stays waiting.
        page.go(base + "/")
        page.wait_for(f"!!document.querySelector('#card-{c} input[type=checkbox]')", "card C")
        page.block_state = True  # freeze the page's copy, as if the change landed between two refreshes
        page.js(f"document.querySelector('#card-{c} input[type=checkbox]').click()")
        k = sqlite3.connect(dbp)
        k.execute("UPDATE board_cards SET title = 'Test card C: changed after you read it' WHERE id = ?", (c,))
        k.commit()
        k.close()
        page.dialogs.clear()
        page.js("document.getElementById('release-picked').click()")
        page.pump(2)
        assert any("Release these 1 cards" in m for m in page.dialogs), page.dialogs
        assert any("isn't the one you read" in m for m in page.dialogs), page.dialogs
        assert status(dbp, c) == "waiting"
        page.block_state = False
        page.shot("phone-3-changed-text-refused")

        # 4. Tick A and B, confirm, and press twice fast: both release once.
        page.go(base + "/")
        page.wait_for(f"!!document.querySelector('#card-{b} input[type=checkbox]')", "cards A and B")
        before = releases(dbp)
        page.js(f"document.querySelector('#card-{a} input[type=checkbox]').click();document.querySelector('#card-{b} input[type=checkbox]').click()")
        assert "2 picked" in page.js("document.getElementById('release-picked').textContent")
        page.shot("phone-4-two-ticked")
        page.dialogs.clear()
        page.js("var x=document.getElementById('release-picked');x.click();x.click();")
        page.pump(2.5)
        assert len([m for m in page.dialogs if m.startswith("Release these")]) == 1, page.dialogs
        assert status(dbp, a) == "released" and status(dbp, b) == "released"
        assert releases(dbp) - before == 2, (before, releases(dbp))
        assert status(dbp, d) == "waiting"
        page.wait_for(f"!document.querySelector('#card-{a}')", "released cards leave the list")
        page.shot("phone-5-after-release")
        page.size(1280, 900, False)
        page.pump(0.5)
        page.shot("desktop-2-after-release")
        print("owner page browser check: all passed")
    finally:
        chrome.terminate()
        server.terminate()
        try:
            out = server.communicate(timeout=5)[0].decode(errors="replace")
        except Exception:
            out = ""
        if os.environ.get("SHOW_SERVER_LOG") or sys.exc_info()[0]:
            print("server log:\n" + out[-3000:])


if __name__ == "__main__":
    main()
