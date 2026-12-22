"""Where replies go. The coach never posts: the sender posts what the coach said.

Slack if a bot token and a channel (or a user to DM) are configured; Telegram if a bot
token and the athlete's chat id are (the same chat the `coach telegram` bot listens on, so
scheduled messages and conversation land in one thread); otherwise the log, and the whole
conversation is readable in the kagent UI anyway. Both sinks can be on at once.
"""

from __future__ import annotations

import logging

from .config import Settings
from .telegram_bot import send_message

log = logging.getLogger(__name__)


class Poster:
    def __init__(self, s: Settings):
        self.s = s
        self._client = None
        self._dm: str | None = None
        if s.slack_enabled:
            from slack_sdk import WebClient

            self._client = WebClient(token=s.slack_bot_token)

    def _channel(self) -> str:
        if self.s.slack_channel_id:
            return self.s.slack_channel_id
        if self._dm is None:
            self._dm = self._client.conversations_open(users=self.s.slack_user_id)["channel"]["id"]
        return self._dm

    def post(self, text: str, kind: str, thread_ts: str | None = None, channel: str | None = None) -> None:
        sent = False
        if self._client:
            try:
                self._client.chat_postMessage(channel=channel or self._channel(), text=text, thread_ts=thread_ts,
                                              unfurl_links=False, unfurl_media=False)
                log.info("posted %s reply to Slack", kind)
                sent = True
            except Exception:  # the reply must not vanish because Slack failed
                log.exception("Slack post failed; the reply was:\n%s", text)
        if self.s.telegram_enabled:
            try:
                send_message(self.s.telegram_bot_token, self.s.telegram_chat_id, text)
                log.info("posted %s reply to Telegram", kind)
                sent = True
            except Exception:  # nor because Telegram failed
                log.exception("Telegram post failed; the reply was:\n%s", text)
        if not sent:
            print(f"\n----- coach reply ({kind}) -----\n{text}\n-----", flush=True)
