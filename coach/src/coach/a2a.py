"""Talking to the coach agent over A2A (JSON-RPC SendMessage to the kagent controller).

Every sender (webhook, CronJob, Slack bot) uses the same contextId, so everything lands in one
kagent session. That session's compaction summary is the coach's long-term memory.
"""

from __future__ import annotations

import logging
import time
import uuid

import httpx

from .store import Store

log = logging.getLogger(__name__)

# kagent gives every agent a built-in `ask_user` tool. Called over A2A, it parks the turn as
# `input-required` waiting for a UI to answer, and an unanswered call pins ADK compaction to the
# events before it, forever: the prompt grows without bound. So the sender answers it in the
# same turn with this, and the coach finishes and asks in plain text instead.
ASK_USER_ANSWER = ("Nobody is here to answer this right now. Make the sensible call yourself, say what you "
                   "assumed, and put the question to the athlete in your reply so they can correct it.")

TURN_TIMEOUT_S = 300

# kagent 1.0 speaks A2A protocol 1.0 and rejects unversioned requests;
# the 0.10 client never sent this header.
A2A_HEADERS = {"A2A-Version": "1.0"}

# A2A 1.0 wire names (a2a-go v2, as shipped in kagent 1.0): the JSON-RPC method
# mirrors the gRPC binding (SendMessage, not message/send), roles and task
# states are the proto enum names, and parts are flat — the discriminator is
# which key is present, there is no "kind" field.
ROLE_USER = "ROLE_USER"
STATE_COMPLETED = "TASK_STATE_COMPLETED"
STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
TERMINAL_STATES = (STATE_COMPLETED, "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")
CONFLICT_RETRY_S = 30    # a conflict means the session is busy; give it a beat
CONFLICT_POLL_S = 15     # then poll the conflicted send's task at this interval
# kagent's ErrSendNotAccepted ("input was not accepted; retry after the session
# becomes available", reason KAGENT_SEND_NOT_ACCEPTED, retryAfterMs 100) proves
# NO dispatch occurred, so a plain retry is safe - unlike a resource conflict,
# which is at-least-once and needs the messageId lookup. The actor may be
# resuming or recovering from a crash, so give it ~70s rather than 100ms.
NOT_ACCEPTED_BACKOFF_S = (1, 2, 3, 5, 8, 10, 10, 10, 10, 10)


class CoachError(RuntimeError):
    pass


def _rpc(url: str, method: str, params: dict) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = httpx.post(url, json=body, headers=A2A_HEADERS, timeout=TURN_TIMEOUT_S)
    r.raise_for_status()
    d = r.json()
    if d.get("error"):
        raise CoachError(f"a2a error: {d['error'].get('message')}")
    return d.get("result") or {}


def _unwrap(result: dict) -> dict:
    # SendMessage's result is a oneof that marshals in a single-key envelope:
    # {"task": {...}} or {"message": {...}}. Unwrap it so callers see the Task.
    for key in ("task", "message"):
        if isinstance(result.get(key), dict):
            return result[key]
    return result


def _find_task_by_message(url: str, session: str, message_id: str) -> dict | None:
    """The task (if any) whose history carries our messageId - the only safe way
    to recognize a conflicted send that still executed, instead of resending and
    duplicating the turn."""
    for t in list_turns(url, session):
        for m in t.get("history") or []:
            if m.get("messageId") == message_id:
                return t
    return None


def _wait_for_terminal(url: str, task: dict) -> dict:
    deadline = time.monotonic() + TURN_TIMEOUT_S
    while True:
        state = (task.get("status") or {}).get("state")
        if state in TERMINAL_STATES:
            return task
        if time.monotonic() > deadline:
            raise CoachError(f"coach task {task.get('id')} stuck in {state!r} after a conflict")
        time.sleep(CONFLICT_POLL_S)
        task = _rpc(url, "GetTask", {"id": task["id"]})


