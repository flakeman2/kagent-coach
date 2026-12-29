import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from coach import a2a
from coach.schema import ActivityEvent
from coach.slack_bot import accept

DEMO = Path(__file__).resolve().parents[2] / "demo-data"


def test_demo_payloads_validate():
    for name in ("run.json", "strength.json"):
        ev = ActivityEvent.model_validate(json.loads((DEMO / name).read_text()))
        assert ev.duration_min > 0


def test_defaults_and_extra_fields():
    ev = ActivityEvent.model_validate({"duration_min": 30, "vendor_field": {"x": 1}})
    assert ev.type == "Run" and ev.source == "webhook"
    now = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    assert ev.start_or_default(now) == datetime(2026, 11, 3, 11, 30, tzinfo=UTC)


@pytest.mark.parametrize("bad", [
    {},  # duration required
    {"duration_min": 0},
    {"duration_min": 30, "type": "Marathon"},
    {"duration_min": 30, "avg_hr": 400},
    {"duration_min": 30, "start": "2026-11-03T07:00:00"},  # no offset
    {"duration_min": 30, "distance_km": -1},
])
def test_rejects(bad):
    with pytest.raises(ValidationError):
        ActivityEvent.model_validate(bad)


def test_history_rows_are_well_formed():
    rows = json.loads((DEMO / "history.json").read_text())
    assert len(rows) >= 10
    for r in rows:
        ActivityEvent.model_validate({k: v for k, v in r.items() if k not in ("days_ago", "time")})


def test_reply_text_reads_artifacts_then_status():
    done = {"artifacts": [{"parts": [{"text": "Easy 30 today."}]}], "status": {"state": "TASK_STATE_COMPLETED"}}
    assert a2a.reply_text(done) == "Easy 30 today."
    asking = {"artifacts": [], "status": {"state": "TASK_STATE_INPUT_REQUIRED",
                                          "message": {"parts": [{"text": "Which day?"}]}}}
    assert a2a.reply_text(asking) == "Which day?"


class _Resp:
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return {"jsonrpc": "2.0", "id": 1, "result": {"task": {"id": "t1",
                                                               "status": {"state": "TASK_STATE_COMPLETED"},
                                                               "artifacts": [{"parts": [{"text": "hi"}]}]}}}


def test_send_speaks_a2a_1_0_wire_names(monkeypatch):
    """The v0 names (message/send, role "user", "kind"-tagged parts) are hard
    server-side errors on kagent 1.0 — pin the shapes this client must send."""
    sent = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.update(url=url, body=json, headers=headers)
        return _Resp()

    monkeypatch.setattr(a2a.httpx, "post", fake_post)
    session = "01a294f6-ca78-772a-816b-4b25849e0c06"
    result = a2a._send("http://x/agents/kagent/coach", session, [{"text": "hello"}], task_id="t0")

    body = sent["body"]
    assert body["method"] == "SendMessage"
    msg = body["params"]["message"]
    assert msg["role"] == "ROLE_USER"
    assert msg["contextId"] == session
    assert msg["taskId"] == "t0"
    assert msg["parts"] == [{"text": "hello"}]
    assert sent["headers"]["A2A-Version"] == "1.0"
    assert result["id"] == "t1"  # unwrapped from the {"task": ...} envelope


class _PageResp:
    status_code = 200

    def __init__(self, result):
        self._result = result

    def raise_for_status(self):
        pass

    def json(self):
        return {"jsonrpc": "2.0", "id": 1, "result": self._result}


def test_list_turns_pages_with_artifacts(monkeypatch):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(json["params"])
        return _PageResp({"tasks": [{"id": "t1"}], "nextPageToken": "p2"} if len(calls) == 1
                         else {"tasks": [{"id": "t2"}], "nextPageToken": ""})

    monkeypatch.setattr(a2a.httpx, "post", fake_post)
    turns = a2a.list_turns("http://x/agents/kagent/coach", "01a294f6-ca78-772a-816b-4b25849e0c06")
    assert [t["id"] for t in turns] == ["t1", "t2"]
    assert calls[0]["includeArtifacts"] is True and "pageToken" not in calls[0]
    assert calls[1]["pageToken"] == "p2"


