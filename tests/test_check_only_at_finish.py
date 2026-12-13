"""Controlled comparison mode ``FAMILIAR_RULES=all,check-only-at-finish``:
same check eligibility, strength, verdict, tools, prompt, budget, and finish gates as default Familiar,
switching only *when* the program re-verifies checks and feeds evidence back (at finish rather than mid-run).
"""

import subprocess
import sys

import pytest

from familiar.agent import Agent
from familiar.agent.checks import FAILING, UNVERIFIED, VERIFIED
from familiar.agent.rules import (
    check_only_at_finish,
    default_rules,
    enabled,
    rules_setting,
)

PYTHON = ".venv/Scripts/python" if sys.platform == "win32" else ".venv/bin/python"
CHECK = f"{PYTHON} check.py"
CHECKER = (
    "import pathlib, sys\n"
    "text = pathlib.Path('report.py').read_text() if pathlib.Path('report.py').exists() else ''\n"
    "print('ok' if 'category' in text else 'missing category')\n"
    "sys.exit(0 if 'category' in text else 1)\n"
)
GOOD = ("Write", {"file_path": "report.py", "content": "def group(rows):\n    return 'category'\n"})
BAD = ("Write", {"file_path": "report.py", "content": "def group(rows):\n    return rows\n"})
SYNTAX_ERR = ("Write", {"file_path": "broken.py", "content": "def broken(:\n    pass\n"})
WRITE_CHECKER = ("Write", {"file_path": "check.py", "content": CHECKER})
FINISH = ("finish", {"success": True, "summary": "done"})


@pytest.fixture(autouse=True)
def venv(project):
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")], check=True)


def run_agent(llm, registry, project, script):
    for call in script:
        llm.add_tool_calls([call])
    events = []
    agent = Agent(registry, project, on_event=events.append, approver=lambda *a, **k: True)
    result = agent.run("complete the task")
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    return result, events, results, agent


def test_check_only_at_finish_switch_parsing_and_harness_recording(llm, registry, project, monkeypatch):
    monkeypatch.delenv("LOCALAGENT_RULES", raising=False)
    monkeypatch.delenv("FAMILIAR_RULES", raising=False)
    assert not check_only_at_finish()
    assert rules_setting() == ""
    assert not check_only_at_finish("all")
    assert check_only_at_finish("all,check-only-at-finish")
    assert not check_only_at_finish("all,check-only-at-finish,-check-only-at-finish")

    # All rules remain registered in enabled(), so check eligibility (e.g. page-checks) and finish gates match.
    all_names = [r.name for r in default_rules()]
    assert [r.name for r in enabled(default_rules(), "all,check-only-at-finish")] == all_names

    # Prompt and tool schemas are byte-identical between default and check-only-at-finish.
    _, default_events, _, _ = run_agent(llm, registry, project, [FINISH])
    default_harness = next(e for e in default_events if e["type"] == "task_start")["harness"]

    monkeypatch.setenv("FAMILIAR_RULES", "all,check-only-at-finish")
    assert rules_setting() == "all,check-only-at-finish"
    _, finish_only_events, _, _ = run_agent(llm, registry, project, [FINISH])
    finish_only_harness = next(e for e in finish_only_events if e["type"] == "task_start")["harness"]

    assert finish_only_harness["prompt"] == default_harness["prompt"]
    assert finish_only_harness["tools"] == default_harness["tools"]
    assert finish_only_harness["rules"] == "all,check-only-at-finish"
    # An opt-in rule is recorded only where it runs (H48), though it stays registered.
    assert finish_only_harness["rules_enabled"] == [r.name for r in default_rules() if not r.opt_in]


