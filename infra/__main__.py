"""kagent + a running coach agent, on one small cluster.

- kagent (CRDs + chart), rendered by Pulumi into native resources (helm.v4.Chart, no Helm release),
  slimmed for one small node: no demo agents, no built-in tool servers, the bundled Postgres.
- A ModelConfig on OpenRouter, the `coach` Agent (Python ADK runtime, compaction as memory) and a
  RemoteMCPServer pointing at the coach service.
- The coach service (coach/): MCP tools + the activity webhook, a morning CronJob, and the Slack
  bot when Slack tokens are configured.
"""

import os
from pathlib import Path

import pulumi
import pulumi_kubernetes as k8s

import kagent as kg

ROOT = Path(__file__).resolve().parent.parent
config = pulumi.Config()

kube_context = config.get("kubeContext") or "k3d-kagent-coach"
kagent_version = config.get("kagentVersion") or "0.10.3"
model = config.get("model") or "z-ai/glm-5.3-flash"
image = config.get("image") or "kagent-coach:dev"
session = config.get("session") or "athlete"  # the one kagent session every sender writes into
tz = config.get("timezone") or "America/New_York"

# The OpenRouter key: stack config (`pulumi config set --secret openrouterApiKey ...`), or the
# OPENROUTER_API_KEY environment variable so `just up` works without writing it to a file.
openrouter_key = config.get_secret("openrouterApiKey")
if openrouter_key is None:
    env_key = os.environ.get("OPENROUTER_API_KEY")
    if not env_key:
        raise pulumi.RunError("set an OpenRouter key: pulumi config set --secret openrouterApiKey <key>, "
                              "or export OPENROUTER_API_KEY")
    openrouter_key = pulumi.Output.secret(env_key)

# Slack is optional. With both tokens the Slack bot runs and replies are posted to Slack;
# without them replies are logged (and the whole conversation is in the kagent UI).
slack_bot_token = config.get_secret("slackBotToken")
slack_app_token = config.get_secret("slackAppToken")
slack_channel_id = config.get("slackChannelId") or ""
slack_user_id = config.get("slackUserId") or ""
slack = bool(slack_bot_token and slack_app_token)

provider = k8s.Provider("cluster", context=kube_context)
opts = pulumi.ResourceOptions(provider=provider)

# --- kagent ------------------------------------------------------------------------------------

ns = k8s.core.v1.Namespace("kagent", metadata={"name": "kagent"}, opts=opts)
ns_name = ns.metadata.name

openrouter_secret = k8s.core.v1.Secret(
    "openrouter",
    metadata={"name": "kagent-openrouter", "namespace": ns_name},
    string_data={"OPENROUTER_API_KEY": openrouter_key},
    opts=opts,
)

crds = k8s.helm.v4.Chart(
    "kagent-crds",
    chart="oci://ghcr.io/kagent-dev/kagent/helm/kagent-crds",
    version=kagent_version,
    namespace=ns_name,
    opts=opts,
)

OPENROUTER = "https://openrouter.ai/api/v1"
demo_agents = [
    "k8s-agent", "kgateway-agent", "istio-agent", "promql-agent", "observability-agent",
    "argo-rollouts-agent", "helm-agent", "cilium-policy-agent", "cilium-manager-agent", "cilium-debug-agent",
]
kagent = k8s.helm.v4.Chart(
    "kagent",
    chart="oci://ghcr.io/kagent-dev/kagent/helm/kagent",
    version=kagent_version,
    namespace=ns_name,
    values={
        # Only the controller, the UI and the bundled Postgres.
        **{a: {"enabled": False} for a in demo_agents},
        "kagent-tools": {"enabled": False},
        "grafana-mcp": {"enabled": False},
        "kmcp": {"enabled": False},
        # The chart's defaults request several times what this uses; sized for one small node.
        "ui": {"replicas": 1 if config.get_bool("ui") else 0},  # no ui.enabled in the chart
        "controller": {"resources": {"requests": {"cpu": "100m", "memory": "64Mi"},
                                     "limits": {"cpu": "1", "memory": "256Mi"}}},
        # Bundled Postgres: dev/eval grade, user/password/db hardcoded to `kagent` by the chart and
        # reachable only inside the cluster. Use database.postgres.url for anything real.
        "database": {"postgres": {"bundled": {
            "storage": "1Gi",
            "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "384Mi"}},
        }}},
        # The default ModelConfig (used by agents made in the UI) on the same OpenRouter key.
        "providers": {"default": "openAI", "openAI": {
            "provider": "OpenAI", "model": model,
            "apiKeySecretRef": "kagent-openrouter", "apiKeySecretKey": "OPENROUTER_API_KEY",
            "config": {"baseUrl": OPENROUTER},
        }},
    },
    opts=pulumi.ResourceOptions(provider=provider, depends_on=[crds, openrouter_secret]),
)

