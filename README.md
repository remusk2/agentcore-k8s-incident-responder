# agentcore-k8s-incident-responder

Kubernetes root-cause triage with a human approval gate, built on [Strands Agents](https://strandsagents.com)
and packaged for [Amazon Bedrock AgentCore Runtime](https://docs.aws.amazon.com/bedrock-agentcore/).

License: Apache 2.0

## Why

During an incident, on-call engineers spend a lot of time correlating pod state, events, logs, DNS and recent
rollouts before they know what broke. An agent can do that legwork, but an agent with write access to
production is too risky.

This project splits the two. The agent investigates with read-only tools and writes a root-cause report. If a
known-safe action would fix the problem, it can propose one, and nothing happens until a person approves it.

## How it works

```mermaid
flowchart TD
    CLI([On-call CLI]) --> Agent
    Invoke([AgentCore Runtime invocation]) --> Agent[Strands agent<br/>Claude on Amazon Bedrock]
    Agent <-->|MCP over stdio| Tools[k8s_readonly_server<br/>pods, events, logs, rollouts, CoreDNS]
    Tools -->|get and list only| K8s[(Kubernetes API)]
    Agent --> Report[Root-cause report<br/>+ optional proposal]
    Report -->|Runtime| Done([Returned as JSON, never executed])
    Report -->|CLI| Gate{Human approval}
    Gate -->|y| Exec[kubectl rollout undo / restart]
    Gate -->|anything else| Stop([Nothing changes])
    Exec --> K8s
```

### Safety model

- **The model never writes a command.** It picks `rollout_undo` or `rollout_restart` from a fixed list. The
  cluster, namespace and deployment come from the operator, so text injected through logs or events cannot
  change the target.
- **The preview comes from the cluster, not the model.** The gate shows the exact command, replica counts and
  the revision being restored. Rollbacks are pinned to that revision, and execution stops if the deployment
  changed after the preview.
- **Triage and remediation use separate credentials.** Triage works with the get/list-only role in
  [`deploy/readonly-rbac.yaml`](deploy/readonly-rbac.yaml), which cannot read Secrets.
- **Your current kubectl context is never used implicitly.** You have to name one.
- **Approval needs an interactive terminal.** Piped input is refused, and the Runtime path has no way to execute.

Pod logs and events are sent to the model on Amazon Bedrock. If your apps log sensitive data, account for that
before pointing this at a real cluster.

## Quick start (local kind cluster)

You need Python 3.11+, Docker, [kind](https://kind.sigs.k8s.io), kubectl, and AWS credentials for an account
with access to a Claude model on Amazon Bedrock.

```bash
git clone https://github.com/remusk2/agentcore-k8s-incident-responder.git
cd agentcore-k8s-incident-responder
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Deploys a healthy checkout-api, then a revision with a typo in DB_HOST.
# Uses its own kubeconfig in .demo/, so ~/.kube/config is not touched.
./deploy/kind-demo/setup_broken_workload.sh
export KUBECONFIG=$PWD/.demo/kubeconfig

# Report only
python -m agent.main --context incident-demo-readonly --deployment checkout-api

# Report, then prompt for approval if the agent proposes a fix
python -m agent.main --context incident-demo-readonly --deployment checkout-api \
  --remediation-context kind-incident-demo

./deploy/kind-demo/teardown.sh
```

The default model is `us.anthropic.claude-sonnet-5-6`. Set `MODEL_ID` to use another Bedrock model ID or
inference profile, and `AWS_REGION` to pick the region.

## AgentCore Runtime

`python -m agent.main --serve` starts the Runtime HTTP server on port 8080 (`/ping` and `/invocations`):

```bash
K8S_CONTEXT=incident-demo-readonly python -m agent.main --serve
curl localhost:8080/invocations -H 'content-type: application/json' \
  -d '{"namespace": "default", "deployment": "checkout-api"}'
```

The response holds the report and any proposal. The cluster is fixed by `K8S_CONTEXT` on the server; callers
cannot choose it. Deployment to AWS is not automated yet (see the roadmap).

## Diagnostic tools

| Tool | What it returns |
| --- | --- |
| `get_failing_pods` | Crashing, pending, unready, failed or OOMKilled pods, with reasons |
| `get_recent_namespace_events` | Latest Warning events, newest first |
| `get_pod_logs` | Last 50 log lines, including the previous crashed container |
| `get_rollout_history` | Replica status and what changed in each revision (env var names only, no values) |
| `get_coredns_health` | CoreDNS replicas, restarts and recent errors |

To use them from another MCP client, run `K8S_CONTEXT=<context> python -m mcp_servers.k8s_readonly_server`.

## Development

```bash
pip install -r requirements-dev.txt
pytest
ruff check . && ruff format --check .
```

The tests need no cluster or AWS account.

## Roadmap

- [x] Read-only pod, event, log, rollout and CoreDNS diagnostics over MCP
- [x] Human approval gate for remediation
- [ ] Terraform module for AgentCore Runtime, with cluster access from the runtime
- [ ] Serve the diagnostic tools through AgentCore Gateway
- [ ] Approval flow for Runtime invocations (Slack or similar)
- [ ] OpenTelemetry traces covering tool calls and approval decisions
- [ ] EKS Pod Identity and IRSA trust-policy checks
- [ ] VPC CNI IP exhaustion checks
- [ ] Argo CD sync status and rollback
- [ ] PagerDuty and Alertmanager webhooks

## License

[Apache 2.0](LICENSE)
