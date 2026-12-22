"""The coach turns each sender runs: an event text in, the coach's words out, posted by code."""

from __future__ import annotations

import logging
from pathlib import Path

from . import logic
from .a2a import ask_coach
from .config import Settings
from .poster import Poster
from .store import Store, since_days

log = logging.getLogger(__name__)


def event_names(prompts_dir: Path) -> list[str]:
    return sorted(p.stem for p in (prompts_dir / "events").glob("*.md"))


def render_event(prompts_dir: Path, name: str, **values: str) -> str:
    """prompts/events/<name>.md with {placeholders} filled. Plain replace, so Markdown braces are safe."""
    text = (prompts_dir / "events" / f"{name}.md").read_text().strip()
    for k, v in values.items():
        text = text.replace("{" + k + "}", v)
    return text


def stats_line(a: logic.Activity) -> str:
    bits = [a.name or a.type, f"{round(a.duration_min)} min"]
    if a.distance_km:
        bits.append(f"{a.distance_km:.1f} km")
        if a.is_run and a.distance_km > 0:
            pace = a.duration_min / a.distance_km
            bits.append(f"{int(pace)}:{round((pace % 1) * 60):02d} /km")
    if a.avg_hr:
        bits.append(f"avg HR {a.avg_hr}")
    return "*" + " · ".join(bits) + "*"


def activity_turn(s: Settings, store: Store, poster: Poster, activity_id: int) -> str:
    a = store.activity(activity_id)
    if a is None:
        raise ValueError(f"activity {activity_id} not found")
    text = render_event(s.prompts_dir, "activity", id=str(activity_id),
                        start=f"{a.start:%a %b %d, %H:%M}", today=f"{store.now():%a %b %d}",
                        summary=stats_line(a).strip("*"))
    words = logic.strip_blocks(ask_coach(store, s.a2a_url, s.session, text))
    # Code draws the numbers and the week; the model writes the words under them.
    today = store.now().date()
    acts = store.activities(since_days(store, 35))
    block = logic.week_block(acts, store.week_plan(today), today)
    message = f"{stats_line(a)}\n```\n{block}\n```\n{words}"
    poster.post(message, kind="activity")
    return message


def meal_turn(s: Settings, store: Store, poster: Poster, meal_id: int) -> str:
    """A reported meal becomes a short coach turn: estimate it, log the numbers, say them."""
    m = store.meal(meal_id)
    if m is None:
        raise ValueError(f"meal {meal_id} not found")
    text = render_event(s.prompts_dir, "meal", today=f"{store.now():%A %b %d}",
                        meal=m["meal"] or "meal", description=m["description"],
                        meal_id=str(meal_id))
    reply = ask_coach(store, s.a2a_url, s.session, text)
    message = logic.scrub_scheduled(reply)
    if message != reply:
        log.info("scrubbed the meal reply after generation")
    poster.post(message, kind="meal")
    return message


def scheduled_turn(s: Settings, store: Store, poster: Poster, name: str) -> str:
    """A named event from prompts/events/ (e.g. `morning`), or free text sent as an [event]."""
    now = store.now()
    if name in event_names(s.prompts_dir):
        text = render_event(s.prompts_dir, name, today=f"{now:%A %b %d}")
        kind = name
    else:
        text = name if name.startswith("[event]") else f"[event] {name}"
        kind = "event"
    reply = ask_coach(store, s.a2a_url, s.session, text)
    message = logic.scrub_scheduled(reply)
    if message != reply:
        log.info("scrubbed the %s reply after generation", kind)
    poster.post(message, kind=kind)
    return message