def _recover_conflict(url: str, session: str, msg: dict) -> dict:
    """A resource conflict is at-least-once: find the send's task by messageId
    and wait for it; resend once with the SAME messageId only if it never landed."""
    message_id = msg["messageId"]
    t = _find_task_by_message(url, session, message_id)
    if t is not None:
        return _wait_for_terminal(url, t)
    time.sleep(CONFLICT_RETRY_S)
    try:
        return _unwrap(_rpc(url, "SendMessage", {"message": msg}))
    except CoachError as e2:
        if "resource conflict" not in str(e2):
            raise
        t = _find_task_by_message(url, session, message_id)
        if t is None:
            raise
        return _wait_for_terminal(url, t)


def _send(url: str, session: str, parts: list[dict], task_id: str | None = None) -> dict:
    message_id = str(uuid.uuid4())
    msg = {"role": ROLE_USER, "messageId": message_id, "contextId": session, "parts": parts}
    if task_id:
        msg["taskId"] = task_id
    for delay in (*NOT_ACCEPTED_BACKOFF_S, None):
        try:
            return _unwrap(_rpc(url, "SendMessage", {"message": msg}))
        except CoachError as e:
            text = str(e)
            if "input was not accepted" in text:
                # No dispatch occurred (kagent's KAGENT_SEND_NOT_ACCEPTED). Keep
                # the same messageId on every attempt: if a send somehow did land
                # and this was a repeat, the id lets the gateway deduplicate
                # instead of starting a second turn. Seen live 2026-12-29, when
                # a failed post-turn compaction left the runtime unavailable.
                if delay is None:
                    raise
                time.sleep(delay)
                continue
            if "resource conflict" in text:
                return _recover_conflict(url, session, msg)
            raise
    raise AssertionError("unreachable")


def list_turns(url: str, session: str) -> list[dict]:
    """Every turn of the session, oldest first, coach replies (artifacts) included.

    This is the A2A projection the controller persists and serves over its
    gateway - the two-way transcript. It is not the ADK-level session (tool
    calls, compaction summaries), which lives in a SQLite DB inside the actor's
    sandbox and is not reachable from outside.
    """
    tasks: list[dict] = []
    token = ""
    while True:
        params = {"contextId": session, "pageSize": 50, "includeArtifacts": True}
        if token:
            params["pageToken"] = token
        result = _rpc(url, "ListTasks", params)
        tasks += result.get("tasks") or []
        token = result.get("nextPageToken") or ""
        if not token:
            return tasks


def reply_text(result: dict) -> str:
    # Parts are flat in A2A 1.0: a text part is {"text": "..."}; data parts have no "text" key.
    texts = [p.get("text", "") for a in result.get("artifacts") or [] for p in a.get("parts") or []]
    if not any(t.strip() for t in texts):  # input-required: the words are in status.message
        msg = (result.get("status") or {}).get("message") or {}
        texts = [p.get("text", "") for p in msg.get("parts") or []]
    return "".join(texts).strip()


def ask_coach(store: Store, url: str, session: str, text: str) -> str:
    """One turn: send `text` into the session, return the coach's final words."""
    # kagent 1.0 resolves contextId to an existing Session and validates it as
    # a UUID; the 0.10-era alias ("athlete") is now a hard server-side error.
    # The session is created once (UI or controller API) and its UUID is set in
    # COACH_SESSION for both the Deployment and the CronJob.
    try:
        uuid.UUID(session)
    except (ValueError, AttributeError):
        raise CoachError(
            f"COACH_SESSION={session!r} is not a session UUID. kagent 1.0 requires an "
            "existing Session's UUID (create the session once, then set COACH_SESSION "
            "in both pod specs)."
        ) from None
    with store.turn_lock():
        result = _send(url, session, [{"text": text}])
        state = (result.get("status") or {}).get("state")
        if state == STATE_INPUT_REQUIRED:
            log.info("coach called ask_user; answering it so the turn (and compaction) can finish")
            answer = [{"data": {"decision_type": "approve",
                                "ask_user_answers": [{"answer": [ASK_USER_ANSWER]}]}}]
            result = _send(url, session, answer, task_id=result.get("id"))
            state = (result.get("status") or {}).get("state")
    if state not in (STATE_COMPLETED, STATE_INPUT_REQUIRED):
        raise CoachError(f"coach task ended {state!r}")
    reply = reply_text(result)
    if not reply:
        raise CoachError("coach replied with no text")
    return reply
