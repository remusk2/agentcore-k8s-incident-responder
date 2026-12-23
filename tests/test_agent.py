"""Runs the real Strands loop and the real MCP subprocess; only the model is scripted."""

import io

import pytest
from scripted_model import ScriptedModel

from agent import main
from agent.remediation import RemediationError, Target


def test_agent_gets_read_only_tools_and_records_a_proposal():
    model = ScriptedModel(
        ("propose_remediation", {"action": "rollout_undo", "reason": "bad rollout"}), "Root cause: X"
    )
    result = main.run_triage("default", "checkout-api", "unused", model=model)
    assert set(model.tool_names) == {
        "get_failing_pods",
        "get_recent_namespace_events",
        "get_pod_logs",
        "get_rollout_history",
        "get_coredns_health",
        "propose_remediation",
    }
    assert result["triage_report"] == "Root cause: X"
    assert result["proposed_remediation"] == {"action": "rollout_undo", "reason": "bad rollout"}
    assert result["remediation_executed"] is False


def test_actions_outside_the_list_are_not_recorded():
    model = ScriptedModel(("propose_remediation", {"action": "delete_namespace", "reason": "x"}), "done")
    assert main.run_triage("default", "checkout-api", "unused", model=model)["proposed_remediation"] is None


@pytest.mark.parametrize("name", ["--all", "a b", "", "x;y", None])
def test_bad_names_are_rejected(name):
    with pytest.raises(ValueError):
        main.run_triage("default", name, "ctx", model=ScriptedModel())


def test_runtime_entrypoint_ignores_a_context_in_the_payload(monkeypatch):
    seen = []
    monkeypatch.setenv("K8S_CONTEXT", "configured")
    monkeypatch.setattr(main, "run_triage", lambda ns, dep, ctx: seen.append((ns, dep, ctx)) or {})
    main.triage_incident({"deployment": "api", "context": "other"})
    assert seen == [("default", "api", "configured")]
    assert "error" in main.triage_incident({})


def test_remediation_refuses_a_different_cluster(monkeypatch):
    monkeypatch.setattr(main.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(main, "cluster_server", lambda ctx: f"https://{ctx}")
    result = {"proposed_remediation": {"action": "rollout_undo", "reason": "x"}}
    with pytest.raises(RemediationError, match="different clusters"):
        main.remediate(result, Target("b", "default", "api"), "a")


def test_remediation_refuses_piped_approval(monkeypatch):
    monkeypatch.setattr(main.sys, "stdin", io.StringIO("y\n"))
    result = {"proposed_remediation": {"action": "rollout_undo", "reason": "x"}}
    with pytest.raises(RemediationError, match="interactive terminal"):
        main.remediate(result, Target("a", "default", "api"), "a")
