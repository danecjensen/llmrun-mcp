"""llmrun-mcp command line.

  llmrun-mcp serve                  run the HTTP MCP server
  llmrun-mcp import PATH...         publish old workflows (SKILL.md / .md files) to a server
  llmrun-mcp publish-sessions       publish your recent Claude Code / Codex sessions as traces
  llmrun-mcp new-token              print a random token for LLMRUN_TOKEN

Board admin (run on the server, where the database is; deploy/admin.sh does it over ssh):
  llmrun-mcp keys create --agent muse --role worker [--board main]
  llmrun-mcp keys list | keys revoke KEY_ID
  llmrun-mcp boards list | boards create NAME
  llmrun-mcp owner-pair               one-time code to pair a browser with the owner page
  llmrun-mcp owner-devices [--revoke-all | --revoke ID]
  llmrun-mcp backup [DIR]             copy the database (also done on every deploy)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="llmrun-mcp")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the MCP server over streamable HTTP")
    s.add_argument("--host", default=os.environ.get("LLMRUN_HOST", "0.0.0.0"))
    s.add_argument("--port", type=int, default=int(os.environ.get("LLMRUN_PORT", "8000")))
    s.add_argument("--db", default=None, help="SQLite path (default $LLMRUN_DB or ~/.local/share/llmrun/llmrun.db)")
    s.add_argument("--no-auth", action="store_true", help="allow running without LLMRUN_TOKEN (local dev only)")
    s.add_argument("--owner-port", type=int, default=int(os.environ.get("LLMRUN_OWNER_PORT", "8100")),
                   help="private port for the owner page (0 turns it off)")
    s.add_argument("--owner-email", default=os.environ.get("LLMRUN_OWNER_EMAIL"),
                   help="exe.dev sign-in email allowed on the owner page")
    s.add_argument("--insecure-local-owner", action="store_true",
                   help="local dev only: owner page without the exe.dev header check or Secure cookies")

    k = sub.add_parser("keys", help="make, list and revoke agent keys for the board")
    k.add_argument("action", choices=["create", "list", "revoke"])
    k.add_argument("key_id", nargs="?")
    k.add_argument("--agent")
    k.add_argument("--role", choices=["maker", "worker", "talker"])
    k.add_argument("--board", action="append", default=[], help="board the key may use (repeatable, default main)")
    k.add_argument("--note")
    k.add_argument("--db", default=None)

    b = sub.add_parser("boards", help="list or create boards")
    b.add_argument("action", choices=["list", "create"])
    b.add_argument("name", nargs="?")
    b.add_argument("--title")
    b.add_argument("--db", default=None)

    op = sub.add_parser("owner-pair", help="print a one-time code that pairs a browser with the owner page")
    op.add_argument("--db", default=None)
    od = sub.add_parser("owner-devices", help="list or sign out paired browsers")
    od.add_argument("--revoke", metavar="ID")
    od.add_argument("--revoke-all", action="store_true")
    od.add_argument("--db", default=None)

    bk = sub.add_parser("backup", help="copy the database to DIR (default next to it, in backups/)")
    bk.add_argument("dir", nargs="?", type=Path)
    bk.add_argument("--keep", type=int, default=10)
    bk.add_argument("--db", default=None)

    i = sub.add_parser("import", help="publish SKILL.md / markdown workflow files to a server")
    i.add_argument("paths", nargs="+", type=Path)
    i.add_argument("--url", default=os.environ.get("LLMRUN_URL", "https://mcp.llmrun.com/mcp"))
    i.add_argument("--token", default=os.environ.get("LLMRUN_TOKEN"))
    i.add_argument("--tag", action="append", default=[], help="extra tag for every imported skill (repeatable)")
    i.add_argument("--dry-run", action="store_true", help="parse and list, don't publish")

    ps = sub.add_parser("publish-sessions", help="publish recent local Claude Code / Codex sessions as traces")
    ps.add_argument("--limit", type=int, default=5, help="how many sessions to publish (default 5, newest first)")
    ps.add_argument("--all", action="store_true", help="publish every session, not just the newest --limit")
    ps.add_argument("--source", choices=["all", "claude", "codex"], default="all")
    ps.add_argument("--url", default=os.environ.get("LLMRUN_URL", "https://mcp.llmrun.com/mcp"))
    ps.add_argument("--token", default=os.environ.get("LLMRUN_TOKEN"))
    ps.add_argument("--dry-run", action="store_true", help="show what would be published, don't upload")
    ps.add_argument("--out", type=Path, help="also write each scrubbed trace as JSON here, to inspect before uploading")
    ps.add_argument("--min-steps", type=int, default=1, help="skip sessions with fewer tool calls (default 1)")
    ps.add_argument("--force", action="store_true",
                    help="re-send sessions that were already uploaded (updates them in place, no duplicates)")
    ps.add_argument("--keep-emails", action="store_true", help="don't replace email addresses with [email]")
    ps.add_argument("--claude-dir", type=Path, default=Path("~/.claude/projects").expanduser())
    ps.add_argument("--codex-dir", type=Path, default=Path("~/.codex/sessions").expanduser())
    ps.add_argument("--state", type=Path, default=Path("~/.config/llmrun/published-sessions.json").expanduser(),
                    help="remembers which sessions were uploaded, so re-runs skip them")

    sub.add_parser("new-token", help="print a random bearer token")

    args = p.parse_args(argv)
    if args.cmd == "serve":
        _serve(args)
    elif args.cmd == "import":
        sys.exit(asyncio.run(_import(args)))
    elif args.cmd == "publish-sessions":
        sys.exit(asyncio.run(_publish_sessions(args)))
    elif args.cmd == "new-token":
        print(secrets.token_urlsafe(32))
    else:
        sys.exit(_admin(args))


def _admin_conn(args):
    from . import board, db
    from .server import default_db_path

    from . import oauth

    conn = db.connect(args.db or default_db_path())
    board.init(conn)
    oauth.init(conn)
    return conn


def _admin(args: argparse.Namespace) -> int:
    import json

    from . import board

    if args.cmd == "backup":
        return _backup(args)
    conn = _admin_conn(args)
    try:
        if args.cmd == "keys":
            if args.action == "list":
                for kr in board.list_keys(conn):
                    state = "revoked" if kr["revoked_at"] else f"last used {kr['last_used_at'] or 'never'}"
                    print(f"{kr['id']}  {kr['agent']:12} {','.join(kr['scopes']):18} boards={','.join(kr['boards'])}  {state}")
                return 0
            if args.action == "revoke":
                if not args.key_id:
                    print("usage: llmrun-mcp keys revoke KEY_ID", file=sys.stderr)
                    return 2
                print(json.dumps(board.revoke_key(conn, args.key_id, "shell"), indent=2))
                return 0
            if not args.agent or not args.role:
                print("usage: llmrun-mcp keys create --agent NAME --role maker|worker|talker [--board main]", file=sys.stderr)
                return 2
            key, rec = board.create_key(conn, args.agent, board.ROLE_SCOPES[args.role], args.board or ["main"], args.note)
            print(f"Key for {rec['agent']} ({', '.join(rec['scopes'])}; boards: {', '.join(rec['boards'])}).")
            print("It is shown once. Put it straight into the agent's settings, not in a chat:\n")
            print(f"  {key}\n")
            print(f"Revoke it any time: llmrun-mcp keys revoke {rec['id']}")
            return 0
        if args.cmd == "boards":
            if args.action == "list":
                for br in board.list_boards(conn):
                    print(f"{br['name']:20} {br['title']}")
                return 0
            print(json.dumps(board.create_board(conn, args.name or "", args.title)))
            return 0
        if args.cmd == "owner-pair":
            code = board.new_pair_code(conn)
            print(f"Pairing code (works once, for 10 minutes): {code}")
            return 0
        if args.cmd == "owner-devices":
            if args.revoke or args.revoke_all:
                n = board.revoke_devices(conn, None if args.revoke_all else args.revoke)
                print(f"signed out {n} browser(s)")
                return 0
            for d in board.list_devices(conn):
                print(f"{d['id']}  {(d['label'] or '-')[:30]:30} paired {d['created_at']}  "
                      f"{'revoked' if d['revoked_at'] else 'last seen ' + str(d['last_seen_at'])}")
            return 0
    except board.BoardError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 2


def _backup(args: argparse.Namespace) -> int:
    import sqlite3
    from datetime import UTC, datetime

    from .server import default_db_path

    src = Path(args.db or default_db_path())
    if not src.exists():
        print(f"no database at {src}; nothing to back up")
        return 0
    out_dir = args.dir or src.parent / "backups"
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    dest = out_dir / f"llmrun-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.db"
    with sqlite3.connect(src) as a, sqlite3.connect(dest) as b:
        a.backup(b)
    os.chmod(dest, 0o600)
    old = sorted(out_dir.glob("llmrun-*.db"))[: -args.keep] if args.keep > 0 else []
    for f in old:
        f.unlink()
    print(f"backup: {dest}")
    return 0


def _serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .server import create_apps, default_db_path

    token = os.environ.get("LLMRUN_TOKEN")
    if not token and not args.no_auth:
        sys.exit("LLMRUN_TOKEN is not set. Set it, or pass --no-auth for local testing.")
    db_path = args.db or default_db_path()
    local = args.insecure_local_owner
    public, owner = create_apps(db_path, token, args.owner_email, cookie_secure=not local, require_owner_email=not local)
    print(f"llmrun: db={db_path} auth={'on' if token else 'OFF'} http://{args.host}:{args.port}/mcp "
          f"board=/board/mcp owner_page={'port ' + str(args.owner_port) if args.owner_port else 'off'}"
          f"{' (INSECURE local mode)' if local else ''}", flush=True)
    import contextlib
    import signal

    class _Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):  # one handler below stops both servers
            yield

    common = dict(proxy_headers=True, forwarded_allow_ips="*", server_header=False, log_level="info")
    servers = [_Server(uvicorn.Config(public, host=args.host, port=args.port, **common))]
    if args.owner_port:
        servers.append(_Server(uvicorn.Config(owner, host=args.host, port=args.owner_port, lifespan="off", **common)))

    async def run_all():
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: [setattr(s, "should_exit", True) for s in servers])
        await asyncio.gather(*(s.serve() for s in servers))

    asyncio.run(run_all())


def _mcp_client(url: str, token: str | None):
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return Client(streamable_http_client(url, http_client=create_mcp_http_client(headers=headers)))


async def _publish_sessions(args: argparse.Namespace) -> int:
    import json
    from collections import Counter

    from . import sessions

    if not args.dry_run and not args.token:
        print("LLMRUN_TOKEN is not set (or pass --token). Use --dry-run to preview without one.", file=sys.stderr)
        return 2
    state: dict = {}
    if args.state.exists():
        try:
            state = json.loads(args.state.read_text())
        except json.JSONDecodeError:
            state = {}
    skip = set() if args.force else set(state.get(args.url, {}))

    found = sessions.recent_sessions(
        10**9 if args.all else args.limit, sources=args.source, skip_ids=skip, claude_dir=args.claude_dir,
        codex_dir=args.codex_dir, min_steps=args.min_steps,
    )
    if not found:
        print("no new sessions found" + (" (already-published ones are skipped; --force re-sends them)" if skip else ""))
        return 0

    scrub = sessions.make_scrubber(extra_secrets=[args.token or ""], emails=not args.keep_emails)
    traces = [(s, sessions.scrub_obj(s.to_trace(), scrub)) for s in found]

    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
    for s, t in traces if len(traces) <= 20 or args.out else []:
        m = t["metadata"]
        print(f"{s.source:11} {m.get('started_at', '?')[:16]}  {m.get('project')}  "
              f"{m['user_prompts']} prompts, {m['tool_calls']} tool calls, transcript {len(t['transcript']):,} chars")
        print(f"            goal: {t['goal'][:120].replace(chr(10), ' ')}")
        if args.out:
            f = args.out / f"{s.source}-{s.session_id}.json"
            f.write_text(json.dumps(t, indent=2, ensure_ascii=False))
            print(f"            wrote {f}")
    if len(traces) > 20 and not args.out:
        projects = Counter(t["metadata"].get("repo") or t["metadata"].get("project") for _, t in traces)
        print(f"{len(traces)} sessions; top projects: " + ", ".join(f"{p} ({n})" for p, n in projects.most_common(15)))
    if args.dry_run:
        print(f"dry run: {len(traces)} trace(s) not uploaded")
        return 0

    failures = 0
    published = state.setdefault(args.url, {})
    async with _mcp_client(args.url, args.token) as client:
        for s, t in traces:
            res = await client.call_tool("publish_trace", t)
            if res.is_error:
                failures += 1
                print(f"FAIL {s.path}: {res.content[0].text if res.content else res}", file=sys.stderr)
                continue
            out = res.structured_content or {}
            out = out.get("result", out)
            published[s.session_id] = out.get("id")
            verb = "updated" if out.get("updated") else "published"
            print(f"{verb} {out.get('id')}  <- {s.source} {s.session_id}")
            if len(published) % 50 == 0:  # a long --all run can be interrupted and resumed
                args.state.parent.mkdir(parents=True, exist_ok=True)
                args.state.write_text(json.dumps(state, indent=2))
    args.state.parent.mkdir(parents=True, exist_ok=True)
    args.state.write_text(json.dumps(state, indent=2))
    print(f"done: {len(traces) - failures} published, {failures} failed")
    return 1 if failures else 0


async def _import(args: argparse.Namespace) -> int:
    from . import skillmd

    files = skillmd.find_workflow_files(args.paths)
    if not files:
        print("no .md files found", file=sys.stderr)
        return 1

    parsed = []
    failures = 0
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
            meta = skillmd.parse(text, fallback_name=skillmd.fallback_name_for(f))
            # Keep the original frontmatter-less files importable by giving them one.
            if not text.lstrip().startswith("---"):
                text = skillmd.render({**meta, "version": 1})
            parsed.append((f, meta, text))
        except Exception as e:  # noqa: BLE001 - report and keep going
            failures += 1
            print(f"skip {f}: {e}", file=sys.stderr)

    if args.dry_run:
        for f, meta, _ in parsed:
            print(f"{meta['name']:40} {f}\n    {meta['description'][:110]}")
        return 1 if failures else 0

    async with _mcp_client(args.url, args.token) as client:
        for f, meta, text in parsed:
            res = await client.call_tool("publish_skill_md", {"skill_md": text, "extra_tags": args.tag})
            if res.is_error:
                failures += 1
                print(f"FAIL {f}: {res.content[0].text if res.content else res}", file=sys.stderr)
                continue
            out = res.structured_content or {}
            out = out.get("result", out)
            state = "new" if out.get("version") == 1 and out.get("changed") else ("updated" if out.get("changed") else "unchanged")
            print(f"{state:9} {out.get('name')} v{out.get('version')}  <- {f}")
    print(f"done: {len(files)} files, {failures} failed")
    return 1 if failures else 0
