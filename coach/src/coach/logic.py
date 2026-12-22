"""Pure logic: the arithmetic and the guarantees the model doesn't get to decide.

Everything here is a plain function over plain data, so it is unit-tested without a database or
a model. The MCP tools in server.py are thin wrappers around these.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

RUN_TYPES = {"Run", "TrailRun", "VirtualRun"}
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# Caps enforced in code, whatever the model asks for.
MAX_SESSION_MIN = 600  # log_activity: nothing longer than 10 h
MAX_DISTANCE_KM = 200
MAX_BACKDATE_DAYS = 60
MAX_NON_RUN_PLAN_MIN = 90  # plan_week: a planned strength / mobility / cross session
MAX_SESSIONS_PER_DAY = 2
MIN_PLANNED_RUN_MIN = 10  # a run trimmed below this is dropped instead
LONG_RUN_STEP_MIN = 15  # the longest planned run may exceed the longest recent run by this much
WEEKLY_RUN_GROWTH = 1.10  # weekly run minutes may grow 10% over the biggest of the last 3 weeks
FLOOR_LONG_RUN_MIN = 30  # caps never go below these, so a beginner can still plan something
FLOOR_WEEKLY_RUN_MIN = 60
NOTE_MAX_CHARS = 500


@dataclass
class Activity:
    type: str
    start: datetime  # timezone-aware, already in the athlete's timezone
    duration_min: float
    distance_km: float | None = None
    id: int | None = None
    name: str | None = None
    avg_hr: int | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def is_run(self) -> bool:
        return self.type in RUN_TYPES


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _week_totals(acts: list[Activity], start: date) -> dict:
    end = start + timedelta(days=7)
    wk = [a for a in acts if start <= a.start.date() < end]
    runs = [a for a in wk if a.is_run]
    return {
        "sessions": len(wk),
        "runs": len(runs),
        "run_min": round(sum(a.duration_min for a in runs)),
        "total_min": round(sum(a.duration_min for a in wk)),
        "run_km": round(sum(a.distance_km or 0 for a in runs), 1),
        "longest_run_min": round(max((a.duration_min for a in runs), default=0)),
        "strength_sessions": sum(1 for a in wk if a.type in ("Strength", "Yoga")),
        "strength_min": round(sum(a.duration_min for a in wk if a.type in ("Strength", "Yoga"))),
        "cardio_min": round(sum(a.duration_min for a in wk
                                if a.type in ("Ride", "Swim", "Elliptical", "Walk", "Hike"))),
        "mobility_sessions": sum(1 for a in wk if a.type == "Mobility"),
    }


def caps(acts: list[Activity], today: date) -> dict:
    """The limits plan_week enforces, from what actually happened (not from the plan file)."""
    this_monday = week_start(today)
    prior = [_week_totals(acts, this_monday - timedelta(days=7 * i)) for i in (1, 2, 3)]
    recent_runs = [a for a in acts if a.is_run and today - timedelta(days=28) <= a.start.date() <= today]
    longest_4w = max((a.duration_min for a in recent_runs), default=0)
    return {
        "long_run_cap_min": round(max(FLOOR_LONG_RUN_MIN, longest_4w + LONG_RUN_STEP_MIN)),
        "weekly_run_cap_min": round(max(FLOOR_WEEKLY_RUN_MIN,
                                        WEEKLY_RUN_GROWTH * max(w["run_min"] for w in prior))),
        "non_run_cap_min": MAX_NON_RUN_PLAN_MIN,
        "sessions_per_day": MAX_SESSIONS_PER_DAY,
    }


def training_state(acts: list[Activity], now: datetime) -> dict:
    """Deterministic numbers the coach must never guess: gaps, weekly volume, load trend."""
    today = now.date()
    this_monday = week_start(today)
    runs = sorted((a for a in acts if a.is_run and a.start <= now), key=lambda a: a.start)
    last_run = runs[-1] if runs else None
    last_any = max((a for a in acts if a.start <= now), key=lambda a: a.start, default=None)
    strength = sorted((a for a in acts if a.type in ("Strength", "Yoga") and a.start <= now),
                      key=lambda a: a.start)
    last_strength = strength[-1] if strength else None

    acute = sum(a.duration_min for a in acts if today - timedelta(days=7) < a.start.date() <= today)
    chronic_week = sum(a.duration_min for a in acts
                       if today - timedelta(days=28) < a.start.date() <= today) / 4
    ratio = round(acute / chronic_week, 2) if chronic_week else None
    if ratio is None:
        trend = "no history"
    elif ratio > 1.3:
        trend = "spiking: last 7 days well above the 4-week average"
    elif ratio < 0.7:
        trend = "dropping: last 7 days well below the 4-week average"
    else:
        trend = "steady"

    def describe(a: Activity | None) -> str | None:
        if a is None:
            return None
        km = f", {a.distance_km:.1f} km" if a.distance_km else ""
        return f"{a.type} {a.start:%a %b %d}, {round(a.duration_min)} min{km}"

    return {
        "today": f"{today:%A %Y-%m-%d}",
        "days_since_last_run": (today - last_run.start.date()).days if last_run else None,
        "last_run": describe(last_run),
        "days_since_any_session": (today - last_any.start.date()).days if last_any else None,
        "days_since_strength": (today - last_strength.start.date()).days if last_strength else None,
        "last_session": describe(last_any),
        "this_week_so_far": {"from": f"{this_monday:%a %b %d}", **_week_totals(acts, this_monday)},
        "last_week": _week_totals(acts, this_monday - timedelta(days=7)),
        "load": {"last_7d_min": round(acute), "avg_week_last_28d_min": round(chronic_week),
                 "ratio": ratio, "trend": trend},
        "caps": caps(acts, today),
    }


# --- plan_week ---------------------------------------------------------------------------------

@dataclass
class Planned:
    day: str  # Mon..Sun
    kind: str  # run | strength | mobility | cross
    minutes: int
    label: str = ""


PLAN_KINDS = {"run", "strength", "mobility", "cross"}


def clamp_week(sessions: list[Planned], acts: list[Activity], today: date) -> tuple[list[Planned], list[str]]:
    """Cap a proposed plan for the rest of this week. Returns (kept sessions, what changed).

    Rules, in order: today and later only; known kinds; at most 2 sessions and one run a day;
    non-run sessions <= 60 min; each run <= the long-run cap; this week's run minutes (done +
    planned) <= the weekly run cap, trimming later runs first.
    """
    c = caps(acts, today)
    changes: list[str] = []
    today_idx = today.weekday()
    done_run_min = _week_totals(acts, week_start(today))["run_min"]
    budget = c["weekly_run_cap_min"] - done_run_min

    kept: list[Planned] = []
    per_day: dict[str, list[Planned]] = {}
    for s in sorted(sessions, key=lambda s: DAYS.index(s.day) if s.day in DAYS else 99):
        tag = f"{s.day} {s.kind} {s.minutes} min"
        if s.day not in DAYS:
            changes.append(f"dropped {tag}: day must be one of {', '.join(DAYS)}")
            continue
        if DAYS.index(s.day) < today_idx:
            changes.append(f"dropped {tag}: that day is already past")
            continue
        if s.kind not in PLAN_KINDS:
            changes.append(f"dropped {tag}: kind must be one of {', '.join(sorted(PLAN_KINDS))}")
            continue
        if s.minutes <= 0:
            changes.append(f"dropped {tag}: minutes must be positive")
            continue
        day = per_day.setdefault(s.day, [])
        if len(day) >= MAX_SESSIONS_PER_DAY:
            changes.append(f"dropped {tag}: at most {MAX_SESSIONS_PER_DAY} sessions a day")
            continue
        if s.kind == "run" and any(p.kind == "run" for p in day):
            changes.append(f"dropped {tag}: one run a day")
            continue
        minutes = s.minutes
        if s.kind != "run" and minutes > c["non_run_cap_min"]:
            minutes = c["non_run_cap_min"]
            changes.append(f"{tag}: capped to {minutes} min")
        kept_s = Planned(s.day, s.kind, minutes, s.label)
        day.append(kept_s)
        kept.append(kept_s)

    for s in kept:
        if s.kind == "run" and s.minutes > c["long_run_cap_min"]:
            changes.append(f"{s.day} run {s.minutes} min: capped to {c['long_run_cap_min']} min "
                           f"(longest run in the last 4 weeks + {LONG_RUN_STEP_MIN})")
            s.minutes = c["long_run_cap_min"]

    # Weekly run budget: walk the runs in day order; the later ones get trimmed first.
    runs = [s for s in kept if s.kind == "run"]
    total = sum(s.minutes for s in runs)
    for s in reversed(runs):
        if total <= budget:
            break
        over = total - budget
        new = s.minutes - over
        if new < MIN_PLANNED_RUN_MIN:
            changes.append(f"dropped {s.day} run {s.minutes} min: over the weekly run cap "
                           f"({c['weekly_run_cap_min']} min incl. {done_run_min} done)")
            kept.remove(s)
            total -= s.minutes
        else:
            changes.append(f"{s.day} run {s.minutes} min: trimmed to {new} min to fit the weekly run cap "
                           f"({c['weekly_run_cap_min']} min incl. {done_run_min} done)")
            total -= s.minutes - new
            s.minutes = new
    return kept, changes


def week_block(acts: list[Activity], planned: list[Planned], today: date) -> str:
    """The week as text, drawn by code: done sessions (✓) then the plan from today on (○)."""
    monday = week_start(today)
    rows = []
    for a in sorted((a for a in acts if monday <= a.start.date() <= today), key=lambda a: a.start):
        km = f" · {a.distance_km:.1f} km" if a.distance_km else ""
        rows.append((a.start.weekday(), 0, f"✓ {DAYS[a.start.weekday()]}  {a.type} {round(a.duration_min)} min{km}"))
    for p in planned:
        i = DAYS.index(p.day)
        if i < today.weekday():
            continue
        if i == today.weekday() and any(a.start.date() == today and (a.is_run == (p.kind == "run"))
                                        for a in acts):
            continue  # done today already; the ✓ row stands for it
        label = f" ({p.label})" if p.label else ""
        rows.append((i, 1, f"○ {p.day}  {p.kind} {p.minutes} min{label}"))
    rows.sort()

    def _done_today(kind: str) -> bool:
        """A planned kind counts as done if a matching session happened today."""
        for a in acts:
            if a.start.date() != today:
                continue
            if kind == "run" and a.is_run:
                return True
            if kind == "strength" and a.type in ("Strength", "Yoga"):
                return True
            if kind == "mobility" and a.type in ("Mobility", "Yoga"):
                return True
            if kind == "cross" and not a.is_run and a.type not in ("Strength", "Mobility"):
                return True
        return False

    done_total = _week_totals(acts, monday)["total_min"]
    plan_total = sum(p.minutes for p in planned
                     if DAYS.index(p.day) >= today.weekday() and not
                     (DAYS.index(p.day) == today.weekday() and _done_today(p.kind)))
    lines = [f"Week of {monday:%b %d}"] + [r[2] for r in rows]
    lines.append(f"Exercise: {done_total} min done, {done_total + plan_total} min with the plan")
    return "\n".join(lines)


# --- log_activity guarantees ---------------------------------------------------------------------

LOGGABLE_TYPES = {"Run", "TrailRun", "VirtualRun", "Walk", "Hike", "Ride", "Strength", "Yoga", "Swim",
                  "Elliptical", "Mobility", "Other"}


def check_log(type_: str, duration_min: float, distance_km: float | None, day: date, today: date,
              existing: list[Activity]) -> str | None:
    """Why a log_activity call must be refused, or None if it may be written."""
    if type_ not in LOGGABLE_TYPES:
        return f"type must be one of {', '.join(sorted(LOGGABLE_TYPES))}"
    if not 0 < duration_min <= MAX_SESSION_MIN:
        return f"duration_min must be between 1 and {MAX_SESSION_MIN}"
    if distance_km is not None and not 0 <= distance_km <= MAX_DISTANCE_KM:
        return f"distance_km must be between 0 and {MAX_DISTANCE_KM}"
    if day > today:
        return "date is in the future; log things that happened"
    if (today - day).days > MAX_BACKDATE_DAYS:
        return f"date is more than {MAX_BACKDATE_DAYS} days ago"
    for a in existing:
        if a.start.date() == day and a.type == type_ and abs(a.duration_min - duration_min) <= 5:
            return (f"already on file: activity {a.id}, {a.type} {round(a.duration_min)} min on "
                    f"{day:%a %b %d}. Not logged twice; use save_note to add to it.")
    return None


# --- workspace (Read / Write / Edit) ------------------------------------------------------------

WORKSPACE_ROOT = "/coach"
WORKSPACE_MAX_CHARS = 20_000
WORKSPACE_MAX_FILES = 20
_PATH_RE = re.compile(r"^/coach/[a-z0-9][a-z0-9_-]{0,40}\.md$")


def workspace_path(path: str) -> str | None:
    """Normalise a workspace path; None if it's outside the workspace or not a simple .md name."""
    p = path.strip()
    if not p.startswith("/"):
        p = f"{WORKSPACE_ROOT}/{p}"
    return p if _PATH_RE.match(p) else None


