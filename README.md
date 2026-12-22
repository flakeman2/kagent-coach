# kagent-coach

This is the stripped-down version of the coach from the KubeCon NA 2026 talk "I Built an AI Running Coach: A Personal kagent Agent in Production". v1 (Lambda) is https://github.com/adamgordonbell/ai-running-coach.

The coach is a [kagent](https://kagent.dev) agent with one session that never ends. Activities and meals arrive by webhook, a CronJob sends a morning check-in, and you can talk to it in Telegram. All of them write into the same session. kagent's session compaction acts as its long-term memory: every few turns, older events are summarised into a "coaching memory" document.

The coach is an **exercise and nutrition coach**: the athlete has patellofemoral pain syndrome (runner's knee), so the program is strength-first and low-impact, and food is reported, estimated and patterned rather than prescribed. The domain lives entirely in the prompts, the workspace templates and the tools — the platform beneath is domain-agnostic.

## Architecture

```mermaid
flowchart LR
  watch["Your watch / app / script"] -- "POST /event (JSON)" --> svc
  cron["CronJob 06:00<br/>coach send-event morning"] -- A2A --> agent
  slack["Slack (Socket Mode)<br/>coach slack"] <-- "A2A, reply in thread" --> agent
  subgraph coachns["namespace coach"]
    svc["coach serve<br/>MCP tools + webhook"]
  end
  svc -- "A2A: [event] activity arrived" --> agent
  subgraph kagentns["namespace kagent"]
    agent["Agent coach<br/>Python ADK runtime<br/>compaction = memory"]
    model["ModelConfig<br/>OpenRouter"]
    pg[("Postgres<br/>kagent sessions + coach DB")]
  end
  agent -- "MCP (RemoteMCPServer)" --> svc
  agent --> model
  agent --> pg
  svc --> pg
  svc -- "reply (code posts it)" --> out["Slack, or the log"]
```

- `infra/` is a Pulumi Python program. It installs the kagent CRDs and chart (rendered by `helm.v4.Chart`, slimmed down for one small node), and creates a ModelConfig, a RemoteMCPServer, the `coach` Agent with compaction, the coach Deployment, the morning CronJob, and a Slack bot Deployment if Slack is configured. `infra/kagent.py` has typed wrappers for the kagent CRDs.
- `coach/` is one small Python service and image with several modes: `serve` (MCP tools plus the webhook), `send-event` (used by the CronJob), `telegram` (the bot), `slack`, `chat`, `seed` and `memory`.
- `prompts/` holds the system prompt, the compaction summarizer prompt and the event texts.
- `workspace/` holds templates for the coach's own files, `plan.md` and `athlete.md`. The coach reads and edits them with `Read`/`Write`/`Edit`. They are stored in Postgres, and the previous version is kept on every write.

## Quickstart

You need Docker, [k3d](https://k3d.io), kubectl, [Pulumi](https://www.pulumi.com/docs/install/), [uv](https://docs.astral.sh/uv/), [just](https://just.systems) and an [OpenRouter](https://openrouter.ai) key.

```bash
export OPENROUTER_API_KEY=...     # or: cd infra && pulumi config set --secret openrouterApiKey ...
just up                           # k3d cluster, image, kagent, the coach (about 5 min the first time)
just seed                         # four weeks of made-up training history
just post-run                     # POST demo-data/run.json to the webhook, print the coach's review
just event morning                # run the morning check-in CronJob now
just chat "calves are tight today, should I skip tomorrow?"
just memory                       # the latest compaction summary
just ui                           # kagent UI at http://localhost:8080
just down
```

`just up` keeps Pulumi state in `.pulumi-state/`, so you don't need a Pulumi Cloud account. To use your own backend, set `PULUMI_BACKEND_URL` and `PULUMI_CONFIG_PASSPHRASE`. The first `just up` writes the new stack's `encryptionsalt` into `infra/Pulumi.local.yaml`; that change is expected.

Stack config (`cd infra && pulumi config set <key> <value> --stack local`):

| key | default | |
|---|---|---|
| `model` | `z-ai/glm-5.3-flash` | any OpenRouter model with tool calling |
| `compactionInterval` / `compactionOverlap` / `compactionRetention` | 10 / 2 / 12 | set the interval to 3 to watch compaction fire sooner |
| `checkinSchedule` / `timezone` | `30 6 * * *` / `America/New_York` | |
| `session` | `athlete` | the kagent session (A2A contextId) that every sender uses |
| `ui` | `true` on `local` | the kagent UI |

## The activity webhook

`POST /event` on the coach service (port 8080) with JSON:

```json
{
  "id": "garmin-123456",
  "type": "Run",
  "start": "2026-11-03T07:10:00-05:00",
  "duration_min": 42,
  "distance_km": 7.1,
  "avg_hr": 144,
  "elevation_m": 60,
  "name": "Lunch run",
  "notes": "legs heavy for the first 15 min",
  "source": "watch"
}
```

| field | required | |
|---|---|---|
| `duration_min` | yes | > 0, at most 1440 |
| `type` | no, `Run` | `Run`, `TrailRun`, `VirtualRun`, `Walk`, `Hike`, `Ride`, `Strength`, `Yoga`, `Swim`, `Elliptical`, `Mobility`, `Other` |
| `start` | no, now minus duration | ISO 8601 with an offset; not in the future |
| `id` | no | your source's id; a repeat POST with the same id returns `duplicate` and is not reviewed twice |
| `distance_km`, `avg_hr`, `elevation_m`, `name`, `notes`, `source` | no | |

Unknown fields are ignored. The response is `202 {"status": "accepted", "activity_id": N}`. The review happens in the background and is posted when the coach finishes. `?wait=1` holds the response until the review is done and returns it, which is what `just post-run` uses. The service is cluster-internal. To receive webhooks from outside, put an ingress or tunnel in front of `svc/coach` and add your own auth.

## The meal webhook

Same endpoint, `"kind": "meal"`. The description is free text — the coach estimates energy and protein from it during the review and stores the numbers:

```json
{
  "kind": "meal",
  "id": "myapp-987",
  "meal": "breakfast",
  "description": "two eggs fried in butter, two slices of toast with jam, black coffee",
  "start": "2026-12-21T07:30:00-05:00"
}
```

`kcal` and `protein_g` are optional: send them only if the source already knows the numbers, otherwise leave them out and the coach's estimate fills them in. A repeat POST with the same `id` returns `duplicate`. Without `"kind"` (or with `"kind": "activity"`) the payload is an activity, so existing watch integrations keep working unchanged. Meals typed in Telegram are logged by the coach itself through its `log_meal` tool — same estimates, same table.

## The bot's icon

`assets/bot-icon.png` is the coach's face — the canonical image for the bot in any chat
platform. Applying it is manual because neither platform lets a bot set its own picture:

- **Telegram**: message [@BotFather](https://t.me/botfather) `/setuserpic`, pick the bot,
  send `assets/bot-icon.png` when prompted.
- **Slack**: the app's icon lives in the app configuration (Basic Information → Display
  Information → App icon); upload the same file.

Both platforms recompress and round the image themselves; the file is 600x600 PNG, which
covers Telegram's ~640px avatar ceiling and Slack's 512x512 guidance with room.

## Slack (optional)

1. Create a Slack app and turn on **Socket Mode**. Create an app-level token with `connections:write`; that is the `xapp-` token.
2. Add these bot token scopes: `chat:write`, `channels:history`, `groups:history`, `im:history`, `im:write`, `reactions:write`. Under **Event Subscriptions**, subscribe to the bot events `message.channels`, `message.groups` and `message.im`. Install the app and copy the `xoxb-` bot token.
3. Invite the bot to a channel, then configure:

```bash
cd infra
pulumi config set --secret slackBotToken xoxb-...   --stack local
pulumi config set --secret slackAppToken xapp-...   --stack local
pulumi config set slackChannelId C...               --stack local   # where it posts and listens
pulumi config set slackUserId U...                  --stack local   # only this person is answered
cd .. && just deploy
```

The bot answers only that user, in that channel or in a DM. Each message goes into the same session as the webhook and the check-ins. A reply in a thread is prefixed with the start of the thread's first message, so the coach knows which post you are answering. The coach's reply is posted in the same thread. Without Slack, replies are logged (`just logs`) and the whole conversation is visible in the kagent UI.

## Gotchas

- **Compaction needs the Python runtime.** The Agent uses `runtime: python` (Google ADK). The Go runtime accepts the `compaction` block and silently ignores it, so the session grows forever.
- **`ask_user` pins compaction.** kagent gives every agent a built-in `ask_user` tool. Over A2A nobody answers it, and an open call holds compaction at the events before it, so the prompt grows on every turn. The sender (`coach/src/coach/a2a.py`) answers it in the same turn ("nobody is here, make the call, ask in your reply"), and the system prompt says not to call it.
- **Describe the end of the turn.** Each event text says what to read, which tools to call, the format, and that the reply *is* the message. Tool-using models stop early or narrate if the end of the turn is left implicit. The model never posts: the sender posts the reply, so a dropped "post" tool call can't lose a message.
- **The model judges; code guarantees.** Caps live in the tools (`coach/src/coach/logic.py`). `plan_week` limits the long run to 15 min over the longest run of the last four weeks, and limits weekly run minutes to 10% over the biggest recent week. `log_activity` refuses duplicates and impossible values. Workspace paths are scoped to `/coach/*.md`. After generation, the check-in has clock times, scorekeeping words and any pasted week block scrubbed out. The week block itself is drawn by code. Never ask the prompt to do any of this.

## What the full version adds

- Peloton: class catalogue, ranked picks, and filling the athlete's Stack each morning
- A week-card renderer (the week as a PNG in each review)
- A replay/eval harness: months of real events replayed into a fresh session per model, scored by hard checks and a judge
- Health checks and alerting from outside the cluster
- Tailscale Funnel for the public webhook, and tailnet-only access to the UI and Postgres
- An OVH managed Kubernetes stack, plus nightly `pg_dump` backups

## Development

```bash
just test        # pytest + ruff for coach/
```

## Port to kagent 1.0 (in progress, `port/kagent-1.0` branch)

Upstream moved from 0.10.x (`kagent.dev/v1alpha2`, Pulumi) to 1.0
(`api.kagent.dev/v1alpha3`, plain YAML — this cluster's manifests live in
rasberry-pi-dramble). The coach app itself needed source changes:

Done on this branch:

- **`A2A-Version: 1.0` header** on every `message/send` — kagent 1.0 speaks
  A2A protocol 1.0 and rejects unversioned requests; the 0.10 client never
  sent it.
- **Session UUID validation** — 1.0 resolves `contextId` to an existing
  Session and validates it as a UUID. The 0.10-era alias (`athlete`) is now a
  server-side error, so `ask_coach` fails fast with instructions instead of a
  cryptic JSON-RPC error. The session is created once (UI or controller API)
  and its UUID lands in `COACH_SESSION` for both the Deployment and the
  CronJob.

Pending, by design (needs a live 1.0 controller — see the cluster's
`docs/kagent.md` wave plan):

- **`coach memory`** — the 0.10 reader walked `event.data` as JSON
  (`actions.compaction.compacted_content.parts[].text`). In 1.0.1 the events
  live in `session_task_event` keyed by `history_id` (join:
  `session_record.id -> history_id`), and `data` is **protobuf-marshaled
  `a2a.Task`** — `go/core/internal/database/task_events.go`:
  `row.Data, err = proto.Marshal(task)`. No JSON walk can read that, and the
  coach deliberately carries no protobuf stack. The two candidate designs,
  to be decided against the live controller:
  1. a pure-HTTP reader via the controller's session/task API (preferred —
     the app already speaks A2A over HTTP; zero new dependencies), or
  2. decoding `data` in Python with the A2A proto classes (a new dependency).
- **End-to-end A2A shapes** — the response envelope of `message/send` kept
  its task/artifacts/status shape, but no request has been made against a
  live 1.0 controller yet.

The Pulumi program in `infra/` and the `justfile` (a k3d demo harness) are
not on this path: the cluster repo's manifests replace the former, plain
commands replace the latter.