coach_model = kg.ModelConfig(
    "coach-model", namespace=ns_name, model=model,
    api_key_secret="kagent-openrouter", api_key_secret_key="OPENROUTER_API_KEY",
    openai=kg.OpenAIParams(base_url=OPENROUTER, timeout=120),
    default_headers={"X-Title": "kagent-coach"},
    opts=pulumi.ResourceOptions(provider=provider, depends_on=[kagent]),
)

# --- the coach service -------------------------------------------------------------------------

app_ns = k8s.core.v1.Namespace("coach", metadata={"name": "coach"}, opts=opts)
app_ns_name = app_ns.metadata.name

pg = "kagent:kagent@kagent-postgresql.kagent.svc:5432"  # the chart's bundled credentials, see above
db_secret = k8s.core.v1.Secret(
    "coach-db",
    metadata={"name": "coach-db", "namespace": app_ns_name},
    string_data={
        "DATABASE_URL": f"postgres://{pg}/coach?sslmode=disable",  # the coach's own database
        "KAGENT_DATABASE_URL": f"postgres://{pg}/kagent?sslmode=disable",  # read by `coach memory`
    },
    opts=opts,
)
env_from = [{"secretRef": {"name": "coach-db"}}]
if slack:
    k8s.core.v1.Secret(
        "coach-slack",
        metadata={"name": "coach-slack", "namespace": app_ns_name},
        string_data={"SLACK_BOT_TOKEN": slack_bot_token, "SLACK_APP_TOKEN": slack_app_token},
        opts=opts,
    )
    env_from.append({"secretRef": {"name": "coach-slack"}})

env = [
    {"name": "COACH_A2A_URL", "value": "http://kagent-controller.kagent:8083/api/a2a/kagent/coach/"},
    {"name": "COACH_SESSION", "value": session},
    {"name": "ATHLETE_TZ", "value": tz},
    {"name": "SLACK_CHANNEL_ID", "value": slack_channel_id},
    {"name": "SLACK_USER_ID", "value": slack_user_id},
]


def md_files(d: Path) -> dict:
    return {f.name: f.read_text() for f in sorted(d.glob("*.md"))}


# Event texts (prompts/events/*.md) and the workspace templates (workspace/*.md), mounted into the
# pods. The workspace is copied into the database the first time it is empty; after that the
# coach owns it (Read/Write/Edit), and `just seed --reset-workspace` reloads the templates.
# A data change replaces a ConfigMap; the names are fixed, so delete first.
replace_opts = pulumi.ResourceOptions(provider=provider, delete_before_replace=True)
events_cm = k8s.core.v1.ConfigMap(
    "coach-events", metadata={"name": "coach-events", "namespace": app_ns_name},
    data=md_files(ROOT / "prompts" / "events"), opts=replace_opts)
seed_cm = k8s.core.v1.ConfigMap(
    "workspace-seed", metadata={"name": "workspace-seed", "namespace": app_ns_name},
    data=md_files(ROOT / "workspace"), opts=replace_opts)
volumes = [{"name": "events", "configMap": {"name": "coach-events"}},
           {"name": "seed", "configMap": {"name": "workspace-seed"}}]
mounts = [{"name": "events", "mountPath": "/prompts/events", "readOnly": True},
          {"name": "seed", "mountPath": "/seed", "readOnly": True}]
small = {"requests": {"cpu": "20m", "memory": "96Mi"}, "limits": {"memory": "256Mi"}}


def container(name: str, args: list[str], **extra) -> dict:
    return {"name": name, "image": image, "imagePullPolicy": "IfNotPresent", "args": args,
            "envFrom": env_from, "env": env, "volumeMounts": mounts, "resources": small, **extra}


