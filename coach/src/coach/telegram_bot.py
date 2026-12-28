"""`coach telegram`: two-way chat over the Telegram Bot API (long polling, no public URL).

A message from the one configured chat goes into the SAME kagent session as the webhook and
the morning check-in, and the reply goes back to that chat. Long polling means the cluster
only opens outbound connections - the coach serves nothing to receive Telegram's webhooks.
The Poster sends scheduled messages (check-ins, activity reviews) to the same chat, so
everything the coach says arrives on the phone, and everything typed back continues the one
conversation.
"""

from __future__ import annotations

import logging
import signal
import sys
import time

import httpx

from .a2a import ask_coach
from .config import Settings
from .store import Store

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"
POLL_TIMEOUT_S = 25   # how long getUpdates blocks before returning empty
SEND_TIMEOUT_S = 30
CHUNK = 4096          # Telegram's hard per-message limit
BACKOFF_S = 5         # after a transport error, before the next poll


def _call(token: str, method: str, **kw) -> dict:
    try:
        r = httpx.post(API.format(token=token, method=method), timeout=SEND_TIMEOUT_S, **kw)
        r.raise_for_status()
    except httpx.HTTPStatusError as e:
        # The default traceback prints the full request URL - which contains the bot
        # token. Log only the method and the status; `from None` keeps the original
        # (URL-bearing) exception out of any traceback that reaches a pod log.
        raise RuntimeError(f"telegram {method}: HTTP {e.response.status_code}") from None
    except httpx.HTTPError as e:
        raise RuntimeError(f"telegram {method}: {type(e).__name__}") from None
    d = r.json()
    if not d.get("ok"):
        raise RuntimeError(f"telegram {method} failed: {d.get('description')}")
    return d


def send_message(token: str, chat_id: str, text: str) -> None:
    """Send `text` as plain text, split at Telegram's message limit. Raises on API errors.

    Plain text on purpose: the coach's replies read like Markdown, and Telegram's parser
    rejects stray underscores - the Slack poster sends plain text for the same reason.
    """
    parts = [text[i:i + CHUNK] for i in range(0, max(len(text), 1), CHUNK)]
    for part in parts:
        _call(token, "sendMessage", json={"chat_id": chat_id, "text": part})


def accept(update: dict, s: Settings) -> bool:
    """Only plain text messages, only from the configured chat.

    Anyone can find a bot and press Start; edits, stickers, photos and channel posts arrive
    as different update shapes, and any chat other than the athlete's is ignored outright.
    """
    msg = update.get("message") or {}
    if not msg.get("text"):
        return False
    return str((msg.get("chat") or {}).get("id", "")) == s.telegram_chat_id


def _answer(s: Settings, store: Store, msg: dict) -> None:
    text = msg["text"].strip()
    if text.startswith("/start"):
        try:
            send_message(s.telegram_bot_token, s.telegram_chat_id,
                         "Coach here. Just talk to me - everything you send goes into the same "
                         "memory as your runs and the morning check-ins, and mine arrive here "
                         "too. No commands, no menus.")
        except Exception:  # noqa: BLE001 - the loop must survive a failed send
            log.exception("telegram /start reply failed")
        return
    try:
        reply = ask_coach(store, s.a2a_url, s.session, text)
    except Exception as e:  # noqa: BLE001
        log.exception("coach turn failed")
        reply = f"(the coach didn't answer: {e})"
    try:
        send_message(s.telegram_bot_token, s.telegram_chat_id, reply)
    except Exception:  # noqa: BLE001
        log.exception("telegram reply failed; the reply was:\n%s", reply)


def install_sigterm_exit() -> None:
    """Exit on SIGTERM.

    The bot is the container's PID 1, and the kernel DROPS unhandled signals to
    PID 1 - only a handler the process installs itself can stop it. Without this,
    a rolling update keeps both the old and the new pod polling until SIGKILL
    ends the termination grace, and the new pod eats 409s the whole time.
    """
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))


def confirm_updates(token: str, updates: list[dict]) -> None:
    """Acknowledge updates immediately, BEFORE any turn runs.

    Telegram redelivers every update until it is confirmed by an offset. The old
    flow confirmed on the next long poll - after the coach's turn, up to 90
    seconds later - so a pod replaced mid-turn (a rolling update, a node event)
    re-delivered the athlete's message and the session ran the same turn twice.
    Seen live 2026-12-28; the coach's duplicate guard caught it, but the
    spurious second turn still collided with the next message. The trade is
    deliberate: an unconfirmed-but-processed message can now be lost instead of
    duplicated, and a lost reply is the athlete's cue to resend.
    """
    if not updates:
        return
    offset = max(u["update_id"] for u in updates) + 1
    try:
        _call(token, "getUpdates", params={"timeout": 0, "offset": offset})
    except Exception:  # noqa: BLE001 - best effort; worst case is the old redelivery behavior
        log.warning("could not confirm updates; they may be redelivered")


def run(s: Settings, store: Store) -> None:
    if not (s.telegram_bot_token and s.telegram_chat_id):
        raise SystemExit("telegram mode needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID "
                         "(chat with the bot once, then read the id from getUpdates)")
    install_sigterm_exit()
    log.info("telegram bot starting (chat %s)", s.telegram_chat_id)
    offset = 0
    while True:
        try:
            d = _call(s.telegram_bot_token, "getUpdates",
                      params={"timeout": POLL_TIMEOUT_S, "offset": offset})
            updates = d.get("result") or []
        except Exception:  # noqa: BLE001 - polling must outlive any network blip
            log.exception("getUpdates failed; backing off %ss", BACKOFF_S)
            time.sleep(BACKOFF_S)
            continue
        if updates:
            offset = max(u["update_id"] for u in updates) + 1
            confirm_updates(s.telegram_bot_token, updates)
        for u in updates:
            if accept(u, s):
                _answer(s, store, u["message"])
