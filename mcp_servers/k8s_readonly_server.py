"""Read-only Kubernetes diagnostics over MCP (stdio). Every call here is a get, list or log read."""

import json
import os
from datetime import UTC, datetime

from kubernetes import client, config
from kubernetes.client.rest import ApiException
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("k8s-readonly-diagnostics")

REVISION = "deployment.kubernetes.io/revision"
MAX_LOG_CHARS = 8000


def _api_client() -> client.ApiClient:
    context = os.environ.get("K8S_CONTEXT")
    if context:
        return config.new_client_from_config(context=context)
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()
        return client.ApiClient()
    # Never fall back to the kubeconfig's current context: it may be a cluster nobody meant to query.
    raise RuntimeError("K8S_CONTEXT is not set and this is not running in a cluster")


def _api_error(exc: ApiException) -> dict:
    try:
        detail = json.loads(exc.body)["message"]
    except (TypeError, ValueError, KeyError):
        detail = exc.reason
    return {"error": f"Kubernetes API error {exc.status}: {detail}"}


def _container_issues(pod) -> list[str]:
    issues = []
    statuses = (pod.status.init_container_statuses or []) + (pod.status.container_statuses or [])
    for cs in statuses:
        state, last = cs.state, cs.last_state
        if (
            state
            and state.waiting
            and state.waiting.reason not in (None, "ContainerCreating", "PodInitializing")
        ):
            issues.append(
                f"{cs.name}: waiting ({state.waiting.reason}) {state.waiting.message or ''}".strip()
            )
        for term in (state and state.terminated, last and last.terminated):
            if term and (term.exit_code != 0 or term.reason == "OOMKilled"):
                issues.append(f"{cs.name}: terminated ({term.reason}, exit {term.exit_code})")
        if cs.restart_count:
            issues.append(f"{cs.name}: {cs.restart_count} restarts")
    return issues


def _not_ready(pod) -> str | None:
    for cond in pod.status.conditions or []:
        if cond.type in ("PodScheduled", "Ready") and cond.status != "True":
            return f"{cond.type}=False: {cond.reason or ''} {cond.message or ''}".strip()
    return None


@mcp.tool()
def get_failing_pods(namespace: str = "default") -> list[dict]:
    """List pods that are crashing, pending, not ready, failed or OOMKilled, with the reason for each."""
    try:
        pods = client.CoreV1Api(_api_client()).list_namespaced_pod(namespace).items
    except ApiException as exc:
        return [_api_error(exc)]
    findings = []
    for pod in pods:
        if pod.status.phase == "Succeeded":
            continue
        issues, not_ready = _container_issues(pod), _not_ready(pod)
        if pod.status.phase != "Running" or issues or not_ready:
            findings.append(
                {
                    "pod": pod.metadata.name,
                    "node": pod.spec.node_name,
                    "phase": pod.status.phase,
                    "not_ready": not_ready,
                    "issues": issues,
                }
            )
    return findings or [{"status": "healthy", "message": f"No failing pods in {namespace}"}]


def _event_time(ev) -> datetime:
    series_time = ev.series.last_observed_time if ev.series else None
    return (
        series_time
        or ev.last_timestamp
        or ev.event_time
        or ev.metadata.creation_timestamp
        or datetime.min.replace(tzinfo=UTC)
    )


@mcp.tool()
def get_recent_namespace_events(namespace: str = "default", limit: int = 15) -> list[dict]:
    """Fetch the most recent Warning events in a namespace, newest first."""
    try:
        events = (
            client.CoreV1Api(_api_client())
            .list_namespaced_event(namespace, field_selector="type=Warning")
            .items
        )
    except ApiException as exc:
        return [_api_error(exc)]
    events.sort(key=_event_time, reverse=True)
    return [
        {
            "time": _event_time(ev).isoformat(),
            "reason": ev.reason,
            "object": f"{ev.involved_object.kind}/{ev.involved_object.name}",
            "message": ev.message,
            "count": (ev.series.count if ev.series else ev.count) or 1,
        }
        for ev in events[: max(1, min(limit, 50))]
    ] or [{"status": "clean", "message": "No recent Warning events"}]


