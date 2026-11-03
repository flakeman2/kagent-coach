# A running coach on kagent, locally on k3d.  `just up`, then `just seed`, `just post-run`, `just event morning`.

cluster := "kagent-coach"
k := "kubectl --context k3d-kagent-coach"

# Pulumi state stays in this directory (no Pulumi Cloud account needed). Override both to use your own backend.
export PULUMI_BACKEND_URL := env("PULUMI_BACKEND_URL", "file://" + justfile_directory() + "/.pulumi-state")
export PULUMI_CONFIG_PASSPHRASE := env("PULUMI_CONFIG_PASSPHRASE", "local-demo")

default:
    @just --list

# k3d cluster + image + kagent + the coach (needs OPENROUTER_API_KEY or `pulumi config set --secret openrouterApiKey`)
up: cluster image deploy

# Create the k3d cluster if it isn't there (one server node, no traefik)
cluster:
    k3d cluster list {{cluster}} >/dev/null 2>&1 || k3d cluster create {{cluster}} --kubeconfig-switch-context=false --agents 0 --k3s-arg "--disable=traefik@server:0" --wait

# Build the coach image and load it into the cluster
image:
    docker build -t kagent-coach:dev coach
    k3d image import kagent-coach:dev -c {{cluster}}

# pulumi up the local stack, then roll the coach onto the freshly imported image
deploy:
    mkdir -p .pulumi-state
    cd infra && (pulumi stack select local 2>/dev/null || pulumi stack init local) && pulumi up --yes --skip-preview --stack local
    {{k}} -n coach rollout restart deploy/coach
    {{k}} -n coach rollout status deploy/coach --timeout=180s
    {{k}} -n kagent wait --for=condition=Ready agent/coach --timeout=300s

# Replace the activities with demo-data/history.json (add --reset-workspace to reload plan.md/athlete.md)
seed *args:
    {{k}} -n coach exec -i deploy/coach -- coach seed - {{args}} < demo-data/history.json

# POST an activity to the webhook and wait for the coach's review
post-run file="demo-data/run.json":
    #!/usr/bin/env bash
    set -euo pipefail
    {{k}} -n coach port-forward svc/coach 18080:8080 >/dev/null 2>&1 &
    pf=$!; trap 'kill $pf' EXIT; sleep 2
    curl -sS -X POST "http://localhost:18080/event?wait=1" -H 'content-type: application/json' --data @{{file}} \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.pop("reply","")); print(json.dumps(d))'

# A scheduled turn: `morning` runs the real CronJob; any other name/text goes through `coach send-event`
event name="morning":
    #!/usr/bin/env bash
    set -euo pipefail
    if [ "{{name}}" = morning ]; then
      job="morning-now-$(date +%s)"
      {{k}} -n coach create job --from=cronjob/morning-checkin "$job"
      {{k}} -n coach wait --for=condition=complete "job/$job" --timeout=360s || true
      {{k}} -n coach logs "job/$job"
    else
      {{k}} -n coach exec deploy/coach -- coach send-event "{{name}}"
    fi

# Talk to the coach as the athlete, without Slack
chat +text:
    {{k}} -n coach exec deploy/coach -- coach chat "{{text}}"

# The latest compaction summary: the coach's long-term memory
memory:
    {{k}} -n coach exec deploy/coach -- coach memory

# The kagent UI at http://localhost:8080 (the conversation: Agents > coach > session "athlete")
ui:
    {{k}} -n kagent port-forward svc/kagent-ui 8080:8080

logs:
    {{k}} -n coach logs deploy/coach -f

# Unit tests and lint for the coach service
test:
    cd coach && uv run pytest -q && uv run ruff check .

# Delete the cluster and the local Pulumi stack
down:
    -cd infra && pulumi stack rm local --yes --force
    k3d cluster delete {{cluster}}
