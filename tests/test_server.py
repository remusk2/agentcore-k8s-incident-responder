from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from kubernetes import client as k
from kubernetes.client.rest import ApiException

from mcp_servers import k8s_readonly_server as server

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def pod(name, phase, waiting=None, terminated=None, restarts=0, ready="True"):
    state = k.V1ContainerState(waiting=waiting and k.V1ContainerStateWaiting(reason=waiting))
    last = k.V1ContainerState(
        terminated=terminated and k.V1ContainerStateTerminated(reason=terminated[0], exit_code=terminated[1])
    )
    status = k.V1ContainerStatus(
        name="app", image="i", image_id="i", ready=False, restart_count=restarts, state=state, last_state=last
    )
    return k.V1Pod(
        metadata=k.V1ObjectMeta(name=name),
        spec=k.V1PodSpec(containers=[], node_name="n1"),
        status=k.V1PodStatus(
            phase=phase,
            container_statuses=[status],
            conditions=[k.V1PodCondition(type="Ready", status=ready)],
        ),
    )


@pytest.fixture
def core(monkeypatch):
    fake = NS()
    monkeypatch.setattr(server, "_api_client", lambda: None)
    monkeypatch.setattr(server.client, "CoreV1Api", lambda _: fake)
    return fake


def test_failing_pods(core):
    pods = [
        pod("healthy", "Running"),
        pod("finished-job", "Succeeded", ready="False"),
        pod(
            "crash", "Running", waiting="CrashLoopBackOff", terminated=("Error", 1), restarts=4, ready="False"
        ),
        pod("oom", "Running", terminated=("OOMKilled", 137), restarts=1),
        pod("unready", "Running", ready="False"),
    ]
    core.list_namespaced_pod = lambda ns: NS(items=pods)
    found = {f["pod"]: f for f in server.get_failing_pods("default")}
    assert set(found) == {"crash", "oom", "unready"}
    assert any("CrashLoopBackOff" in i for i in found["crash"]["issues"])
    assert any("OOMKilled" in i for i in found["oom"]["issues"])


def test_pending_pod_without_container_statuses(core):
    p = pod("pending", "Pending", ready="False")
    p.status.container_statuses = None
    core.list_namespaced_pod = lambda ns: NS(items=[p])
    assert server.get_failing_pods()[0]["phase"] == "Pending"


def test_events_are_newest_first_and_limited(core):
    def event(minutes, legacy):
        ts = NOW + timedelta(minutes=minutes)
        return k.CoreV1Event(
            metadata=k.V1ObjectMeta(),
            involved_object=k.V1ObjectReference(kind="Pod", name=f"p{minutes}"),
            reason="BackOff",
            last_timestamp=ts if legacy else None,
            event_time=None if legacy else ts,
        )

    core.list_namespaced_event = lambda ns, field_selector: NS(
        items=[event(3, True), event(9, False), event(1, True)]
    )
    result = server.get_recent_namespace_events(limit=2)
    assert [e["object"] for e in result] == ["Pod/p9", "Pod/p3"]
    assert result[0]["count"] == 1


def test_api_error_is_reported(core):
    def deny(ns):
        raise ApiException(status=403, reason="Forbidden")

    core.list_namespaced_pod = deny
    assert "403" in server.get_failing_pods()[0]["error"]


def test_revision_diff_hides_env_values():
    def spec(image, value):
        return k.V1PodSpec(
            containers=[k.V1Container(name="app", image=image, env=[k.V1EnvVar(name="TOKEN", value=value)])]
        )

    changes = server._changes(spec("a:1", "old-secret"), spec("a:2", "new-secret"))
    assert changes == ["app: image a:1 -> a:2", "app: env TOKEN changed"]


def test_refuses_to_guess_a_context(monkeypatch):
    monkeypatch.delenv("K8S_CONTEXT", raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(RuntimeError, match="K8S_CONTEXT"):
        server._api_client()
