# kagent-coach

A stripped-down version of the AI running coach from the KubeCon + CloudNativeCon North America 2026 talk *"I Built an AI Running Coach: A Personal kagent Agent in Production"*.

The coach is a single [kagent](https://kagent.dev) agent on Kubernetes. Runs, a morning schedule and Slack chat all arrive as events in one long conversation. kagent's compaction rewrites that conversation into a memory document every few turns. The whole thing is one [Pulumi](https://www.pulumi.com) program.

**Status:** the code lands here before the talk (Nov 9–12, 2026). It includes:

- kagent + Postgres on a local k3d cluster, deployed by Pulumi
- the coach `Agent`, with compaction and a fixed-section memory prompt
- a small MCP tools server, plus `plan.md` / `athlete.md` the coach reads and edits
- an activity webhook, a morning CronJob, and two-way Slack chat (Socket Mode)

The v1 of the coach (a Lambda pipeline) is at [ai-running-coach](https://github.com/adamgordonbell/ai-running-coach).
