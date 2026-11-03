"""Postgres: the coach's own database inside kagent's Postgres instance (never kagent's schema)."""

from __future__ import annotations

import contextlib
import json
import logging
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from .logic import Activity, Planned, week_start

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    id           serial PRIMARY KEY,
    external_id  text UNIQUE,
    type         text NOT NULL,
    start_at     timestamptz NOT NULL,
    duration_min real NOT NULL,
    distance_km  real,
    avg_hr       int,
    elevation_m  real,
    name         text,
    source       text NOT NULL DEFAULT 'webhook',
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS activities_start ON activities (start_at);
CREATE TABLE IF NOT EXISTS notes (
    id          serial PRIMARY KEY,
    activity_id int REFERENCES activities(id) ON DELETE CASCADE,
    text        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS docs (
    path       text PRIMARY KEY,
    body       text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS docs_history (
    id          serial PRIMARY KEY,
    path        text NOT NULL,
    body        text NOT NULL,
    replaced_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS week_plan (
    week_start date PRIMARY KEY,
    sessions   jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
"""

# One coach turn at a time: the webhook, the CronJob and the Slack bot are separate processes
# writing into the same kagent session.
TURN_LOCK_KEY = 0x636F616368  # "coach"


def ensure_database(url: str) -> None:
    """CREATE DATABASE if missing (it can't run in a transaction, so not part of SCHEMA)."""
    params = conninfo_to_dict(url)
    name = params.get("dbname", "coach")
    admin = make_conninfo(**{**params, "dbname": "kagent"})
    for attempt in range(30):
        try:
            with psycopg.connect(admin, autocommit=True) as c:
                if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
                    c.execute(f'CREATE DATABASE "{name}"')
                    log.info("created database %s", name)
            return
        except psycopg.OperationalError as e:
            log.warning("postgres not ready (%s), retrying", str(e).strip().splitlines()[0])
            time.sleep(min(2 + attempt, 10))
    raise RuntimeError("postgres never became ready")


class Store:
    def __init__(self, url: str, tz: ZoneInfo):
        self.url = url
        self.tz = tz

    def conn(self) -> psycopg.Connection:
        return psycopg.connect(self.url, row_factory=dict_row, autocommit=True)

    def migrate(self) -> None:
        with self.conn() as c:
            c.execute(SCHEMA)

    def now(self) -> datetime:
        return datetime.now(self.tz)

    # --- activities -------------------------------------------------------------------------

    def add_activity(self, *, type: str, start: datetime, duration_min: float, distance_km=None,
                     avg_hr=None, elevation_m=None, name=None, source="webhook", external_id=None,
                     notes: str | None = None) -> tuple[int, bool]:
        """Insert; returns (id, created). A known external_id returns the existing row."""
        with self.conn() as c:
            if external_id:
                row = c.execute("SELECT id FROM activities WHERE external_id = %s", (external_id,)).fetchone()
                if row:
                    return row["id"], False
            row = c.execute(
                """INSERT INTO activities (external_id, type, start_at, duration_min, distance_km, avg_hr,
                                           elevation_m, name, source)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (external_id, type, start, duration_min, distance_km, avg_hr, elevation_m, name, source),
            ).fetchone()
            if notes:
                c.execute("INSERT INTO notes (activity_id, text) VALUES (%s, %s)", (row["id"], notes))
            return row["id"], True

    def activities(self, since: datetime) -> list[Activity]:
        with self.conn() as c:
            rows = c.execute(
                """SELECT a.*, coalesce(array_agg(n.text ORDER BY n.id) FILTER (WHERE n.id IS NOT NULL), '{}') AS notes
                   FROM activities a LEFT JOIN notes n ON n.activity_id = a.id
                   WHERE a.start_at >= %s GROUP BY a.id ORDER BY a.start_at""", (since,)).fetchall()
        return [Activity(type=r["type"], start=r["start_at"].astimezone(self.tz), duration_min=r["duration_min"],
                         distance_km=r["distance_km"], id=r["id"], name=r["name"], avg_hr=r["avg_hr"],
                         notes=list(r["notes"])) for r in rows]

    def activity(self, id: int) -> Activity | None:
        acts = [a for a in self.activities(datetime(1970, 1, 1, tzinfo=self.tz)) if a.id == id]
        return acts[0] if acts else None

    def add_note(self, text: str, activity_id: int | None) -> int:
        with self.conn() as c:
            return c.execute("INSERT INTO notes (activity_id, text) VALUES (%s, %s) RETURNING id",
                             (activity_id, text)).fetchone()["id"]

    def loose_notes(self, since: datetime) -> list[dict]:
        with self.conn() as c:
            return c.execute("SELECT id, text, created_at FROM notes WHERE activity_id IS NULL AND created_at >= %s "
                             "ORDER BY id", (since,)).fetchall()

    def reset_activities(self) -> None:
        with self.conn() as c:
            c.execute("TRUNCATE notes, activities, week_plan RESTART IDENTITY")

    # --- week plan --------------------------------------------------------------------------

    def put_week_plan(self, today: date, sessions: list[Planned]) -> None:
        with self.conn() as c:
            c.execute("""INSERT INTO week_plan (week_start, sessions) VALUES (%s, %s)
                         ON CONFLICT (week_start) DO UPDATE SET sessions = EXCLUDED.sessions, updated_at = now()""",
                      (week_start(today), json.dumps([s.__dict__ for s in sessions])))

    def week_plan(self, today: date) -> list[Planned]:
        with self.conn() as c:
            row = c.execute("SELECT sessions FROM week_plan WHERE week_start = %s", (week_start(today),)).fetchone()
        return [Planned(**s) for s in row["sessions"]] if row else []

    # --- workspace --------------------------------------------------------------------------

    def get_doc(self, path: str) -> str | None:
        with self.conn() as c:
            row = c.execute("SELECT body FROM docs WHERE path = %s", (path,)).fetchone()
        return row["body"] if row else None

    def put_doc(self, path: str, body: str) -> bool:
        """Write a doc, keeping the previous body in docs_history. Returns True if it was new."""
        with self.conn() as c, c.transaction():
            old = c.execute("SELECT body FROM docs WHERE path = %s FOR UPDATE", (path,)).fetchone()
            if old:
                c.execute("INSERT INTO docs_history (path, body) VALUES (%s, %s)", (path, old["body"]))
            c.execute("""INSERT INTO docs (path, body) VALUES (%s, %s)
                         ON CONFLICT (path) DO UPDATE SET body = EXCLUDED.body, updated_at = now()""", (path, body))
            return old is None

    def list_docs(self) -> list[dict]:
        with self.conn() as c:
            return c.execute("SELECT path, length(body) AS chars, updated_at FROM docs ORDER BY path").fetchall()

    def seed_workspace(self, seed_dir: Path, force: bool = False) -> int:
        """Load the workspace templates when the docs table is empty (or always, with force)."""
        if not seed_dir.is_dir():
            log.warning("no workspace seed dir at %s", seed_dir)
            return 0
        if not force and self.list_docs():
            return 0
        n = 0
        for f in sorted(seed_dir.glob("*.md")):
            self.put_doc(f"/coach/{f.name}", f.read_text())
            n += 1
        log.info("seeded %d workspace files from %s", n, seed_dir)
        return n

    # --- one turn at a time ------------------------------------------------------------------

    @contextlib.contextmanager
    def turn_lock(self, wait_s: int = 900):
        c = psycopg.connect(self.url, autocommit=True)
        try:
            deadline = time.monotonic() + wait_s
            while not c.execute("SELECT pg_try_advisory_lock(%s)", (TURN_LOCK_KEY,)).fetchone()[0]:
                if time.monotonic() > deadline:
                    raise TimeoutError("another coach turn has held the session for too long")
                time.sleep(1)
            yield
        finally:
            c.close()  # closing the session releases the advisory lock


def since_days(store: Store, days: int) -> datetime:
    d = store.now().date() - timedelta(days=days)
    return datetime(d.year, d.month, d.day, tzinfo=store.tz)