def test_memory_prints_transcript(monkeypatch, capsys):
    from types import SimpleNamespace

    from coach import cli

    def turn(i, user, reply):
        return {"id": f"t{i}",
                "status": {"state": "TASK_STATE_COMPLETED", "timestamp": f"2026-12-2{i}T19:47:37Z"},
                "metadata": {"https://kagent.dev/extensions/usage/v1": {"totalTokens": 1000 * i}},
                "history": [{"role": "ROLE_USER", "parts": [{"text": user}]}],
                "artifacts": [{"parts": [{"text": reply}]}]}

    turns = [turn(1, "first turn", "first reply"), turn(2, "second turn", "second reply"),
             turn(3, "third turn", "third reply"), turn(4, "last turn", "last reply")]
    monkeypatch.setattr(cli, "list_turns", lambda url, session: turns)
    s = SimpleNamespace(a2a_url="http://x", session="01a294f6-ca78-772a-816b-4b25849e0c06")
    assert cli.memory(s) == 0
    out = capsys.readouterr().out
    assert "4 turn(s)" in out
    assert "last turn" in out and "last reply" in out      # the recent exchanges, verbatim
    assert "first reply" not in out                          # older turns summarized to one line
    assert "second turn" in out                              # turns 2-4 are the printed window


def test_memory_empty_session(monkeypatch, capsys):
    from types import SimpleNamespace

    from coach import cli

    monkeypatch.setattr(cli, "list_turns", lambda url, session: [])
    s = SimpleNamespace(a2a_url="http://x", session="01a294f6-ca78-772a-816b-4b25849e0c06")
    assert cli.memory(s) == 0
    assert "0 turn(s)" in capsys.readouterr().out


class _S:
    slack_user_id = "U1"
    slack_channel_id = "C1"


def test_slack_filter():
    s = _S()
    assert accept({"user": "U1", "channel": "C1", "text": "hi"}, s)
    assert accept({"user": "U1", "channel": "D9", "channel_type": "im", "text": "hi"}, s)
    assert not accept({"user": "U2", "channel": "C1", "text": "hi"}, s)
    assert not accept({"user": "U1", "channel": "C2", "text": "hi"}, s)
    assert not accept({"user": "U1", "channel": "C1", "text": "hi", "bot_id": "B1"}, s)
    assert not accept({"user": "U1", "channel": "C1", "text": "x", "subtype": "message_changed"}, s)


# --- the HTTP endpoint, with a stub store and no model ------------------------------------------

class _Store:
    def __init__(self):
        self.rows = {}
        self.meals = {}
        self.stats = None

    def add_activity(self, **kw):
        ext = kw.get("external_id")
        for i, r in self.rows.items():
            if ext and r.get("external_id") == ext:
                return i, False
        i = len(self.rows) + 1
        self.rows[i] = kw
        return i, True

    def add_meal(self, *, meal=None, description="", start=None, kcal=None, protein_g=None,
                 source="webhook", external_id=None):
        for i, m in self.meals.items():
            if external_id and m.get("external_id") == external_id:
                return i, False
        i = len(self.meals) + 100
        self.meals[i] = {"meal": meal, "description": description, "kcal": kcal,
                         "protein_g": protein_g, "external_id": external_id}
        return i, True


@pytest.fixture
def client(monkeypatch):
    from starlette.testclient import TestClient

    from coach import config, server

    monkeypatch.setattr(server, "activity_turn", lambda s, store, poster, aid: f"review of {aid}")
    monkeypatch.setattr(server, "meal_turn", lambda s, store, poster, mid: f"review of meal {mid}")
    store = _Store()
    app = server.create_server(config.load(), store, poster=None).streamable_http_app()
    with TestClient(app) as c:
        c.store = store
        yield c


