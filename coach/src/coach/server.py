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

from . import logic, nutrition
from .config import Settings
from .poster import Poster
from .schema import ActivityEvent, MealEvent
from .store import Store, since_days
from .turns import activity_turn, meal_turn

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
        """Days since the last session (and the last strength session - the knee work), this
        week and last week's volume split by type (strength days, cardio minutes, mobility),
        the load trend, the caps plan_week enforces, this week's stored plan and recent notes.
        Call it before saying anything about the athlete's training. The numbers are computed,
        never guess them."""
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
        """Log a session the athlete did that won't arrive by webhook (strength at home, a ride,
        a walk, a class). type: Run, TrailRun, Walk, Hike, Ride, Strength, Yoga, Swim,
        Elliptical, Mobility, Other. date: YYYY-MM-DD, default today. notes: the athlete's own
        words. Refuses duplicates and impossible values."""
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

    # --- nutrition ---------------------------------------------------------------------------

    @mcp.tool()
    def get_nutrition_state(days: int = 7) -> dict:
        """Today's calories and protein so far, the day-by-day pattern of the last `days` days
        (max 14), the targets, and BMR computed from the athlete's stats. Totals are computed
        from the stored meal estimates, never guessed; meals without numbers yet are listed
        as pending. Call it before saying anything about the athlete's eating."""
        days = max(1, min(days, 14))
        now = store.now()
        meals = [m for m in store.meals(since_days(store, days + 1)) if m["start_at"] <= now]
        state = nutrition.nutrition_state(meals, store.get_stats(), now)
        state["meals"] = [
            f"- [{m['id']}] {m['start_at']:%a %b %d %H:%M} {m['meal'] or 'meal'}: {m['description']}"
            + (f" (~{m['kcal']} kcal, {m['protein_g']} g protein)" if m["kcal"] is not None else " (estimate pending)")
            for m in meals[-12:]]
        return state

    @mcp.tool()
    def log_meal(meal: str, description: str, kcal: int, protein_g: int,
                 date: str | None = None) -> str:
        """Log a meal the athlete reported in conversation, with YOUR estimates of its energy
        and protein: honest round numbers from the description (say them in your reply too —
        "about 650 kcal" — never exact-pretending). meal: breakfast, lunch, dinner or snack.
        date: YYYY-MM-DD, default today. Refuses duplicates and impossible values."""
        meal = (meal or "").lower().strip()
        if meal not in ("breakfast", "lunch", "dinner", "snack"):
            raise ToolError("meal must be breakfast, lunch, dinner or snack")
        description = description.strip()
        if not description:
            raise ToolError("empty description")
        if len(description) > 500:
            raise ToolError("description over 500 characters; keep it to what was eaten")
        if not 20 <= kcal <= nutrition.MAX_MEAL_KCAL:
            raise ToolError(f"kcal must be between 20 and {nutrition.MAX_MEAL_KCAL}")
        if not 0 <= protein_g <= nutrition.MAX_MEAL_PROTEIN_G:
            raise ToolError(f"protein_g must be between 0 and {nutrition.MAX_MEAL_PROTEIN_G}")
        today = store.now().date()
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date() if date else today
        except ValueError:
            raise ToolError("date must be YYYY-MM-DD") from None
        if day > today:
            raise ToolError("date is in the future; log things that happened")
        for m in store.meals(since_days(store, 2)):
            if m["start_at"].date() == day and m["description"][:60] == description[:60]:
                raise ToolError(f"already on file: meal {m['id']}, {m['meal'] or 'meal'} on "
                                f"{day:%a %b %d}. Not logged twice; use save_note to add to it.")
        start = store.now() if day == today else datetime(day.year, day.month, day.day, 12, tzinfo=store.tz)
        mid, _ = store.add_meal(meal=meal, description=description, start=start,
                                kcal=kcal, protein_g=protein_g, source="coach")
        return f"logged meal {mid}: {meal}, ~{kcal} kcal, {protein_g} g protein"

    @mcp.tool()
    def set_meal_estimate(meal_id: int, kcal: int, protein_g: int) -> str:
        """Attach YOUR estimates to a meal that arrived by webhook (it is stored with the
        numbers pending, and the day's totals don't count it until you do). kcal 20..4000,
        protein 0..250 g. Call it during the meal review, then say the numbers in your reply."""
        if not 20 <= kcal <= nutrition.MAX_MEAL_KCAL:
            raise ToolError(f"kcal must be between 20 and {nutrition.MAX_MEAL_KCAL}")
        if not 0 <= protein_g <= nutrition.MAX_MEAL_PROTEIN_G:
            raise ToolError(f"protein_g must be between 0 and {nutrition.MAX_MEAL_PROTEIN_G}")
        if not store.set_meal_estimate(meal_id, kcal, protein_g):
            raise ToolError(f"meal {meal_id} not found")
        return f"meal {meal_id} estimated: ~{kcal} kcal, {protein_g} g protein"

    @mcp.tool()
    def get_stats() -> dict:
        """The athlete's body stats and targets (one row): sex, height, weight, age, activity
        level, calorie and protein targets, with BMR computed from them. Read before any
        nutrition advice; update with set_stats when the athlete tells you something new
        (a weigh-in, a target change). If it is empty, ask them and set it."""
        stats = store.get_stats()
        if not stats or not any(v is not None for v in stats.values()):
            return {"stats": None, "note": "no stats on file yet - ask the athlete and set_stats"}
        return {**stats, "bmr_kcal": nutrition.bmr_mifflin(stats.get("sex"), stats.get("weight_kg"),
                                                            stats.get("height_cm"), stats.get("age"))}

    @mcp.tool()
    def set_stats(sex: str | None = None, height_cm: float | None = None, weight_kg: float | None = None,
                  age: int | None = None, activity_level: str | None = None,
                  calorie_target_kcal: int | None = None, protein_target_g: int | None = None) -> dict:
        """Update the athlete's stats; omit anything unchanged. sex: male or female. Units are
        what they say: height_cm, weight_kg (convert for them - 230 lb is 104.3 kg, 6 ft is
        183 cm - and say the conversion in your reply). Targets are agreed in conversation,
        never imposed: propose, let the athlete decide, then store."""
        if sex is not None and sex not in ("male", "female"):
            raise ToolError("sex must be male or female")
        if height_cm is not None and not 100 <= height_cm <= 250:
            raise ToolError("height_cm must be between 100 and 250")
        if weight_kg is not None and not 30 <= weight_kg <= 300:
            raise ToolError("weight_kg must be between 30 and 300")
        if age is not None and not 14 <= age <= 100:
            raise ToolError("age must be between 14 and 100")
        if activity_level is not None and len(activity_level) > 40:
            raise ToolError("activity_level: a short word or two, e.g. 'light'")
        if calorie_target_kcal is not None and not 1200 <= calorie_target_kcal <= 5000:
            raise ToolError("calorie_target_kcal must be between 1200 and 5000 - never below a safe floor")
        if protein_target_g is not None and not 30 <= protein_target_g <= 300:
            raise ToolError("protein_target_g must be between 30 and 300")
        return store.set_stats(sex=sex, height_cm=height_cm, weight_kg=weight_kg, age=age,
                               activity_level=activity_level, calorie_target_kcal=calorie_target_kcal,
                               protein_target_g=protein_target_g)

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
        """The report webhook: an activity or a meal. ?wait=1 holds the response until the
        coach has replied (demo use). Meals carry {"kind": "meal", ...}; anything else (or no
        kind) is an activity, so existing watch integrations keep working unchanged."""
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        kind = body.pop("kind", "activity")
        if kind == "meal":
            try:
                ev = MealEvent.model_validate(body)
            except ValidationError as e:
                return JSONResponse({"error": "invalid meal", "details": json.loads(e.json(include_url=False))},
                                    status_code=422)
            start = ev.start_or_default()
            if start > datetime.now(start.tzinfo) + timedelta(minutes=10):
                return JSONResponse({"error": "start is in the future"}, status_code=422)
            mid, created = await asyncio.to_thread(
                store.add_meal, meal=ev.meal, description=ev.description, start=start,
                kcal=ev.kcal, protein_g=ev.protein_g, source=ev.source, external_id=ev.id)
            if not created:
                return JSONResponse({"status": "duplicate", "meal_id": mid})
            turn = asyncio.to_thread(meal_turn, s, store, poster, mid)
            if request.query_params.get("wait"):
                try:
                    return JSONResponse({"status": "reviewed", "meal_id": mid, "reply": await turn})
                except Exception as e:
                    log.exception("coach turn failed")
                    return JSONResponse({"status": "stored", "meal_id": mid, "error": str(e)}, status_code=502)

            async def meal_background() -> None:
                try:
                    await turn
                except Exception:
                    log.exception("coach turn for meal %s failed", mid)

            t = asyncio.create_task(meal_background())
            tasks.add(t)
            t.add_done_callback(tasks.discard)
            return JSONResponse({"status": "accepted", "meal_id": mid}, status_code=202)
        if kind != "activity":
            return JSONResponse({"error": "kind must be activity or meal"}, status_code=422)
        try:
            ev = ActivityEvent.model_validate(body)
        except ValidationError as e:
            return JSONResponse({"error": "invalid activity", "details": json.loads(e.json(include_url=False))},
                                status_code=422)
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