labels = {"app": "coach"}
coach_deploy = k8s.apps.v1.Deployment(
    "coach",
    metadata={"name": "coach", "namespace": app_ns_name},
    spec={
        "replicas": 1,
        "selector": {"matchLabels": labels},
        "template": {"metadata": {"labels": labels}, "spec": {
            # A review in flight (up to 5 min) finishes before the pod goes.
            "terminationGracePeriodSeconds": 330,
            "containers": [container("coach", ["serve"], ports=[{"containerPort": 8080}],
                                     readinessProbe={"httpGet": {"path": "/healthz", "port": 8080}})],
            "volumes": volumes,
        }},
    },
    opts=pulumi.ResourceOptions(provider=provider, depends_on=[kagent, db_secret, events_cm, seed_cm]),
)
k8s.core.v1.Service(
    "coach",
    metadata={"name": "coach", "namespace": app_ns_name},
    spec={"selector": labels, "ports": [{"name": "http", "port": 8080, "targetPort": 8080}]},
    opts=opts,
)

# --- the agent ---------------------------------------------------------------------------------

tools_server = kg.RemoteMCPServer(
    "coach-tools", namespace=ns_name,
    description="Coach tools: training state, activities, notes, week plan, workspace files",
    url="http://coach.coach:8080/mcp",
    opts=pulumi.ResourceOptions(provider=provider, depends_on=[kagent, coach_deploy]),
)
coach_tools = ["get_training_state", "get_recent_activities", "log_activity", "save_note", "plan_week",
               "Read", "Write", "Edit", "Glob"]  # no posting tool: the sender posts the reply

coach = kg.Agent(
    "coach", namespace=ns_name,
    description="Running coach: reviews activities, sends the morning check-in, answers the athlete",
    model_config="coach-model",
    system_message=(ROOT / "prompts" / "coach-system.md").read_text(),
    tools=[kg.McpTools(server="coach-tools", tool_names=coach_tools)],
    runtime="python",  # Google ADK: the runtime that implements compaction (the Go one ignores it)
    resources={"requests": {"cpu": "100m", "memory": "300Mi"}, "limits": {"cpu": "2", "memory": "640Mi"}},
    # One session forever; compaction is the long-term memory. Every `interval` turns ADK
    # summarises the older events with the summarizer prompt and keeps the last `retention` raw.
    compaction=kg.Compaction(
        interval=config.get_int("compactionInterval") or 10,
        overlap=config.get_int("compactionOverlap") or 2,
        retention=config.get_int("compactionRetention") or 12,
        summarizer_model="coach-model",
        prompt_template=(ROOT / "prompts" / "coach-summarizer.md").read_text(),
    ),
    opts=pulumi.ResourceOptions(provider=provider, depends_on=[tools_server, coach_model]),
)

# --- senders -----------------------------------------------------------------------------------

# The morning check-in: one A2A turn, the reply posted by code. Run it now with
#   kubectl -n coach create job --from=cronjob/morning-checkin checkin-now   (or `just event morning`)
k8s.batch.v1.CronJob(
    "morning-checkin",
    metadata={"name": "morning-checkin", "namespace": app_ns_name},
    spec={
        "schedule": config.get("checkinSchedule") or "30 6 * * *",
        "timeZone": tz,
        "suspend": config.get_bool("checkinSuspended") or False,
        "startingDeadlineSeconds": 3 * 3600,  # a missed slot still runs within 3 h, then it's skipped
        "concurrencyPolicy": "Forbid",
        "jobTemplate": {"spec": {
            "backoffLimit": 0,  # a retry would post twice
            "ttlSecondsAfterFinished": 3 * 86400,
            "template": {"spec": {
                "restartPolicy": "Never",
                "containers": [container("checkin", ["send-event", "morning"])],
                "volumes": volumes,
            }},
        }},
    },
    opts=pulumi.ResourceOptions(provider=provider, depends_on=[coach]),
)

if slack:
    # Socket Mode is an outbound websocket: no Service, no ingress. One replica, Recreate, so two
    # sockets never race for the same message.
    k8s.apps.v1.Deployment(
        "slack-bot",
        metadata={"name": "slack-bot", "namespace": app_ns_name},
        spec={
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": {"app": "slack-bot"}},
            "template": {"metadata": {"labels": {"app": "slack-bot"}}, "spec": {
                "containers": [container("slack-bot", ["slack"])],
                "volumes": volumes,
            }},
        },
        opts=pulumi.ResourceOptions(provider=provider, depends_on=[coach]),
    )

pulumi.export("model", model)
pulumi.export("session", session)
pulumi.export("slack", slack)