@mcp.tool()
def get_pod_logs(
    pod: str, namespace: str = "default", container: str | None = None, previous: bool = False
) -> dict:
    """Read the last 50 log lines of a pod. Set previous=true for the crashed instance of a restarting container."""
    kwargs = {"container": container} if container else {}
    try:
        text = client.CoreV1Api(_api_client()).read_namespaced_pod_log(
            pod, namespace, tail_lines=50, previous=previous, **kwargs
        )
    except ApiException as exc:
        return _api_error(exc)
    return {"pod": pod, "previous": previous, "logs": (text or "")[-MAX_LOG_CHARS:]}


def _env_fingerprint(env) -> str:
    return str(env.to_dict())


def _changes(old_spec, new_spec) -> list[str]:
    """Describe what changed between two pod specs. Env var values are left out because they can hold secrets."""
    old = {c.name: c for c in old_spec.containers}
    changes = []
    for c in new_spec.containers:
        before = old.get(c.name)
        if before is None:
            changes.append(f"{c.name}: container added")
            continue
        if before.image != c.image:
            changes.append(f"{c.name}: image {before.image} -> {c.image}")
        old_env = {e.name: _env_fingerprint(e) for e in before.env or []}
        new_env = {e.name: _env_fingerprint(e) for e in c.env or []}
        for name in sorted(old_env.keys() | new_env.keys()):
            if old_env.get(name) != new_env.get(name):
                verb = "added" if name not in old_env else "removed" if name not in new_env else "changed"
                changes.append(f"{c.name}: env {name} {verb}")
        for field in ("command", "args", "resources", "liveness_probe", "readiness_probe"):
            if getattr(before, field) != getattr(c, field):
                changes.append(f"{c.name}: {field} changed")
    changes += [
        f"{name}: container removed" for name in old if name not in {c.name for c in new_spec.containers}
    ]
    return changes


@mcp.tool()
def get_rollout_history(deployment: str, namespace: str = "default") -> dict:
    """Show a deployment's replica status, conditions, and what changed in each revision (newest first)."""
    apps = client.AppsV1Api(_api_client())
    try:
        dep = apps.read_namespaced_deployment(deployment, namespace)
        replica_sets = apps.list_namespaced_replica_set(namespace).items
    except ApiException as exc:
        return _api_error(exc)
    owned = [
        rs
        for rs in replica_sets
        if any(o.uid == dep.metadata.uid for o in rs.metadata.owner_references or [])
        and REVISION in (rs.metadata.annotations or {})
    ]
    owned.sort(key=lambda rs: int(rs.metadata.annotations[REVISION]))
    revisions = []
    for i, rs in enumerate(owned):
        revisions.append(
            {
                "revision": int(rs.metadata.annotations[REVISION]),
                "created": rs.metadata.creation_timestamp.isoformat(),
                "ready": f"{rs.status.ready_replicas or 0}/{rs.spec.replicas}",
                "changes_from_previous": _changes(owned[i - 1].spec.template.spec, rs.spec.template.spec)
                if i
                else [],
            }
        )
    return {
        "deployment": deployment,
        "replicas": {
            "desired": dep.spec.replicas,
            "updated": dep.status.updated_replicas or 0,
            "available": dep.status.available_replicas or 0,
        },
        "conditions": [f"{c.type}={c.status} ({c.reason}) {c.message}" for c in dep.status.conditions or []],
        "revisions": revisions[::-1],
    }


@mcp.tool()
def get_coredns_health() -> dict:
    """Check CoreDNS: replica counts, per-pod readiness and restarts, and recent error lines in its logs."""
    api = _api_client()
    core = client.CoreV1Api(api)
    try:
        dep = client.AppsV1Api(api).read_namespaced_deployment("coredns", "kube-system")
        pods = core.list_namespaced_pod("kube-system", label_selector="k8s-app=kube-dns").items
        result = {
            "desired": dep.spec.replicas,
            "available": dep.status.available_replicas or 0,
            "pods": [
                {"pod": p.metadata.name, "phase": p.status.phase, "issues": _container_issues(p)}
                for p in pods
            ],
            "log_errors": [],
        }
        for p in pods:
            text = core.read_namespaced_pod_log(p.metadata.name, "kube-system", tail_lines=200) or ""
            result["log_errors"] += [
                ln[:300] for ln in text.splitlines() if "[ERROR]" in ln or "SERVFAIL" in ln
            ][-5:]
        return result
    except ApiException as exc:
        return _api_error(exc)


if __name__ == "__main__":
    mcp.run()
