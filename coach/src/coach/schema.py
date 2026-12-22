"""The activity webhook's JSON schema (POST /event). Documented in the README.

Generic on purpose: whatever your watch, app or script is, map it to this and POST it.
Unknown fields are ignored, so a source can send more than this.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ActivityType = Literal["Run", "TrailRun", "VirtualRun", "Walk", "Hike", "Ride", "Strength", "Yoga",
                       "Swim", "Elliptical", "Mobility", "Other"]

MealSlot = Literal["breakfast", "lunch", "dinner", "snack"]


def _aware(v: datetime | None) -> datetime | None:
    if v is not None and v.tzinfo is None:
        raise ValueError("start needs a UTC offset, e.g. 2026-11-03T07:10:00-05:00 or ...Z")
    return v


class ActivityEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(None, max_length=200,
                           description="Your source's id for the activity. A repeat POST with the same id "
                                       "is acknowledged and not stored or reviewed twice.")
    type: ActivityType = "Run"
    start: datetime | None = Field(None, description="ISO 8601 with offset. Default: now minus duration.")
    duration_min: float = Field(gt=0, le=1440)
    distance_km: float | None = Field(None, ge=0, le=500)
    avg_hr: int | None = Field(None, ge=30, le=240)
    elevation_m: float | None = Field(None, ge=0, le=10000)
    name: str | None = Field(None, max_length=200)
    notes: str | None = Field(None, max_length=1000, description="The athlete's own words, if any.")
    source: str = Field("webhook", max_length=50)

    _check_aware = field_validator("start")(_aware)

    def start_or_default(self, now: datetime | None = None) -> datetime:
        if self.start:
            return self.start
        now = now or datetime.now(UTC)
        return now - timedelta(minutes=self.duration_min)


class MealEvent(BaseModel):
    """A reported meal: POST /event with {"kind": "meal", ...}. The description is free text
    ("two eggs, buttered toast, black coffee") — the coach estimates energy and protein from
    it and stores the numbers; a source that already knows them can send kcal/protein_g."""
    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(None, max_length=200,
                           description="Your source's id for the meal. A repeat POST with the same id "
                                       "is acknowledged and not stored or reviewed twice.")
    meal: MealSlot | None = Field(None, description="breakfast / lunch / dinner / snack, if known.")
    description: str = Field(min_length=1, max_length=500,
                             description="What was eaten, in plain words. Portions if the athlete said them.")
    start: datetime | None = Field(None, description="ISO 8601 with offset. Default: now.")
    kcal: int | None = Field(None, ge=0, le=5000,
                             description="Energy in kcal if the source knows it; else the coach estimates.")
    protein_g: int | None = Field(None, ge=0, le=300, description="Protein in grams, same rules as kcal.")
    source: str = Field("webhook", max_length=50)

    _check_aware = field_validator("start")(_aware)

    def start_or_default(self, now: datetime | None = None) -> datetime:
        return self.start or (now or datetime.now(UTC))