def cat_n(body: str, offset: int = 1, limit: int = 2000) -> str:
    lines = body.split("\n")
    start = max(offset, 1)
    out = [f"{i:6d}\t{line}" for i, line in enumerate(lines[start - 1:start - 1 + limit], start)]
    return "\n".join(out)


def apply_edit(body: str, old: str, new: str, replace_all: bool = False) -> tuple[str | None, str | None]:
    """Claude Code's Edit semantics. Returns (new body, None) or (None, error)."""
    if old == new:
        return None, "No changes to make: old_string and new_string are exactly the same."
    n = body.count(old)
    if n == 0:
        return None, f"String to replace not found in file.\nString: {old}"
    if n > 1 and not replace_all:
        return None, (f"Found {n} matches of the string to replace, but replace_all is false. To replace "
                      "all occurrences, set replace_all to true. To replace only one occurrence, please "
                      f"provide more context to uniquely identify the instance.\nString: {old}")
    out = body.replace(old, new) if replace_all else body.replace(old, new, 1)
    if len(out) > WORKSPACE_MAX_CHARS:
        return None, f"File would exceed {WORKSPACE_MAX_CHARS} characters; keep workspace files short."
    return out, None


# --- post-generation scrub ---------------------------------------------------------------------

_CLOCK_RE = re.compile(r"\b(?:at |by )?\d{1,2}:\d{2}(?:\s?[ap]\.?m\.?)?\b", re.IGNORECASE)
_BANNED_RE = re.compile(r"(?i)\b(streak[- ]?\w*|you missed|back on track)\b")
_BLOCK_LINE_RE = re.compile(r"^\s*(Week of [A-Z][a-z]{2} \d{2}|[✓○] (Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b.*|"
                            r"(Running|Exercise): \d+ min done.*)\s*$")
_SPACES_RE = re.compile(r"[ \t]{2,}")
_SPACE_PUNCT_RE = re.compile(r" ([,.?;:])")


def strip_blocks(message: str) -> str:
    """Remove any week block the model pasted: code posts the block, the model writes words."""
    lines = [ln for ln in message.split("\n") if not _BLOCK_LINE_RE.match(ln)]
    text = "\n".join(lines)
    text = re.sub(r"```\s*```", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def scrub_scheduled(message: str) -> str:
    """For scheduled messages (the morning check-in): no clock times (the model parrots the
    cron time from the event text), no scorekeeping words, no exclamation marks. Enforced
    after generation because instructions alone don't hold every time."""
    out = strip_blocks(message)
    out = _CLOCK_RE.sub("", out)
    out = _BANNED_RE.sub("", out)
    out = out.replace("!", ".")
    out = _SPACES_RE.sub(" ", out)
    out = _SPACE_PUNCT_RE.sub(r"\1", out)
    return "\n".join(line.strip() for line in out.split("\n")).strip()
