"""Settings, all from the environment (the Pulumi program sets them on each pod)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

_REPO = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Settings:
    database_url: str  # the coach's own database (activities, notes, workspace)
    a2a_url: str
    session: str  # the one kagent session (A2A contextId) every sender writes into
    tz: ZoneInfo
    prompts_dir: Path
    workspace_seed_dir: Path
    slack_bot_token: str
    slack_app_token: str
    slack_channel_id: str
    slack_user_id: str
    telegram_bot_token: str
    telegram_chat_id: str
    port: int

    @property
    def slack_enabled(self) -> bool:
        return bool(self.slack_bot_token and (self.slack_channel_id or self.slack_user_id))

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)


def load() -> Settings:
    e = os.environ.get
    db = e("DATABASE_URL", "postgres://kagent:kagent@localhost:15432/coach?sslmode=disable")
    return Settings(
        database_url=db,
        a2a_url=e("COACH_A2A_URL", "http://kagent-controller.kagent:8083/agents/kagent/coach"),
        session=e("COACH_SESSION", "athlete"),
        tz=ZoneInfo(e("ATHLETE_TZ", "America/New_York")),
        prompts_dir=Path(e("PROMPTS_DIR", str(_REPO / "prompts"))),
        workspace_seed_dir=Path(e("WORKSPACE_SEED_DIR", str(_REPO / "workspace"))),
        slack_bot_token=e("SLACK_BOT_TOKEN", ""),
        slack_app_token=e("SLACK_APP_TOKEN", ""),
        slack_channel_id=e("SLACK_CHANNEL_ID", ""),
        slack_user_id=e("SLACK_USER_ID", ""),
        telegram_bot_token=e("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=e("TELEGRAM_CHAT_ID", ""),
        port=int(e("PORT", "8080")),
    )
