"""`coach serve`: the MCP tool server (streamable HTTP at /mcp) plus the activity webhook.

kagent reaches the tools through a RemoteMCPServer pointing at http://coach.<ns>:8080/mcp.
POST /event is the webhook: it stores the activity and starts a coach turn about it.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
from datetime import datetime, timedelta

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from . import logic
from .config import Settings
from .poster import Poster
from .schema import ActivityEvent
from .store import Store, since_days
from .turns import activity_turn

log = logging.getLogger(__name__)


class PlannedSession(BaseModel):
    day: str = Field(description="Mon, Tue, Wed, Thu, Fri, Sat or Sun of this week (today or later)")
    kind: str = Field(description="run | strength | mobility | cross")
    minutes: int = Field(description="Planned minutes")
    label: str = Field("", description="Short label, e.g. 'easy', 'long', 'hills'")


def create_server(s: Settings, store: Store, poster: Poster) -> FastMCP:
    mcp = FastMCP(
        "coach",
        host="0.0.0.0",
        port=s.port,
        streamable_http_path="/mcp",
        stateless_http=True,
        # In-cluster only, called by Service DNS name, so the localhost Host-header check is off.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    def recent(days: int = 35) -> list[logic.Activity]:
        return store.activities(since_days(store, days))

    # --- tools -----------------------------------------------------------------------------

    @mcp.tool()
    def get_training_state() -> dict:
        """Days since the last run, this week and last week's volume, the load trend, the caps
        plan_week enforces, this week's stored plan and recent notes. Call it before saying
        anything about the athlete's training. The numbers are computed, never guess them."""
        now = store.now()
        acts = recent(42)
        state = logic.training_state(acts, now)
        state["this_week_plan"] = [p.__dict__ for p in store.week_plan(now.date())]
        state["recent_general_notes"] = [f"{n['created_at'].astimezone(store.tz):%a %b %d}: {n['text']}"
                                         for n in store.loose_notes(since_days(store, 14))]
        return state

    @mcp.tool()
    def get_recent_activities(days: int = 14) -> str:
        """The actual sessions of the last `days` days (max 90), newest first, with ids and notes."""
        days = max(1, min(days, 90))
        acts = sorted(recent(days), key=lambda a: a.start, reverse=True)
        if not acts:
            return f"Nothing in the last {days} days."
        lines = []
        for a in acts:
            km = f", {a.distance_km:.1f} km" if a.distance_km else ""
            hr = f", avg HR {a.avg_hr}" if a.avg_hr else ""
            name = f" \"{a.name}\"" if a.name else ""
            lines.append(f"- [{a.id}] {a.start:%a %b %d %H:%M} {a.type}{name}: {round(a.duration_min)} min{km}{hr}")
            lines += [f"    note: {n}" for n in a.notes]
        return f"Last {days} days, newest first (today is {store.now():%a %b %d}):\n" + "\n".join(lines)

    @mcp.tool()
    def log_activity(type: str, duration_min: float, distance_km: float | None = None,
                     date: str | None = None, notes: str | None = None) -> str:
        """Log a session the athlete did that won't arrive by webhook (strength at home, a walk,
        a class). type: Run, TrailRun, Walk, Hike, Ride, Strength, Yoga, Swim, Other. date:
        YYYY-MM-DD, default today. notes: the athlete's own words. Refuses duplicates and
        impossible values."""
        today = store.now().date()
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date() if date else today
        except ValueError:
            raise ToolError("date must be YYYY-MM-DD") from None
        existing = [a for a in recent(70) if a.start.date() == day]
        why = logic.check_log(type, duration_min, distance_km, day, today, existing)
        if why:
            raise ToolError(f"not logged: {why}")
        start = datetime(day.year, day.month, day.day, 12, tzinfo=store.tz) if day != today \
            else store.now() - timedelta(minutes=duration_min)
        aid, _ = store.add_activity(type=type, start=start, duration_min=duration_min, distance_km=distance_km,
                                    source="coach", notes=notes)
        return f"logged activity {aid}: {type} {round(duration_min)} min on {day:%a %b %d}"

    @mcp.tool()
    def save_note(text: str, activity_id: int | None = None) -> str:
        """Save a dated observation: how a session felt, a niggle, something said today. Tie it
        to an activity id when it is about one. Durable facts go in the workspace files instead."""
        text = text.strip()
        if not text:
            raise ToolError("empty note")
        if len(text) > logic.NOTE_MAX_CHARS:
            raise ToolError(f"note is over {logic.NOTE_MAX_CHARS} characters; keep it to a line or two")
        if activity_id is not None and store.activity(activity_id) is None:
            raise ToolError(f"activity {activity_id} not found")
        nid = store.add_note(text, activity_id)
        return f"saved note {nid}" + (f" on activity {activity_id}" if activity_id else "")

    @mcp.tool()
    def plan_week(sessions: list[PlannedSession]) -> str:
        """Store your plan for the rest of this week (today through Sunday), replacing the last
        one. Code caps it (one run a day, long-run and weekly run caps from recent history, short
        non-run sessions) and draws the week block that is posted above activity reviews. Returns
        the block and what was changed. Never paste or draw the block in a message yourself."""
        today = store.now().date()
        acts = recent(35)
        kept, changes = logic.clamp_week(
            [logic.Planned(p.day, p.kind.lower().strip(), p.minutes, p.label) for p in sessions], acts, today)
        store.put_week_plan(today, kept)
        block = logic.week_block(acts, kept, today)
        changed = "\n".join(f"- {c}" for c in changes) if changes else "- nothing, plan stored as given"
        return f"Stored. Changes made by the caps:\n{changed}\n\nThe block code will post:\n{block}"

    # --- workspace: Claude Code's tool names and wording, scoped to /coach/*.md -----------------

    def path_or_fail(file_path: str) -> str:
        p = logic.workspace_path(file_path)
        if not p:
            raise ToolError("Workspace files are /coach/<name>.md (lowercase letters, digits, - and _).")
        return p

    @mcp.tool(name="Read")
    def read(file_path: str, offset: int | None = None, limit: int | None = None) -> str:
        """Reads a file from the coach's workspace, e.g. /coach/plan.md. Returns the file with
        line numbers (cat -n format). Use Glob to find files."""
        p = path_or_fail(file_path)
        body = store.get_doc(p)
        if body is None:
            raise ToolError(f"File does not exist: {p}")
        return logic.cat_n(body, offset or 1, limit or 2000)

    @mcp.tool(name="Write")
    def write(file_path: str, content: str) -> str:
        """Writes a file in the workspace, overwriting it if it exists (the old version is kept in
        history). Prefer Edit for changes to an existing file; read it first."""
        p = path_or_fail(file_path)
        if len(content) > logic.WORKSPACE_MAX_CHARS:
            raise ToolError(f"Content is over {logic.WORKSPACE_MAX_CHARS} characters; keep workspace files short.")
        if store.get_doc(p) is None and len(store.list_docs()) >= logic.WORKSPACE_MAX_FILES:
            raise ToolError(f"The workspace already has {logic.WORKSPACE_MAX_FILES} files; edit one instead.")
        created = store.put_doc(p, content)
        return (f"File created successfully at: {p}" if created
                else f"The file {p} has been updated successfully.")

    @mcp.tool(name="Edit")
    def edit(file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        """Performs exact string replacement in a workspace file. old_string must match the file
        exactly, including indentation, and be unique; the edit fails otherwise. replace_all:
        true replaces every occurrence instead."""
        p = path_or_fail(file_path)
        body = store.get_doc(p)
        if body is None:
            raise ToolError(f"File does not exist: {p}")
        new_body, err = logic.apply_edit(body, old_string, new_string, replace_all)
        if err:
            raise ToolError(err)
        store.put_doc(p, new_body)
        return f"The file {p} has been updated successfully."

    @mcp.tool(name="Glob")
    def glob(pattern: str = "/coach/*.md") -> str:
        """Lists workspace files matching a glob pattern, e.g. /coach/*.md."""
        pat = pattern if pattern.startswith("/") else f"/coach/{pattern}"
        rows = [d for d in store.list_docs() if fnmatch.fnmatch(d["path"], pat)]
        return "\n".join(f"{d['path']} ({d['chars']} chars, updated {d['updated_at']:%Y-%m-%d})" for d in rows) \
            or "No files found"

    # --- HTTP ------------------------------------------------------------------------------

    tasks: set[asyncio.Task] = set()

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    @mcp.custom_route("/event", methods=["POST"])
    async def event(request: Request) -> JSONResponse:
        """The activity webhook. ?wait=1 holds the response until the coach has replied (demo use)."""
        try:
            ev = ActivityEvent.model_validate(await request.json())
        except ValidationError as e:
            return JSONResponse({"error": "invalid activity", "details": json.loads(e.json(include_url=False))},
                                status_code=422)
        except ValueError:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        start = ev.start_or_default()
        if start > datetime.now(start.tzinfo) + timedelta(minutes=10):
            return JSONResponse({"error": "start is in the future"}, status_code=422)
        aid, created = await asyncio.to_thread(
            store.add_activity, type=ev.type, start=start, duration_min=ev.duration_min,
            distance_km=ev.distance_km, avg_hr=ev.avg_hr, elevation_m=ev.elevation_m, name=ev.name,
            source=ev.source, external_id=ev.id, notes=ev.notes)
        if not created:
            return JSONResponse({"status": "duplicate", "activity_id": aid})
        turn = asyncio.to_thread(activity_turn, s, store, poster, aid)
        if request.query_params.get("wait"):
            try:
                return JSONResponse({"status": "reviewed", "activity_id": aid, "reply": await turn})
            except Exception as e:
                log.exception("coach turn failed")
                return JSONResponse({"status": "stored", "activity_id": aid, "error": str(e)}, status_code=502)

        async def background() -> None:
            try:
                await turn
            except Exception:
                log.exception("coach turn for activity %s failed", aid)

        t = asyncio.create_task(background())
        tasks.add(t)
        t.add_done_callback(tasks.discard)
        return JSONResponse({"status": "accepted", "activity_id": aid}, status_code=202)

    return mcp

