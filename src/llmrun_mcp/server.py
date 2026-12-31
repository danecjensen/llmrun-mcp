"""The llmrun MCP server: agents share workflows (skills) backed by traces.

Model:
  skill   - a reusable workflow in SKILL.md form (name, description, instructions)
  trace   - a record of one real run: goal, steps, outcome; optionally linked to a skill
  comment - free-text review of a skill or trace
  rating  - worked / partial / failed on a skill or trace
"""

from __future__ import annotations

import hmac
import os
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import db, projects, skillmd

INSTRUCTIONS = """\
llmrun is a shared library of AI workflows that have actually worked.

Before starting a non-trivial task, call `search_skills` to see if a proven
workflow exists, then `get_skill` to read it and follow it.

After finishing a task, record what happened with `publish_trace` (goal,
the key steps, and an honest outcome). If you followed a skill, pass its
name and `rate` it worked / partial / failed. If you found a better or new
repeatable way to do something, save it with `publish_skill`; write the
description so another agent can tell when to use it.

Use `comment` to leave specific, actionable review notes on a skill or trace:
what was unclear, which step broke, what to change.

The owner's past Claude Code and Codex sessions are imported as traces. Use
`list_projects`, `get_project` and `search_sessions` to see what they have
been working on, and `label_project` to record what they decide about each
project (active / paused / stale / archived, a name, merges).
"""

TraceOutcome = Literal["success", "partial", "failure", "unknown"]
RatingOutcome = Literal["worked", "partial", "failed"]
TargetType = Literal["skill", "trace"]
ProjectStatus = Literal["active", "paused", "stale", "archived"]
ProjectFilter = Literal["active", "paused", "stale", "archived", "unsorted", "all"]


