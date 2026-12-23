"""Remediation: a fixed action list, a preview read from the live cluster, a human gate, then kubectl.

The model only picks an action name. The target comes from the operator, never from model output, so
text injected through pod logs or events cannot widen what gets changed.
"""

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

REVISION = "deployment.kubernetes.io/revision"
ACTIONS = ("rollout_undo", "rollout_restart")


class RemediationError(Exception):
    pass


@dataclass(frozen=True)
class Target:
    context: str
    namespace: str
    deployment: str


@dataclass(frozen=True)
class Plan:
    command: list[str]
    blast_radius: str
    generation: int


def kubectl(context: str, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["kubectl", "--context", context, *args], capture_output=True, text=True, timeout=150, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RemediationError(f"kubectl failed: {exc}") from exc
    if proc.returncode != 0:
        raise RemediationError(proc.stderr.strip() or f"kubectl exited {proc.returncode}")
    return proc.stdout


def cluster_server(context: str) -> str:
    view = json.loads(kubectl(context, "config", "view", "--minify", "-o", "json"))
    if not view.get("clusters"):
        raise RemediationError(f"context {context!r} not found in kubeconfig")
    return view["clusters"][0]["cluster"]["server"]


def _get_deployment(t: Target) -> dict:
    return json.loads(kubectl(t.context, "-n", t.namespace, "get", "deployment", t.deployment, "-o", "json"))


def _images(rs: dict) -> str:
    return ", ".join(c["image"] for c in rs["spec"]["template"]["spec"]["containers"])


def _previous_revision(t: Target, dep: dict) -> tuple[int, str]:
    current = int(dep["metadata"]["annotations"][REVISION])
    items = json.loads(kubectl(t.context, "-n", t.namespace, "get", "replicasets", "-o", "json"))["items"]
    older = [
        (int(rs["metadata"]["annotations"][REVISION]), _images(rs))
        for rs in items
        if any(o["uid"] == dep["metadata"]["uid"] for o in rs["metadata"].get("ownerReferences", []))
        and int(rs["metadata"].get("annotations", {}).get(REVISION, current)) < current
    ]
    if not older:
        raise RemediationError(f"{t.deployment} has no earlier revision to roll back to")
    return max(older)


def build_plan(action: str, t: Target) -> Plan:
    if action not in ACTIONS:
        raise RemediationError(f"unsupported action {action!r}; allowed: {', '.join(ACTIONS)}")
    dep = _get_deployment(t)
    resource = f"deployment/{t.deployment}"
    if action == "rollout_undo":
        revision, images = _previous_revision(t, dep)
        # Pin the revision so what runs is what the operator saw.
        args = ["rollout", "undo", resource, f"--to-revision={revision}"]
        effect = f"pod template returns to revision {revision} (image: {images})"
    else:
        args = ["rollout", "restart", resource]
        effect = "all pods are recreated with the current template"
    ready = dep["status"].get("readyReplicas", 0)
    return Plan(
        command=["-n", t.namespace, *args],
        blast_radius=(
            f"{t.namespace}/{t.deployment} on context {t.context} only; "
            f"{dep['spec']['replicas']} replicas ({ready} ready now); {effect}"
        ),
        generation=dep["metadata"]["generation"],
    )


def human_approval_gate(plan: Plan, context: str, ask: Callable[[str], str] = input) -> bool:
    print("\n" + "=" * 72)
    print("REMEDIATION APPROVAL REQUIRED")
    print(f"Command      : kubectl --context {context} {' '.join(plan.command)}")
    print(f"Blast radius : {plan.blast_radius}")
    print("=" * 72)
    try:
        return ask("Approve execution? [y/N]: ").strip().lower() == "y"
    except EOFError:
        return False


def execute(plan: Plan, t: Target) -> str:
    if _get_deployment(t)["metadata"]["generation"] != plan.generation:
        raise RemediationError("deployment changed after the preview was built; re-run triage")
    out = kubectl(t.context, *plan.command)
    return out + kubectl(
        t.context, "-n", t.namespace, "rollout", "status", f"deployment/{t.deployment}", "--timeout=120s"
    )
