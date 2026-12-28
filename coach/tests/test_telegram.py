from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from coach import telegram_bot
from coach.config import Settings
from coach.poster import Poster

SESSION = "01a294f6-ca78-772a-816b-4b25849e0c06"


def _settings(telegram_token="123:abc", chat_id="424242", **slack) -> Settings:
    return Settings(database_url="postgres://x", a2a_url="http://x", session=SESSION,
                    tz=ZoneInfo("UTC"), prompts_dir="/nonexistent", workspace_seed_dir="/nonexistent",
                    slack_bot_token=slack.get("bot_token", ""), slack_app_token="",
                    slack_channel_id=slack.get("channel_id", ""), slack_user_id="",
                    telegram_bot_token=telegram_token, telegram_chat_id=chat_id, port=8080)


# --- the accept filter ---------------------------------------------------------------------------


def test_accept_only_the_configured_chat_text_messages():
    s = _settings()
    assert telegram_bot.accept({"update_id": 1, "message": {"text": "calves are tight",
                                                            "chat": {"id": 424242}}}, s)
    # anyone can find the bot; another chat is never answered
    assert not telegram_bot.accept({"update_id": 2, "message": {"text": "hi",
                                                                "chat": {"id": 999}}}, s)
    # edits, stickers, photos arrive as different shapes or without text
    assert not telegram_bot.accept({"update_id": 3, "edited_message": {"text": "hi",
                                                                      "chat": {"id": 424242}}}, s)
    assert not telegram_bot.accept({"update_id": 4, "message": {"sticker": {}, "chat": {"id": 424242}}}, s)
    assert not telegram_bot.accept({"update_id": 5, "callback_query": {}}, s)


def test_telegram_enabled_needs_both():
    assert _settings().telegram_enabled
    assert not _settings(chat_id="").telegram_enabled
    assert not _settings(telegram_token="").telegram_enabled


# --- sending: the wire calls, chunking at Telegram's limit ----------------------------------------

class _TgResp:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


def test_send_message_chunks_at_4096(monkeypatch):
    calls = []

    def fake_post(url, json=None, timeout=None, params=None):
        calls.append({"url": url, "json": json})
        return _TgResp({"ok": True, "result": {"message_id": len(calls)}})

    monkeypatch.setattr(telegram_bot.httpx, "post", fake_post)
    telegram_bot.send_message("123:abc", "424242", "x" * 5000)
    assert [len(c["json"]["text"]) for c in calls] == [4096, 904]
    assert all(c["url"].endswith("/bot123:abc/sendMessage") for c in calls)
    assert calls[0]["json"]["chat_id"] == "424242"


def test_send_message_raises_on_api_error(monkeypatch):
    monkeypatch.setattr(telegram_bot.httpx, "post",
                        lambda url, json=None, timeout=None, params=None: _TgResp({"ok": False, "description": "no"}))
    with pytest.raises(RuntimeError, match="sendMessage failed"):
        telegram_bot.send_message("123:abc", "424242", "hi")


class _HttpErr(Exception):
    pass


def test_transport_errors_never_carry_the_token(monkeypatch):
    """A 409 (two pollers during a rollout) once printed the token in the pod log via
    httpx's URL-bearing traceback. Errors must carry method and status only."""
    import httpx as _httpx

    def boom(url, json=None, timeout=None, params=None):
        resp = _httpx.Response(409, request=_httpx.Request("POST", url))
        resp.raise_for_status()

    monkeypatch.setattr(telegram_bot.httpx, "post", boom)
    with pytest.raises(RuntimeError) as ei:
        telegram_bot._call("123:abc", "getUpdates")
    assert "123:abc" not in str(ei.value) and "api.telegram.org" not in str(ei.value)
    assert str(ei.value) == "telegram getUpdates: HTTP 409"


# --- the poster sink: scheduled messages reach the phone ------------------------------------------


def _poster(with_telegram=True, with_slack=False) -> tuple[Poster, SimpleNamespace]:
    s = SimpleNamespace(slack_enabled=with_slack, slack_bot_token="x" if with_slack else "",
                        slack_channel_id="C1" if with_slack else "", slack_user_id="U1",
                        telegram_enabled=with_telegram,
                        telegram_bot_token="123:abc" if with_telegram else "",
                        telegram_chat_id="424242" if with_telegram else "")
    return Poster(s), s


def test_poster_sends_to_telegram(monkeypatch, capsys):
    p, _ = _poster()
    sent = []
    monkeypatch.setattr("coach.poster.send_message",
                        lambda token, chat_id, text: sent.append((token, chat_id, text)))
    p.post("Today: 55 min easy.", kind="morning")
    assert sent == [("123:abc", "424242", "Today: 55 min easy.")]
    assert "coach reply" not in capsys.readouterr().out  # it was delivered, not just logged


def test_poster_falls_back_to_the_log_when_nothing_configured(capsys):
    p, _ = _poster(with_telegram=False)
    p.post("Today: rest.", kind="morning")
    out = capsys.readouterr().out
    assert "----- coach reply (morning) -----" in out and "Today: rest." in out


def test_poster_survives_a_telegram_failure(capsys):
    import coach.poster as poster_mod

    p, _ = _poster()
    real = poster_mod.send_message

    def boom(token, chat_id, text):
        raise RuntimeError("telegram down")

    poster_mod.send_message = boom
    try:
        p.post("Today: 55 min easy.", kind="morning")  # must not raise
    finally:
        poster_mod.send_message = real


def test_sigterm_handler_is_installed(monkeypatch):
    """The bot runs as the container's PID 1: the kernel DROPS unhandled SIGTERM
    for PID 1, so without an explicit handler a rolling update keeps the old pod
    polling until SIGKILL ends the 330s grace."""
    import signal as _signal

    installed = []
    monkeypatch.setattr(_signal, "signal", lambda sig, handler: installed.append((sig, handler)))
    telegram_bot.install_sigterm_exit()
    assert installed and installed[0][0] == _signal.SIGTERM
    assert callable(installed[0][1])


def test_confirm_updates_acks_before_any_turn_work(monkeypatch):
    """Updates must be acknowledged immediately (offset past them, zero timeout),
    so a pod replaced mid-turn cannot get the athlete's message redelivered."""
    calls = []
    monkeypatch.setattr(telegram_bot, "_call", lambda token, method, **kw: calls.append((method, kw)))
    telegram_bot.confirm_updates("123:abc", [{"update_id": 41}, {"update_id": 42}])
    assert calls == [("getUpdates", {"params": {"timeout": 0, "offset": 43}})]
    telegram_bot.confirm_updates("123:abc", [])  # nothing to confirm: no extra call
    assert len(calls) == 1


def test_confirm_updates_survives_a_failure(monkeypatch):
    def boom(token, method, **kw):
        raise RuntimeError("network down")

    monkeypatch.setattr(telegram_bot, "_call", boom)  # must not raise