def test_event_endpoint(client):
    body = json.loads((DEMO / "run.json").read_text())
    r = client.post("/event?wait=1", json=body)
    assert r.status_code == 200 and r.json() == {"status": "reviewed", "activity_id": 1, "reply": "review of 1"}
    assert client.store.rows[1]["duration_min"] == body["duration_min"]

    assert client.post("/event", json={**body, "id": "x1"}).status_code == 202
    assert client.post("/event", json={**body, "id": "x1"}).json()["status"] == "duplicate"

    bad = client.post("/event", json={"duration_min": -5})
    assert bad.status_code == 422 and bad.json()["error"] == "invalid activity"
    future = client.post("/event", json={"duration_min": 30, "start": "2099-01-01T07:00:00Z"})
    assert future.status_code == 422
    assert client.get("/healthz").text == "ok"


def test_meal_endpoint(client):
    body = json.loads((DEMO / "meal.json").read_text())
    r = client.post("/event?wait=1", json=body)
    assert r.status_code == 200
    mid = r.json()["meal_id"]
    assert r.json() == {"status": "reviewed", "meal_id": mid, "reply": f"review of meal {mid}"}
    stored = client.store.meals[mid]
    assert stored["meal"] == "breakfast" and stored["kcal"] is None  # estimate pending

    assert client.post("/event", json=body).json()["status"] == "duplicate"
    assert client.post("/event", json={"kind": "meal", "description": ""}).status_code == 422
    assert client.post("/event", json={"kind": "dessert", "description": "x"}).status_code == 422
    # no kind (or None): still an activity path - watch integrations keep working
    assert client.post("/event", json={"duration_min": -5}).json()["error"] == "invalid activity"


# --- a conflicted send: at-least-once means it may still have executed ----------------------------

SESSION = "01a29be6-808e-7624-be31-39ea541b7854"



def test_send_recovers_a_conflict_by_message_id(monkeypatch):
    """A resource conflict means the session is busy - but the gateway may still
    have accepted the send. Resending blind duplicates the turn (seen live
    2026-12-28); the recovery must find the task by messageId and wait for it."""
    import uuid as _uuid

    fixed = _uuid.UUID("00000000-0000-4000-8000-000000000001")
    monkeypatch.setattr(a2a.uuid, "uuid4", lambda: fixed)

    working = {"id": "t9", "status": {"state": "TASK_STATE_WORKING"},
               "history": [{"role": "ROLE_USER", "messageId": str(fixed), "parts": []}]}
    done = {"id": "t9", "status": {"state": "TASK_STATE_COMPLETED"},
            "history": [{"role": "ROLE_USER", "messageId": str(fixed), "parts": []}],
            "artifacts": [{"parts": [{"text": "recovered"}]}]}

    rpc_calls = []

    def fake_rpc(url, method, params):
        rpc_calls.append((method, params))
        if len(rpc_calls) == 1:
            raise a2a.CoachError("a2a error: resource conflict")
        assert method == "GetTask" and params == {"id": "t9"}
        return done

    monkeypatch.setattr(a2a, "_rpc", fake_rpc)
    monkeypatch.setattr(a2a, "list_turns", lambda url, session: [working])
    monkeypatch.setattr(a2a.time, "sleep", lambda s: None)
    result = a2a._send("http://x", SESSION, [{"text": "hi"}])
    assert a2a.reply_text(result) == "recovered"
    assert [m for m, _ in rpc_calls] == ["SendMessage", "GetTask"]  # no resend ever happened


def test_send_resends_once_when_the_conflicted_send_never_lands(monkeypatch):
    import uuid as _uuid

    fixed = _uuid.UUID("00000000-0000-4000-8000-000000000002")
    monkeypatch.setattr(a2a.uuid, "uuid4", lambda: fixed)

    rpc_calls = []

    def fake_rpc(url, method, params):
        rpc_calls.append((method, params))
        if len(rpc_calls) == 1:
            raise a2a.CoachError("a2a error: resource conflict")
        assert method == "SendMessage" and params["message"]["messageId"] == str(fixed)
        return {"task": {"id": "t10", "status": {"state": "TASK_STATE_COMPLETED"}}}

    monkeypatch.setattr(a2a, "_rpc", fake_rpc)
    monkeypatch.setattr(a2a, "list_turns", lambda url, session: [])
    monkeypatch.setattr(a2a.time, "sleep", lambda s: None)
    result = a2a._send("http://x", SESSION, [{"text": "hi"}])
    assert result["id"] == "t10"  # same messageId on the resend, never a fresh uuid


