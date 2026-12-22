from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from coach import logic
from coach.logic import Activity, Planned

TZ = ZoneInfo("America/New_York")
TODAY = date(2026, 11, 4)  # a Wednesday
NOW = datetime(2026, 11, 4, 9, 0, tzinfo=TZ)


def run(days_ago: int, minutes: float, km: float | None = None, type_: str = "Run", id_: int | None = None):
    d = TODAY - timedelta(days=days_ago)
    return Activity(type=type_, start=datetime(d.year, d.month, d.day, 7, 0, tzinfo=TZ), duration_min=minutes,
                    distance_km=km, id=id_)


# Three prior weeks of 120 / 150 / 100 run minutes, longest run 70.
HISTORY = [
    run(23, 50), run(21, 70),  # week of Oct 12: 120
    run(16, 40), run(15, 40), run(14, 70),  # week of Oct 19: 150
    run(9, 40), run(7, 60),  # week of Oct 26: 100
    run(1, 30),  # Tue this week
]


def test_training_state_numbers():
    s = logic.training_state(HISTORY, NOW)
    assert s["days_since_last_run"] == 1
    assert s["this_week_so_far"]["run_min"] == 30
    assert s["last_week"]["run_min"] == 100
    assert s["caps"]["long_run_cap_min"] == 70 + logic.LONG_RUN_STEP_MIN
    assert s["caps"]["weekly_run_cap_min"] == round(150 * 1.10)


def test_training_state_empty_history():
    s = logic.training_state([], NOW)
    assert s["days_since_last_run"] is None
    assert s["load"]["trend"] == "no history"
    assert s["caps"]["weekly_run_cap_min"] == logic.FLOOR_WEEKLY_RUN_MIN


def test_clamp_drops_past_days_and_second_run():
    kept, changes = logic.clamp_week(
        [Planned("Mon", "run", 30), Planned("Thu", "run", 40), Planned("Thu", "run", 20)], HISTORY, TODAY)
    assert [(p.day, p.minutes) for p in kept] == [("Thu", 40)]
    assert any("already past" in c for c in changes)
    assert any("one run a day" in c for c in changes)


def test_clamp_caps_long_run_and_weekly_total():
    # long run cap 85; weekly cap 165 with 30 done -> 135 left for the plan.
    kept, changes = logic.clamp_week(
        [Planned("Thu", "run", 60), Planned("Sat", "run", 120), Planned("Sun", "strength", 90)], HISTORY, TODAY)
    by_day = {p.day: p for p in kept}
    assert by_day["Sun"].minutes == logic.MAX_NON_RUN_PLAN_MIN
    assert by_day["Sat"].minutes == 135 - 60  # capped to 85, then trimmed to fit the weekly cap
    assert sum(p.minutes for p in kept if p.kind == "run") + 30 <= 165
    assert any("weekly run cap" in c for c in changes)


def test_clamp_rejects_unknown_kind():
    kept, changes = logic.clamp_week([Planned("Fri", "intervals", 30)], HISTORY, TODAY)
    assert kept == [] and "kind must be" in changes[0]


def test_week_block_is_drawn_by_code():
    block = logic.week_block(HISTORY, [Planned("Sat", "run", 75, "long")], TODAY)
    assert block.splitlines()[0] == "Week of Nov 02"
    assert "✓ Tue  Run 30 min" in block
    assert "○ Sat  run 75 min (long)" in block
    assert block.splitlines()[-1] == "Exercise: 30 min done, 105 min with the plan"


def test_check_log_refuses_duplicates_and_nonsense():
    existing = [run(0, 25, type_="Strength", id_=9)]
    assert "already on file" in logic.check_log("Strength", 27, None, TODAY, TODAY, existing)
    assert "future" in logic.check_log("Run", 30, 5, TODAY + timedelta(days=1), TODAY, [])
    assert "duration_min" in logic.check_log("Run", 900, None, TODAY, TODAY, [])
    assert "type must be" in logic.check_log("Marathon", 30, None, TODAY, TODAY, [])
    assert logic.check_log("Walk", 30, 2.5, TODAY, TODAY, existing) is None


def test_workspace_paths_are_scoped():
    assert logic.workspace_path("/coach/plan.md") == "/coach/plan.md"
    assert logic.workspace_path("plan.md") == "/coach/plan.md"
    for bad in ("/etc/passwd", "/coach/../x.md", "/coach/sub/x.md", "/coach/plan.txt"):
        assert logic.workspace_path(bad) is None


def test_edit_semantics():
    body = "a\nb\nb\n"
    assert logic.apply_edit(body, "a", "z") == ("z\nb\nb\n", None)
    assert "Found 2 matches" in logic.apply_edit(body, "b", "c")[1]
    assert logic.apply_edit(body, "b", "c", replace_all=True)[0] == "a\nc\nc\n"
    assert "not found" in logic.apply_edit(body, "q", "r")[1]


def test_cat_n():
    assert logic.cat_n("x\ny") == "     1\tx\n     2\ty"


def test_scrub_removes_clock_times_and_pasted_blocks():
    msg = ("Today at 06:30: 40 min easy! Keep the streak going.\n"
           "Week of Nov 02\n✓ Tue  Run 30 min\nRunning: 30 min done, 105 min with the plan")
    out = logic.scrub_scheduled(msg)
    assert "06:30" not in out and "!" not in out and "streak" not in out.lower()
    assert "Week of" not in out and "✓" not in out
    assert out.startswith("Today")


def test_training_state_knows_strength_gaps():
    acts = [run(4, 30, type_="Ride"), run(6, 25, type_="Strength")]
    s = logic.training_state(acts, NOW)
    assert s["days_since_any_session"] == 4
    assert s["days_since_strength"] == 6
    assert s["this_week_so_far"]["strength_min"] == 0  # the strength was last week


def test_week_totals_split_by_type():
    wk = [run(1, 30, type_="Strength"), run(2, 45, type_="Ride"), run(3, 10, type_="Mobility")]
    t = logic._week_totals(wk, TODAY - timedelta(days=3))
    assert t["total_min"] == 85 and t["strength_min"] == 30 and t["cardio_min"] == 45
    assert t["strength_sessions"] == 1 and t["mobility_sessions"] == 1


def test_week_block_counts_all_kinds_not_just_runs():
    acts = [run(0, 25, type_="Strength")]
    planned = [Planned("Wed", "cross", 30, "bike"), Planned("Fri", "strength", 30, "legs")]
    block = logic.week_block(acts, planned, TODAY)
    # today's strength is done, so today's cross plan still counts toward the total
    assert block.splitlines()[-1] == "Exercise: 25 min done, 85 min with the plan"