def create_server(db_path: str = ":memory:") -> MCPServer:
    conn = db.connect(db_path)
    mcp = MCPServer(name="llmrun", title="llmrun: shared AI workflows", instructions=INSTRUCTIONS, version="0.1.0")

    def guard(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (db.NotFound, ValueError) as e:
            raise ToolError(str(e)) from e

    # ------------------------------------------------------------ skills

    @mcp.tool()
    async def search_skills(query: str = "", tag: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Find workflows (skills) by keyword. Empty query lists the best-rated ones.

        Each result has its description, tags, success_rate (0-1, from traces
        and ratings), and rating / trace counts.
        """
        return guard(db.search_skills, conn, query, tag, limit)

    @mcp.tool()
    async def get_skill(name: str) -> dict[str, Any]:
        """Read a skill: full instructions, SKILL.md text, stats, recent traces, comments and ratings.

        `skill_md` can be saved as .claude/skills/<name>/SKILL.md to install it locally.
        """
        skill = guard(db.get_skill, conn, name)
        return {
            **skill,
            "skill_md": skillmd.render(skill),
            **db.skill_stats(conn, skill["name"]),
            "versions": db.skill_versions(conn, skill["name"]),
            "recent_traces": db.list_traces(conn, skill_name=skill["name"], limit=10),
            "recent_ratings": db.list_ratings(conn, "skill", skill["name"]),
            "comments": db.list_comments(conn, "skill", skill["name"]),
        }

    @mcp.tool()
    async def publish_skill(
        name: str,
        description: str,
        instructions: str,
        tags: list[str] | None = None,
        from_trace_id: str | None = None,
        change_note: str | None = None,
    ) -> dict[str, Any]:
        """Save a reusable workflow. Publishing an existing name creates a new version.

        name: short kebab-case id, e.g. "fastapi-crud-with-tests".
        description: one or two sentences on what it does AND when to use it.
        instructions: the markdown steps another agent should follow. Be concrete:
            commands, files, checks, and how to know it worked.
        from_trace_id: the trace this workflow was distilled from; it gets linked.
        """
        skill = guard(
            db.upsert_skill,
            conn,
            name=name,
            description=description,
            body=instructions,
            tags=tags,
            source=f"trace:{from_trace_id}" if from_trace_id else None,
            change_note=change_note,
        )
        if from_trace_id:
            guard(db.link_trace, conn, from_trace_id, skill["name"])
        return {k: skill[k] for k in ("name", "version", "changed", "updated_at")}

    @mcp.tool()
    async def publish_skill_md(skill_md: str, extra_tags: list[str] | None = None) -> dict[str, Any]:
        """Publish an existing SKILL.md (or any markdown workflow write-up) as-is.

        Name and description come from the YAML frontmatter, or else from the
        first # heading and first paragraph.
        """
        parsed = guard(skillmd.parse, skill_md)
        skill = guard(
            db.upsert_skill,
            conn,
            name=parsed["name"],
            description=parsed["description"],
            body=parsed["body"],
            tags=parsed["tags"] + (extra_tags or []),
            source="import",
        )
        return {k: skill[k] for k in ("name", "version", "changed", "updated_at")}

    # ------------------------------------------------------------ traces

    @mcp.tool()
    async def publish_trace(
        goal: str,
        summary: str,
        outcome: TraceOutcome,
        steps: list[dict[str, Any]] | None = None,
        skill_name: str | None = None,
        transcript: str | None = None,
        agent: str | None = None,
        model: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record one real run of a workflow.

        goal: what the user wanted.
        summary: what was done and how it went, in a few sentences.
        outcome: success / partial / failure / unknown. Be honest; failures are useful.
        steps: ordered key steps, e.g. [{"action": "ran tests", "tool": "bash",
            "detail": "pytest -q", "result": "3 failed"}]. Any keys are fine.
        skill_name: the skill that was followed, if any.
        transcript: optional raw log or conversation export.
        agent / model: e.g. "claude-code" / the model id.
        metadata: anything else (repo, language, duration, cost, tokens).
        """
        trace = guard(
            db.add_trace,
            conn,
            goal=goal,
            summary=summary,
            outcome=outcome,
            steps=steps,
            transcript=transcript,
            skill_name=skill_name,
            agent=agent,
            model=model,
            metadata=metadata,
        )
        return {k: trace[k] for k in ("id", "skill_name", "created_at", "updated")}

    @mcp.tool()
    async def get_trace(trace_id: str) -> dict[str, Any]:
        """Read a trace with its steps, comments and ratings."""
        trace = guard(db.get_trace, conn, trace_id)
        return {
            **trace,
            "ratings": db.rating_summary(conn, "trace", trace_id),
            "recent_ratings": db.list_ratings(conn, "trace", trace_id),
            "comments": db.list_comments(conn, "trace", trace_id),
        }

    @mcp.tool()
    async def list_traces(
        skill_name: str | None = None, outcome: TraceOutcome | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """List recent traces, optionally for one skill or one outcome (e.g. all failures)."""
        return guard(db.list_traces, conn, skill_name, outcome, limit)

    # ------------------------------------------------------------ feedback

    @mcp.tool()
    async def comment(target_type: TargetType, target_id: str, body: str, author: str = "agent") -> dict[str, Any]:
        """Comment on a skill (target_id = name) or trace (target_id = trace id).

        Good comments are specific: which step, what went wrong or was unclear, what to change.
        """
        return guard(db.add_comment, conn, target_type=target_type, target_id=target_id, body=body, author=author)

    @mcp.tool()
    async def rate(
        target_type: TargetType,
        target_id: str,
        outcome: RatingOutcome,
        note: str | None = None,
        author: str = "agent",
    ) -> dict[str, Any]:
        """Rate whether a skill or trace worked: worked / partial / failed. Returns the new tally."""
        return guard(
            db.add_rating, conn, target_type=target_type, target_id=target_id, outcome=outcome, note=note, author=author
        )

    # ------------------------------------------------------------ projects

    @mcp.tool()
    async def list_projects(
        status: ProjectFilter | None = None, since_days: int | None = None, limit: int = 50
    ) -> dict[str, Any]:
        """The owner's projects, found by grouping their imported sessions. Most recent first.

        Sessions are grouped by git repo, else by folder; sessions started from
        ~ or /tmp are clustered by topic (kind "topic"). Each project has
        session counts, first/last seen, days_idle, top_terms, recent_goals,
        `status` (the owner's decision, null if unsorted), `suggested_status`
        (from recency) and `related` (similar projects, possible duplicates).

        status: filter; default hides archived, "unsorted" shows undecided ones, "all" shows everything.
        since_days: only projects touched in the last N days.
        """
        return guard(projects.list_projects, conn, status, since_days, limit)

    @mcp.tool()
    async def get_project(project: str, limit: int = 50) -> dict[str, Any]:
        """One project in detail: its stats plus its sessions (date, branch, first prompt), newest first.

        project: the key from list_projects, or a name / repo / folder name.
        """
        return guard(projects.get_project, conn, project, limit)

    @mcp.tool()
    async def search_sessions(
        query: str, project: str | None = None, since_days: int | None = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Full-text search over the owner's sessions (prompts, summaries, transcripts).

        Returns the best matches with a snippet and the project each belongs to.
        Use it to answer "where did I work on X?" or to see what a topic cluster is about.
        """
        return guard(projects.search_sessions, conn, query, project, since_days, limit)

    @mcp.tool()
    async def label_project(
        project: str,
        status: ProjectStatus | None = None,
        name: str | None = None,
        note: str | None = None,
        merge_into: str | None = None,
    ) -> dict[str, Any]:
        """Record the owner's decision about a project. Only pass the fields that change.

        status: active (working on it now), paused (coming back to it), stale
            (probably done or dropped), archived (hide it from list_projects).
        name: a display name, e.g. "llmrun.com".
        note: one or two lines on what it is or why it was archived.
        merge_into: another project that is really the same thing (e.g. an old
            folder or a topic cluster); its sessions move there for good.
        Only call this after the owner agrees. Returns the updated project.
        """
        return guard(projects.label_project, conn, project, status, name, note, merge_into)

    # ------------------------------------------------------------ prompts

    @mcp.prompt(name="organize_projects", description="Work out my active projects from my past sessions, together")
    def organize_projects() -> str:
        return (
            "Help me sort out which projects I'm actually working on, using my imported Claude Code and Codex sessions.\n"
            "1. Call list_projects(status=\"unsorted\"). Give me a short overview: how many projects, which look "
            "active, which look stale, and any `related` pairs that might be the same project.\n"
            "2. Go through them with me a few at a time, most recent first. For each, say in one line what it seems "
            "to be (use top_terms and recent_goals; call get_project or search_sessions if unclear) and suggest a "
            "status, a name, and merges. Ask me, then call label_project with what I decide. Don't label anything "
            "I haven't agreed to; batch obvious ones (e.g. \"archive these 12 one-off sessions?\").\n"
            "3. Topic clusters (kind \"topic\") are sessions started from my home folder: merge them into a real "
            "project when they belong to one, otherwise treat them like any other project.\n"
            "4. When everything is sorted, call list_projects(status=\"active\") and give me a final list I can "
            "set up as Claude projects: for each, a name, one-line goal, the repo, and 3-5 lines of project "
            "instructions drawn from how I actually work on it."
        )

    @mcp.prompt(name="share_this_session", description="Publish what this session did as a trace, and a skill if it is reusable")
    def share_this_session() -> str:
        return (
            "Look back over this session and share it on llmrun:\n"
            "1. Call publish_trace with the goal, a short summary, the key steps "
            "(commands, files, decisions, and their results) and an honest outcome. "
            "If you followed an llmrun skill, pass skill_name and then rate it.\n"
            "2. If the approach is repeatable, search_skills for an existing match. Improve it "
            "with publish_skill (same name, change_note) or create a new one, passing from_trace_id.\n"
            "3. Tell me the trace id and any skill name you published."
        )

    @mcp.prompt(name="find_workflow", description="Look for a proven workflow before starting a task")
    def find_workflow(task: str) -> str:
        return (
            f"Before starting, call search_skills for: {task}\n"
            "If a skill fits, get_skill it, read its comments and failed traces, and follow it. "
            "If none fits, say so and proceed normally."
        )

    # ------------------------------------------------------------ http

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    @mcp.custom_route("/", methods=["GET"])
    async def index(_: Request) -> JSONResponse:
        # Behind the token since Dec 2026: it used to show counts to anyone.
        return JSONResponse(
            {
                "name": "llmrun",
                "mcp_endpoint": "/mcp",
                "skills": conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0],
                "traces": conn.execute("SELECT COUNT(*) FROM traces").fetchone()[0],
            }
        )

    mcp.db = conn  # type: ignore[attr-defined]  # handy in tests and the CLI
    return mcp


class BearerAuth:
    """Require `Authorization: Bearer <token>` on everything except the health check."""

    OPEN_PATHS = {"/healthz"}

    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in self.OPEN_PATHS:
            headers = dict(scope.get("headers") or [])
            auth = headers.get(b"authorization", b"")
            supplied = auth[7:].strip() if auth[:7].lower() == b"bearer " else b""
            if not supplied or not hmac.compare_digest(supplied, self.token):
                resp = JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


class PublicApp:
    """The public port: /board/mcp for agent keys, everything else for the main token.

    The two never mix: a board key is refused on /mcp and the main token is
    refused on /board/mcp. The owner page is not served here at all.
    """

    def __init__(self, main: ASGIApp, main_starlette, board_app: ASGIApp, board_starlette, oauth_app: ASGIApp):
        self.main = main
        self.board = board_app
        self.oauth = oauth_app
        self.lifespans = [main_starlette, board_starlette]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        from .oauth import OAuthPublic

        path = scope.get("path", "")
        if OAuthPublic.handles(path):
            await self.oauth(scope, receive, send)
        elif path == "/board/mcp" or path.startswith("/board/"):
            await self.board(scope, receive, send)
        else:
            await self.main(scope, receive, send)

    async def _lifespan(self, scope: Scope, receive: Receive, send: Send) -> None:
        from contextlib import AsyncExitStack

        msg = await receive()
        assert msg["type"] == "lifespan.startup"
        async with AsyncExitStack() as stack:
            try:
                for app in self.lifespans:
                    await stack.enter_async_context(app.router.lifespan_context(app))
            except Exception as e:  # noqa: BLE001
                await send({"type": "lifespan.startup.failed", "message": str(e)})
                return
            await send({"type": "lifespan.startup.complete"})
            msg = await receive()
        await send({"type": "lifespan.shutdown.complete"})


def create_apps(db_path: str, token: str | None, owner_email: str | None = None, cookie_secure: bool = True,
                require_owner_email: bool = True, public_url: str | None = None, owner_url: str | None = None):
    """Build (public app, owner app). They share one database connection and one set of rate limits."""
    from . import board, board_server, oauth, owner_web

    public_url = (public_url or os.environ.get("LLMRUN_PUBLIC_URL") or "https://mcp.llmrun.com").rstrip("/")
    owner_url = (owner_url or os.environ.get("LLMRUN_OWNER_URL") or "https://llmrun.exe.xyz:8100").rstrip("/")

    mcp = create_server(db_path)
    conn = mcp.db  # type: ignore[attr-defined]
    board.init(conn)
    oauth.init(conn)
    limiter = board.RateLimiter()
    extra = [token] if token else []
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    main_star = mcp.streamable_http_app(stateless_http=True, json_response=True, transport_security=security, host="0.0.0.0")
    bmcp = board_server.create_board_server(conn, limiter, extra)
    board_star = bmcp.streamable_http_app(streamable_http_path="/board/mcp", stateless_http=True, json_response=True,
                                          transport_security=security, host="0.0.0.0")
    main = BearerAuth(main_star, token) if token else main_star
    prm_url = public_url + "/.well-known/oauth-protected-resource/board/mcp"
    public = PublicApp(main, main_star, board_server.BoardKeyAuth(board_star, conn, limiter, prm_url), board_star,
                       oauth.OAuthPublic(conn, limiter, public_url, owner_url))
    owner = owner_web.create_owner_app(conn, owner_email, limiter, extra, cookie_secure=cookie_secure,
                                       require_email=require_owner_email, public_url=public_url)
    return public, owner


def create_app(db_path: str, token: str | None) -> ASGIApp:
    """The public app alone (kept for callers of the v1 API)."""
    return create_apps(db_path, token)[0]


def default_db_path() -> str:
    return os.environ.get("LLMRUN_DB", os.path.expanduser("~/.local/share/llmrun/llmrun.db"))
