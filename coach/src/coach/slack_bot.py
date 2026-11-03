"""`coach slack`: two-way chat over Slack Socket Mode (outbound websocket, no public URL).

A message from the configured user, in the configured channel or a DM, goes into the SAME kagent
session as the webhook and the morning check-in, and the reply goes back where it came from. A
reply inside a thread is prefixed with what the thread is about, so the coach knows which of its
posts the athlete is answering.
"""

from __future__ import annotations

import contextlib
import logging
import re

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from .a2a import ask_coach
from .config import Settings
from .store import Store

log = logging.getLogger(__name__)

THREAD_PREFIX = "[in the thread of: {root}] "


def accept(event: dict, s: Settings) -> bool:
    """Only the athlete, only in the coach channel or a DM with the bot, only plain messages."""
    if event.get("subtype") or event.get("bot_id") or not event.get("text"):
        return False
    if s.slack_user_id and event.get("user") != s.slack_user_id:
        return False
    if event.get("channel_type") == "im":
        return True
    return bool(s.slack_channel_id) and event.get("channel") == s.slack_channel_id


def root_label(text: str, limit: int = 140) -> str:
    one = re.sub(r"\s+", " ", re.sub(r"```.*?```", " ", text, flags=re.DOTALL)).strip()
    return one if len(one) <= limit else one[: limit - 1] + "…"


def build_app(s: Settings, store: Store) -> App:
    app = App(token=s.slack_bot_token)

    @app.event("message")
    def on_message(event, client, logger):
        if not accept(event, s):
            return
        channel, ts = event["channel"], event["ts"]
        thread_ts = event.get("thread_ts")
        text = event["text"]
        if thread_ts and thread_ts != ts:
            try:
                root = client.conversations_replies(channel=channel, ts=thread_ts, limit=1)["messages"][0]
                text = THREAD_PREFIX.format(root=root_label(root.get("text", ""))) + text
            except Exception:  # noqa: BLE001
                logger.warning("could not read the thread root; sending the message without it")
        with contextlib.suppress(Exception):  # the reaction is a nicety
            client.reactions_add(channel=channel, timestamp=ts, name="eyes")
        try:
            reply = ask_coach(store, s.a2a_url, s.session, text)
        except Exception as e:
            logger.exception("coach turn failed")
            reply = f"(the coach didn't answer: {e})"
        client.chat_postMessage(channel=channel, text=reply, thread_ts=thread_ts, unfurl_links=False)
        with contextlib.suppress(Exception):
            client.reactions_remove(channel=channel, timestamp=ts, name="eyes")

    @app.event("app_mention")
    def on_mention():  # mentions also arrive as message events; ack and ignore this copy
        pass

    return app


def run(s: Settings, store: Store) -> None:
    if not (s.slack_bot_token and s.slack_app_token):
        raise SystemExit("slack mode needs SLACK_BOT_TOKEN (xoxb-) and SLACK_APP_TOKEN (xapp-)")
    if not (s.slack_channel_id or s.slack_user_id):
        raise SystemExit("set SLACK_CHANNEL_ID and/or SLACK_USER_ID so the bot knows whom to answer")
    log.info("slack bot starting (channel=%s, user=%s)", s.slack_channel_id or "-", s.slack_user_id or "any")
    SocketModeHandler(build_app(s, store), s.slack_app_token).start()