def test_midrun_diagnostics_hidden_reruns_plan_stale_and_step_evidence_are_deferred_to_finish(
        llm, registry, project, monkeypatch):
    """Under ``all,check-only-at-finish``, none of edit-diagnostics, H25c hidden-pipe reruns, plan-stale,
    step-evidence, or mid-run plan ticks fire mid-run; at finish, the same checks are refreshed and judged."""
    plan = ("Plan", {"steps": [{"step": "report groups by category", "status": "in_progress", "check": CHECK}]})
    globs = [("Glob", {"pattern": f"*{i}*"}) for i in range(4)]
    claim_done = ("Plan", {"update": [{"id": 1, "status": "completed"}]})

    monkeypatch.setenv("FAMILIAR_RULES", "all,check-only-at-finish")
    result, events, results, agent = run_agent(llm, registry, project, [
        plan,
        WRITE_CHECKER,
        SYNTAX_ERR,  # edit-diagnostics must NOT fire mid-run
        BAD,
        ("Bash", {"command": f"{CHECK} 2>&1 | tail -3"}),  # piped check: logged, NOT settled mid-run
        *globs,  # 4 steps after write: plan-stale must NOT fire mid-run
        claim_done,  # unproven/failing step: step-evidence must NOT refuse mid-run
        FINISH,  # finish runs refresh() on the piped check -> catches failure -> stale-checks refuses once!
        ("Read", {"file_path": "report.py"}),
        GOOD,
        FINISH,  # finish refreshes stale check -> passes -> ticks step 1 -> verified!
    ])

    # Mid-run checks/feedback were completely silent:
    assert not any("Diagnostics for" in r for r in results)
    assert not any("the program ran `" in r for r in results)
    assert not any("the check was piped" in r for r in results)
    assert not any("[plan: not updated for" in r for r in results)
    assert not any("[plan: step 1 is verified" in r for r in results)
    assert not any(r.startswith("Error: Plan update rejected") for r in results)
    assert not [e for e in events if e["type"] == "step_check" and e["at"] != "finish"]

    # At finish, the exact same stale-checks gate caught the failure on the first finish:
    rule_events = [(e["rule"], e["action"]) for e in events if e["type"] == "rule"]
    assert rule_events == [("stale-checks", "refused")]
    reruns = [e for e in events if e["type"] == "checks_rerun"]
    assert len(reruns) == 2 and all(r["at"] == "finish" for r in reruns)
    assert reruns[0]["failed"] == 1 and reruns[1]["failed"] == 0

    # After the fix, finish re-verified, ticked the plan step by check, and gave verified:
    assert result.success and result.verdict == VERIFIED and result.failed_checks == []
    last_plan = [e for e in events if e["type"] == "plan"][-1]["steps"]
    assert last_plan[0]["status"] == "completed" and last_plan[0]["by"] == "check"
    assert [c.command for c in agent.checks.latest()] == [CHECK]


def test_check_only_at_finish_runs_unrun_plan_step_check_at_finish_and_catches_failure(
        llm, registry, project, monkeypatch):
    """A plan step whose check was never run manually is run by the program at finish (symmetric with H25a/H25b
    running it mid-run in full mode): a failure refuses finish once; insisting leaves verdict failing."""
    plan = ("Plan", {"steps": [{"step": "report groups by category", "status": "in_progress", "check": CHECK}]})
    claim_done = ("Plan", {"update": [{"id": 1, "status": "completed"}]})

    monkeypatch.setenv("FAMILIAR_RULES", "all,check-only-at-finish")
    result, events, results, _ = run_agent(llm, registry, project, [
        plan,
        WRITE_CHECKER,
        BAD,
        claim_done,
        FINISH,
        ("finish", {"success": True, "summary": "insisting anyway"}),
    ])

    step_checks = [e for e in events if e["type"] == "step_check"]
    assert len(step_checks) == 1 and step_checks[0]["at"] == "finish" and step_checks[0]["passed"] is False
    assert [(e["rule"], e["action"]) for e in events if e["type"] == "rule"] == [("stale-checks", "refused")]
    refusal = next(r for r in results if r.startswith("Error: finish rejected."))
    assert "missing category" in refusal
    assert result.success and result.verdict == FAILING and result.failed_checks == [CHECK]


def test_check_only_at_finish_keeps_finish_gates_and_prose_check_validation_identical(
        llm, registry, project, monkeypatch):
    """Plan-creation validation (dropping prose checks) and finish gates (plan-open, checks-before-finish)
    behave identically under ``all,check-only-at-finish``."""
    plan = ("Plan", {"steps": [
        {"step": "bad prose check", "status": "in_progress",
         "check": "npx vite --port 5173 (background) then ViewPage checks"},
        {"step": "open step", "status": "pending"},
    ]})
    monkeypatch.setenv("FAMILIAR_RULES", "all,check-only-at-finish")
    result, events, results, _ = run_agent(llm, registry, project, [
        plan,
        GOOD,
        FINISH,
        ("finish", {"success": True, "summary": "done without step 2"}),
    ])
    assert "is not a command that can run" in results[0]
    assert [(e["rule"], e["action"]) for e in events if e["type"] == "rule"] == [("plan-open", "refused")]
    assert result.verdict == UNVERIFIED and result.plan_open == ["bad prose check", "open step"]
    assert "npx vite --port 5173 (background) then ViewPage checks" in result.stale_checks
