"""The activity webhook's JSON schema (POST /event). Documented in the README.

Generic on purpose: whatever your watch, app or script is, map it to this and POST it.
Unknown fields are ignored, so a source can send more than this.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ActivityType = Literal["Run", "TrailRun", "VirtualRun", "Walk", "Hike", "Ride", "Strength", "Yoga",
                       "Swim", "Other"]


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

    @field_validator("start")
    @classmethod
    def _aware(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            raise ValueError("start needs a UTC offset, e.g. 2026-11-03T07:10:00-05:00 or ...Z")
        return v

    def start_or_default(self, now: datetime | None = None) -> datetime:
        if self.start:
            return self.start
        now = now or datetime.now(UTC)
        return now - timedelta(minutes=self.duration_min)
