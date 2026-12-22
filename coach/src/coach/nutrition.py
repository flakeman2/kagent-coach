"""Pure nutrition arithmetic: estimates are the model's, totals and BMR are code's.

The same contract as logic.py: plain functions over plain data, unit-tested without a
database or a model. The MCP tools in server.py are thin wrappers around these.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

# Meal estimates are the coach's, but they are still numbers a client can send: bound them
# so a fat-fingered 40000 kcal breakfast cannot enter the totals.
MAX_MEAL_KCAL = 4000
MAX_MEAL_PROTEIN_G = 250


def bmr_mifflin(sex: str | None, weight_kg: float | None, height_cm: float | None,
                age: int | None) -> int | None:
    """Mifflin-St Jeor resting energy in kcal/day, or None if any input is missing.

    The coach uses it as the floor of the conversation about targets, never as a verdict:
    real expenditure varies person to person, and the tool says so by returning a number,
    not a prescription.
    """
    if not (sex in ("male", "female") and weight_kg and height_cm and age):
        return None
    base = 10 * weight_kg + 6.25 * height_cm - 5 * age
    return round(base + (5 if sex == "male" else -161))


def day_totals(meals: list[dict]) -> dict[date, dict]:
    """Group meals by their local day: {day: {kcal, protein_g, meals, estimated}}.

    `estimated` counts meals that carry numbers; a day with meals but few estimates is
    reported as incomplete rather than wrongly low.
    """
    out: dict[date, dict] = {}
    for m in meals:
        d = m["start_at"].date()
        slot = out.setdefault(d, {"kcal": 0, "protein_g": 0, "meals": 0, "estimated": 0})
        slot["meals"] += 1
        if m.get("kcal") is not None:
            slot["kcal"] += m["kcal"]
            slot["protein_g"] += m.get("protein_g") or 0
            slot["estimated"] += 1
    return out


def nutrition_state(meals: list[dict], stats: dict | None, now: datetime) -> dict:
    """Deterministic numbers the coach must never guess: today so far, the recent pattern,
    the targets, and BMR from the stored stats."""
    days = day_totals([m for m in meals if m["start_at"] <= now])
    today = now.date()
    reported = [days.get(today - timedelta(days=i)) for i in range(7)]
    with_numbers = [d for d in reported if d and d["meals"]]
    avg_kcal = round(sum(d["kcal"] for d in with_numbers) / len(with_numbers)) if with_numbers else None
    avg_protein = round(sum(d["protein_g"] for d in with_numbers) / len(with_numbers)) if with_numbers else None
    return {
        "today": f"{today:%A %Y-%m-%d}",
        "today_so_far": days.get(today),
        "yesterday": days.get(today - timedelta(days=1)),
        "per_day": {f"{d:%a %b %d}": v for d, v in sorted(days.items())[-7:]},
        "last_7d": {"avg_kcal": avg_kcal, "avg_protein_g": avg_protein,
                    "days_with_any_report": len(with_numbers),
                    "days_fully_reported": sum(1 for d in with_numbers if d["estimated"] >= 3)},
        "bmr_kcal": bmr_mifflin(stats.get("sex"), stats.get("weight_kg"),
                                stats.get("height_cm"), stats.get("age")) if stats else None,
        "targets": {k: stats.get(k) for k in ("calorie_target_kcal", "protein_target_g")} if stats else None,
    }
