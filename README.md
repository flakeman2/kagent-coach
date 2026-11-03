# kagent-coach

This is the stripped-down version of the coach from the KubeCon NA 2026 talk "I Built an AI Running Coach: A Personal kagent Agent in Production". v1 (Lambda) is https://github.com/adamgordonbell/ai-running-coach.

The coach is a [kagent](https://kagent.dev) agent with one session that never ends. Activities arrive by webhook, a CronJob sends a morning check-in, and you can talk to it in Slack. All three write into the same session. kagent's session compaction acts as its long-term memory: every few turns, older events are summarised into a "coaching memory" document.

## Architecture

```mermaid
flowchart LR
  watch["Your watch / app / script"] -- "POST /event (JSON)" --> svc
  cron["CronJob 06:30<br/>coach send-event morning"] -- A2A --> agent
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
- `coach/` is one small Python service and image with several modes: `serve` (MCP tools plus the webhook), `send-event` (used by the CronJob), `slack` (the bot), `chat`, `seed` and `memory`.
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
| `type` | no, `Run` | `Run`, `TrailRun`, `VirtualRun`, `Walk`, `Hike`, `Ride`, `Strength`, `Yoga`, `Swim`, `Other` |
| `start` | no, now minus duration | ISO 8601 with an offset; not in the future |
| `id` | no | your source's id; a repeat POST with the same id returns `duplicate` and is not reviewed twice |
| `distance_km`, `avg_hr`, `elevation_m`, `name`, `notes`, `source` | no | |

Unknown fields are ignored. The response is `202 {"status": "accepted", "activity_id": N}`. The review happens in the background and is posted when the coach finishes. `?wait=1` holds the response until the review is done and returns it, which is what `just post-run` uses. The service is cluster-internal. To receive webhooks from outside, put an ingress or tunnel in front of `svc/coach` and add your own auth.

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
