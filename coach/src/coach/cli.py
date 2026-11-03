"""coach <mode>: one image, one entry point; each Deployment / CronJob picks a mode.

  serve                MCP tools + POST /event webhook (the coach Deployment)
  send-event <name>    a scheduled turn: prompts/events/<name>.md, or free text (the CronJob)
  chat <text>          talk to the coach as the athlete, print the reply (no Slack needed)
  slack                Slack Socket Mode bot (only deployed when Slack tokens are configured)
  seed [file|-]        replace activities with demo history (JSON list, see demo-data/)
  memory               print the latest compaction summary of the session
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, time, timedelta

import psycopg

from . import config
from .a2a import ask_coach
from .poster import Poster
from .store import Store, ensure_database
from .turns import scheduled_turn


def _store(s: config.Settings) -> Store:
    ensure_database(s.database_url)
    store = Store(s.database_url, s.tz)
    store.migrate()
    return store


def seed(store: Store, rows: list[dict], reset_workspace: bool, seed_dir) -> int:
    """Rows use `days_ago` + `time` (HH:MM, athlete timezone) instead of `start`, so the demo
    history always ends in the last few days."""
    store.reset_activities()
    today = store.now().date()
    for r in rows:
        d = today - timedelta(days=int(r["days_ago"]))
        hh, mm = (int(x) for x in r.get("time", "07:00").split(":"))
        start = datetime.combine(d, time(hh, mm), tzinfo=store.tz)
        store.add_activity(type=r.get("type", "Run"), start=start, duration_min=r["duration_min"],
                           distance_km=r.get("distance_km"), avg_hr=r.get("avg_hr"), name=r.get("name"),
                           source="demo", notes=r.get("notes"))
    if reset_workspace:
        store.seed_workspace(seed_dir, force=True)
    return len(rows)


def memory(s: config.Settings) -> int:
    with psycopg.connect(s.kagent_database_url) as c:
        rows = c.execute("SELECT created_at, data::jsonb FROM event WHERE session_id = %s ORDER BY created_at",
                         (s.session,)).fetchall()
    comps = []
    for created, ev in rows:
        comp = (ev.get("actions") or {}).get("compaction")
        if comp and comp.get("compacted_content"):
            text = "\n".join(p.get("text", "") for p in comp["compacted_content"].get("parts") or [])
            comps.append((created, text))
    print(f"session {s.session!r}: {len(rows)} events, {len(comps)} compactions")
    if comps:
        created, text = comps[-1]
        print(f"\nlatest compaction ({created:%Y-%m-%d %H:%M} UTC):\n\n{text}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    p = argparse.ArgumentParser(prog="coach", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="mode", required=True)
    sub.add_parser("serve")
    ev = sub.add_parser("send-event")
    ev.add_argument("text", help="event name from prompts/events/ (e.g. morning) or free text")
    ch = sub.add_parser("chat")
    ch.add_argument("text")
    sub.add_parser("slack")
    sd = sub.add_parser("seed")
    sd.add_argument("file", nargs="?", default="-")
    sd.add_argument("--reset-workspace", action="store_true", help="also reload plan.md/athlete.md templates")
    sub.add_parser("memory")
    a = p.parse_args(argv)
    s = config.load()

    if a.mode == "memory":
        return memory(s)
    store = _store(s)
    if a.mode == "serve":
        from .server import create_server

        store.seed_workspace(s.workspace_seed_dir)
        create_server(s, store, Poster(s)).run(transport="streamable-http")
    elif a.mode == "send-event":
        scheduled_turn(s, store, Poster(s), a.text)
    elif a.mode == "chat":
        print(ask_coach(store, s.a2a_url, s.session, a.text))
    elif a.mode == "slack":
        from .slack_bot import run

        run(s, store)
    elif a.mode == "seed":
        if a.file == "-":
            rows = json.load(sys.stdin)
        else:
            with open(a.file) as f:
                rows = json.load(f)
        n = seed(store, rows, a.reset_workspace, s.workspace_seed_dir)
        print(f"seeded {n} activities" + (" and reset the workspace" if a.reset_workspace else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
