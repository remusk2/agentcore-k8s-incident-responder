import json

import pytest

from agent import remediation as r

TARGET = r.Target("ctx", "default", "checkout-api")


def replica_set(revision, image, uid="d1"):
    return {
        "metadata": {"ownerReferences": [{"uid": uid}], "annotations": {r.REVISION: str(revision)}},
        "spec": {"template": {"spec": {"containers": [{"image": image}]}}},
    }


@pytest.fixture
def cluster(monkeypatch):
    state = {
        "deployment": {
            "metadata": {"uid": "d1", "generation": 7, "annotations": {r.REVISION: "5"}},
            "spec": {"replicas": 3},
            "status": {"readyReplicas": 2},
        },
        "sets": [
            replica_set(2, "app:2"),
            replica_set(4, "app:4"),
            replica_set(5, "app:5"),
            replica_set(3, "x", "d2"),
        ],
        "writes": [],
    }

    def fake(context, *args):
        assert context == "ctx"
        if "get" in args:
            return json.dumps(state["deployment"] if "deployment" in args else {"items": state["sets"]})
        state["writes"].append(args)
        return "ok\n"

    monkeypatch.setattr(r, "kubectl", fake)
    return state


def test_undo_is_pinned_to_the_previous_revision(cluster):
    plan = r.build_plan("rollout_undo", TARGET)
    assert plan.command[-1] == "--to-revision=4"
    assert "app:4" in plan.blast_radius and "3 replicas (2 ready now)" in plan.blast_radius
    assert cluster["writes"] == []


def test_undo_without_history_is_refused(cluster):
    cluster["sets"] = [replica_set(5, "app:5")]
    with pytest.raises(r.RemediationError, match="no earlier revision"):
        r.build_plan("rollout_undo", TARGET)


@pytest.mark.parametrize("action", ["delete", "rollout_undo; rm -rf /", ""])
def test_unknown_actions_are_refused(cluster, action):
    with pytest.raises(r.RemediationError, match="unsupported"):
        r.build_plan(action, TARGET)


@pytest.mark.parametrize(
    "answer,approved", [("y", True), ("Y ", True), ("", False), ("yes please", False), ("n", False)]
)
def test_gate(cluster, answer, approved):
    assert r.human_approval_gate(r.build_plan("rollout_restart", TARGET), "ctx", lambda _: answer) is approved


def test_gate_without_a_terminal_is_a_no(cluster):
    def eof(_):
        raise EOFError

    assert r.human_approval_gate(r.build_plan("rollout_restart", TARGET), "ctx", eof) is False


def test_execute_stops_if_the_deployment_changed_since_preview(cluster):
    plan = r.build_plan("rollout_undo", TARGET)
    cluster["deployment"]["metadata"]["generation"] = 8
    with pytest.raises(r.RemediationError, match="changed after the preview"):
        r.execute(plan, TARGET)
    assert cluster["writes"] == []


def test_execute(cluster):
    r.execute(r.build_plan("rollout_undo", TARGET), TARGET)
    assert "undo" in cluster["writes"][0] and "status" in cluster["writes"][1]
