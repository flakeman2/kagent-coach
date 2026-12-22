"""coach <mode>: one image, one entry point; each Deployment / CronJob picks a mode.

  serve                MCP tools + POST /event webhook (the coach Deployment)
  send-event <name>    a scheduled turn: prompts/events/<name>.md, or free text (the CronJob)
  chat <text>          talk to the coach as the athlete, print the reply (no Slack needed)
  telegram             Telegram bot: chat from the phone, replies + scheduled posts (a Deployment)
  slack                Slack Socket Mode bot (only deployed when Slack tokens are configured)
  seed [file|-]        replace activities with demo history (JSON list, see demo-data/)
  memory               print the session's transcript, read back over the gateway
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, time, timedelta

from . import config
from .a2a import ask_coach, list_turns, reply_text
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


USAGE_EXT = "https://kagent.dev/extensions/usage/v1"
RECENT_TURNS = 3


def _fmt_ts(ts: str | None) -> str:
    return (ts or "").replace("T", " ")[:16]


def _user_text(task: dict) -> str:
    return "".join(p.get("text", "") for m in task.get("history") or [] if m.get("role") == "ROLE_USER"
                   for p in m.get("parts") or []).strip()


def memory(s: config.Settings) -> int:
    """Print the session's two-way transcript, read back over the A2A gateway.

    kagent 1.0 keeps the ADK-level session (tool calls, compaction summaries) in
    a SQLite DB inside the actor's sandbox; nothing outside the actor can read
    it - the controller's SessionService exposes no event access. What it does
    serve, over the same gateway the senders talk to, is the A2A projection of
    every turn (ListTasks with artifacts): what the athlete/webhook/check-in
    said and what the coach replied, plus per-turn token usage.
    """
    turns = list_turns(s.a2a_url, s.session)
    print(f"session {s.session}: {len(turns)} turn(s)")
    if not turns:
        print("no turns yet - send something first (coach chat, a check-in, or a webhook event)")
        return 0
    for i, t in enumerate(turns, 1):
        usage = (t.get("metadata") or {}).get(USAGE_EXT) or {}
        user = _user_text(t)
        head = user.splitlines()[0][:58] if user else ""
        print(f"  {i:>3}. {_fmt_ts((t.get('status') or {}).get('timestamp'))}"
              f"  {(usage.get('totalTokens') or 0):>7} tok  {head}")
    print(f"\nlast {min(RECENT_TURNS, len(turns))} exchange(s):")
    for t in turns[-RECENT_TURNS:]:
        ts = _fmt_ts((t.get("status") or {}).get("timestamp"))
        print(f"\n{ts}  athlete: {_user_text(t)}")
        reply = reply_text(t)
        if reply:
            print(f"{ts}  coach:   {reply}")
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
    sub.add_parser("telegram")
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
    elif a.mode == "telegram":
        from .telegram_bot import run

        run(s, store)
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