def test_send_reraises_other_errors_untouched(monkeypatch):
    def fake_rpc(url, method, params):
        raise a2a.CoachError("a2a error: method not found")

    monkeypatch.setattr(a2a, "_rpc", fake_rpc)
    with pytest.raises(a2a.CoachError, match="method not found"):
        a2a._send("http://x", SESSION, [{"text": "hi"}])


def test_send_retries_not_accepted_with_the_same_message_id(monkeypatch):
    """KAGENT_SEND_NOT_ACCEPTED proves no dispatch occurred, so a plain retry is
    safe (seen live 2026-12-29 after a failed post-turn compaction left the
    session runtime unavailable for hours). No ListTasks lookup is needed."""
    calls = []

    def fake_rpc(url, method, params):
        calls.append((method, params))
        if len(calls) < 3:
            raise a2a.CoachError(
                "a2a error: input was not accepted; retry after the session becomes available")
        return {"task": {"id": "t11", "status": {"state": "TASK_STATE_COMPLETED"},
                         "artifacts": [{"parts": [{"text": "here"}]}]}}

    monkeypatch.setattr(a2a, "_rpc", fake_rpc)
    sleeps = []
    monkeypatch.setattr(a2a.time, "sleep", lambda s: sleeps.append(s))
    result = a2a._send("http://x", SESSION, [{"text": "hi"}])
    assert a2a.reply_text(result) == "here"
    assert [m for m, _ in calls] == ["SendMessage"] * 3
    assert len({p["message"]["messageId"] for _, p in calls}) == 1
    assert sleeps == [1, 2]


def test_send_gives_up_after_bounded_not_accepted_retries(monkeypatch):
    calls = []

    def fake_rpc(url, method, params):
        calls.append(method)
        raise a2a.CoachError("a2a error: input was not accepted; retry after the session becomes available")

    monkeypatch.setattr(a2a, "_rpc", fake_rpc)
    monkeypatch.setattr(a2a.time, "sleep", lambda s: None)
    with pytest.raises(a2a.CoachError, match="input was not accepted"):
        a2a._send("http://x", SESSION, [{"text": "hi"}])
    assert len(calls) == len(a2a.NOT_ACCEPTED_BACKOFF_S) + 1


def test_send_not_accepted_then_conflict_uses_conflict_recovery(monkeypatch):
    import uuid as _uuid

    fixed = _uuid.UUID("00000000-0000-4000-8000-000000000003")
    monkeypatch.setattr(a2a.uuid, "uuid4", lambda: fixed)
    calls = []

    def fake_rpc(url, method, params):
        calls.append((method, params))
        if len(calls) == 1:
            raise a2a.CoachError("a2a error: input was not accepted; retry after the session becomes available")
        if len(calls) == 2:
            raise a2a.CoachError("a2a error: resource conflict")
        return {"task": {"id": "t12", "status": {"state": "TASK_STATE_COMPLETED"},
                         "artifacts": [{"parts": [{"text": "recovered"}]}]}}

    monkeypatch.setattr(a2a, "_rpc", fake_rpc)
    monkeypatch.setattr(a2a, "list_turns", lambda url, session: [])
    monkeypatch.setattr(a2a.time, "sleep", lambda s: None)
    result = a2a._send("http://x", SESSION, [{"text": "hi"}])
    assert a2a.reply_text(result) == "recovered"
    assert [m for m, _ in calls] == ["SendMessage", "SendMessage", "SendMessage"]
    assert len({p["message"]["messageId"] for _, p in calls}) == 1
