from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from coach import nutrition
from coach.schema import MealEvent

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 21, 20, 0, tzinfo=TZ)


def meal(days_ago: int, kcal=None, protein=None, hour=8, description="eggs and toast", id_=None):
    d = NOW - timedelta(days=days_ago)
    return {"id": id_, "meal": "breakfast", "description": description,
            "kcal": kcal, "protein_g": protein,
            "start_at": datetime(d.year, d.month, d.day, hour, 0, tzinfo=TZ)}


# --- the one formula worth having in code -------------------------------------------------------


def test_bmr_mifflin():
    # 45-year-old male, 104.3 kg, 183 cm (the athlete: 230 lb, 6 ft)
    assert nutrition.bmr_mifflin("male", 104.3, 183, 45) == 1967
    assert nutrition.bmr_mifflin("female", 104.3, 183, 45) == 1801
    assert nutrition.bmr_mifflin("male", None, 183, 45) is None
    assert nutrition.bmr_mifflin(None, 104.3, 183, 45) is None


# --- totals: pending estimates are not silently counted ------------------------------------------


def test_day_totals_separate_reported_from_estimated():
    days = nutrition.day_totals([meal(0, kcal=650, protein=30), meal(0, hour=13, description="salad")])
    today = days[NOW.date()]
    assert today == {"kcal": 650, "protein_g": 30, "meals": 2, "estimated": 1}


def test_nutrition_state_pattern_and_targets():
    meals = ([meal(i, kcal=2000, protein=90, hour=20, description=f"day {i}") for i in range(1, 5)]
             + [meal(0, kcal=1500, protein=60, hour=20, description="today")])
    stats = {"sex": "male", "weight_kg": 104.3, "height_cm": 183, "age": 45,
             "calorie_target_kcal": 2400, "protein_target_g": 150}
    state = nutrition.nutrition_state(meals, stats, NOW)
    assert state["today_so_far"]["kcal"] == 1500
    assert state["yesterday"]["kcal"] == 2000
    assert state["last_7d"]["avg_kcal"] == 1900  # 4 full days + today
    assert state["bmr_kcal"] == 1967
    assert state["targets"] == {"calorie_target_kcal": 2400, "protein_target_g": 150}


def test_nutrition_state_without_stats_is_honest_about_it():
    state = nutrition.nutrition_state([meal(0, kcal=650, protein=30)], None, NOW)
    assert state["bmr_kcal"] is None and state["targets"] is None
    assert state["today_so_far"]["kcal"] == 650


# --- the webhook payload --------------------------------------------------------------------------


def test_meal_event_validates_free_text():
    ev = MealEvent.model_validate({"kind": "meal", "meal": "breakfast",
                                   "description": "two eggs, buttered toast, black coffee"})
    assert ev.meal == "breakfast" and ev.kcal is None and ev.source == "webhook"
    # `kind` is not a field; the server pops it before validating
    assert not hasattr(ev, "kind")


def test_meal_event_bounds():
    with pytest.raises(ValidationError):
        MealEvent.model_validate({"description": ""})
    with pytest.raises(ValidationError):
        MealEvent.model_validate({"description": "x", "kcal": 9999})
    with pytest.raises(ValidationError):
        MealEvent.model_validate({"description": "x", "start": "2026-12-21T08:00:00"})  # no offset
