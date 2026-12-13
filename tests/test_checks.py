"""The checks a task ran and their real outcome (agent/checks.py): finish and the reviewer are held to them."""

import json
import sys
from pathlib import Path

import pytest

from familiar.agent import Agent, ChatSession
from familiar.agent.checks import CheckLog, canonical, check_of, is_lint, lint_command, outcome
from familiar.store import Store

PYTHON = Path(sys.executable).as_posix()


def allow(*_args, **_kwargs) -> bool:
    return True  # the venv's python is outside the project, which asks for approval


@pytest.mark.parametrize("command, check", [
    ('node tmp/verify.js 2>&1 | tail -30; echo "exit: ${PIPESTATUS[0]}"', "node tmp/verify.js"),
    ("cd web && npm run build", "cd web && npm run build"),
    ("FOO=1 python -m pytest -q tests/x.py", "python -m pytest -q tests/x.py"),
    ("npx tsc --noEmit", "npx tsc --noEmit"),
    ("python -m ruff check . ; git status --short", "python -m ruff check ."),
    ("python -m mypy --version", None),
    ("python -m http.server 8000", None),
    ("npm test", "npm test"),
    ("npm run build --silent", "npm run build"),
    ("node --test", "node --test"),
    ("cargo test", "cargo test"),
    ("python scripts/check.py --fast > out.txt", "python scripts/check.py --fast"),
    ("npm run dev &", None),  # a server in the background
    ("npm install", None),
    ("grep -r foo .", None),
    ('python -c "print(1)"', None),
    ("ls -la", None),
    ("python -m pytest --version; ls .venv", None),  # asks what is installed
    ("ruff --version", None),
])
def test_which_commands_are_checks(command, check):
    assert check_of(command) == check


def test_the_exit_code_a_command_echoes_wins_over_the_echos_own():
    """The measured case: the tool said exit code 0 (the echo's) while the script had failed."""
    command = 'node v.js 2>&1 | tail -5; echo "exit: ${PIPESTATUS[0]}"'
    assert outcome(command, "FAIL: 0/3 hits\nexit: 1\n[exit code 0]") == 1
    assert outcome("npm run build", "built\n[exit code 2]") == 2
    assert outcome("npm run build", "exit: 1 is just text here\n[exit code 0]") == 0  # it echoes no status
    assert outcome("RunTests", "[tests FAILED · exit code 1] 1 failed") == 1


def test_the_latest_run_of_a_check_is_what_counts():
    log = CheckLog()
    log.observe("Bash", {"command": "npm run build"}, "error\n[exit code 1]", False)
    log.observe("Bash", {"command": "ls"}, "x\n[exit code 2]", False)  # not a check
    assert [c.command for c in log.unresolved()] == ["npm run build"]
    log.observe("Bash", {"command": "npm run build 2>&1 | tail -3"}, "ok\n[exit code 0]", False)  # same check
    assert log.unresolved() == [] and log.latest()[0].runs == 2
    log.observe("Bash", {"command": "npm test"}, "hung\n[timed out after 120s and was killed; ...]", False)
    assert [c.command for c in log.unresolved()] == ["npm test"]  # a check that never finished did not pass


def test_a_page_look_is_a_check_only_when_the_program_compared_something():
    """H14b: ViewPage with an ``expect`` says PASSED or FAILED on its first line; a plain look says neither."""
    log = CheckLog()
    read = "document.getElementById('count').textContent"
    look = {"url": " index.html ", "steps": [{"click": "#inc"}, {"eval": read}]}
    assert log.observe("ViewPage", look, "Counter — http://127.0.0.1:5000/index.html · 1280×800\n...", False) is None
    wrong = {"url": "index.html", "steps": [{"click": "#inc"}, {"eval": read, "expect": "3"}]}
    check = log.observe("ViewPage", wrong, "[page check FAILED]\nCounter — ...", False)
    assert check.command == f"ViewPage index.html expect {read}" and check.passed is False and check.exit_code == 1
    assert log.verdict() == "failing"
    # The same value read after other clicks is the same check: correcting the script replaces the failure.
    right = {"url": "index.html", "steps": json.dumps([{"click": "#inc"}] * 3 + [{"eval": read, "expect": 3}])}
    check = log.observe("ViewPage", right, "[page check PASSED]\nCounter — ...", False)
    assert check.passed and check.runs == 2 and len(log.latest()) == 1 and log.verdict() == "verified"
    other = {"url": "index.html", "steps": [{"eval": "document.title", "expect": "Counter"}, {"eval": read, "expect": 0}]}
    assert log.observe("ViewPage", other, "[page check PASSED]\n...", False).command == (
        f"ViewPage index.html expect document.title; {read}")
    assert log.observe("ViewPage", wrong, "Error: nothing could be loaded from index.html", True) is None


def write_checker(project: Path, passes: bool) -> str:
    (project / "check.py").write_text(f"import sys\nprint('checked')\nsys.exit({0 if passes else 1})\n",
                                      encoding="utf-8")
    return f'{PYTHON} check.py 2>&1 | tail -5; echo "exit: ${{PIPESTATUS[0]}}"'


def test_finish_is_refused_once_while_a_check_fails(llm, registry, project):
    command = write_checker(project, passes=False)
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "all done"})])
    llm.add_tool_calls([("Read", {"file_path": "check.py"})])
    llm.add_tool_calls([("Write", {"file_path": "check.py", "content": "print('checked')\n"})])
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "fixed the check"})])

    events = []
    result = Agent(registry, project, on_event=events.append, approver=allow).run("make the check pass")

    refused = llm.requests[2]["messages"][-1]["content"]
    assert "finish rejected" in refused and "check.py" in refused and "(exit code 1)" in refused
    assert result.success and result.summary == "fixed the check" and result.failed_checks == []
    assert any(e["type"] == "rule" and e["rule"] == "checks-before-finish" and e["action"] == "refused"
               and "finish refused once" in e["detail"] for e in events)


def test_a_model_that_insists_finishes_and_the_result_names_the_failing_check(llm, registry, project):
    command = write_checker(project, passes=False)
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done; check.py fails on purpose (it is a demo)"})])

    events = []
    result = Agent(registry, project, on_event=events.append, approver=allow).run("demo")

    assert result.success and len(llm.requests) == 3
    assert result.failed_checks == [f"{PYTHON} check.py"]
    assert next(e for e in events if e["type"] == "finish")["failed_checks"] == result.failed_checks


def test_an_honest_failure_is_not_refused(llm, registry, project):
    command = write_checker(project, passes=False)
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": False, "summary": "the check still fails"})])
    result = Agent(registry, project, approver=allow).run("make it pass")
    assert not result.success and len(llm.requests) == 2


def test_the_reviewer_gets_the_authors_checks_run_again(llm, registry, project, tmp_path):
    """The reviewer has no shell; the program runs the author's checks again and shows it the real output."""
    command = write_checker(project, passes=True)
    llm.add_tool_calls([("Write", {"file_path": "feature.py", "content": "x = 1\n"})])  # a change to review
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "checked"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "the check passes"})])

    events = []
    store = Store(tmp_path / "checks.db")
    try:
        ChatSession(registry, project, store=store, review=True, model_commit_messages=False, approver=allow,
                    on_event=events.append).run("add a check")
    finally:
        store.close()

    review_prompt = llm.requests[3]["messages"][1]["content"]
    assert "# The checks the author ran, run again just now" in review_prompt
    assert f"$ {PYTHON} check.py" in review_prompt and "[PASSED · exit code 0]" in review_prompt
    rerun = next(e for e in events if e["type"] == "checks_rerun")
    assert rerun["count"] == 1 and rerun["failed"] == 0 and "checked" in rerun["output"]


def test_a_task_records_what_it_was_run_with(llm, registry, project, tmp_path):
    """Two transcripts can be told apart, and traced to a commit, without the user's paths or keys."""
    llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
    events = []
    store = Store(tmp_path / "config.db")
    try:
        ChatSession(registry, project, store=store, review=True, on_event=events.append).run("look")
    finally:
        store.close()
    harness = next(e for e in events if e["type"] == "task_start")["harness"]
    assert set(harness) == {"version", "revision", "prompt", "tools"} and len(harness["prompt"]) == 12
    config = next(e for e in events if e["type"] == "run_config")
    assert config["review"] and not config["branch"] and config["snapshot"] and config["max_steps"] == 100


@pytest.mark.parametrize("setting", [None, "all,-plan-stale"])
def test_a_task_records_its_enabled_rules_for_a_nondefault_setting(llm, registry, project, monkeypatch, setting):
    """An exclusion records the setting and the resulting rules. The default needs neither field."""
    monkeypatch.delenv("LOCALAGENT_RULES", raising=False)
    if setting is None:
        monkeypatch.delenv("FAMILIAR_RULES", raising=False)
    else:
        monkeypatch.setenv("FAMILIAR_RULES", setting)
    llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
    events = []
    Agent(registry, project, on_event=events.append).run("look")
    harness = next(e for e in events if e["type"] == "task_start")["harness"]
    if setting is None:
        assert "rules" not in harness and "rules_enabled" not in harness
    else:
        assert harness["rules"] == "all,-plan-stale"
        assert "plan-stale" not in harness["rules_enabled"]
        assert "step-evidence" in harness["rules_enabled"]


def test_a_piped_check_has_no_known_outcome_and_the_model_is_told(llm, registry, project):
    """Measured: `node --test test/ 2>&1 | tail -n 20` failed while the tool said exit code 0 (tail's)."""
    (project / "check.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    llm.add_tool_calls([("Bash", {"command": f"{PYTHON} check.py 2>&1 | tail -3"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    agent = Agent(registry, project, approver=allow)
    agent.rules.rules = [r for r in agent.rules.rules if r.name != "stale-checks"]  # as before that rule
    result = agent.run("check it")

    seen = next(m for m in llm.requests[1]["messages"] if m["role"] == "tool")["content"]
    assert "[exit code 0]" in seen and f"not the exit code of `{PYTHON} check.py`" in seen
    assert agent.checks.latest()[0].passed is None and result.failed_checks == []
    assert len(llm.requests) == 2  # unknown is not failed: finish is not refused on a guess
    runs, count, failed = agent.checks.rerun(agent.workspace)
    assert count == 1 and failed == 1 and "[FAILED · exit code 1]" in runs  # the reviewer sees the truth

    # With the stale-checks rule the program does not guess either: it runs the check plainly at finish.
    llm.add_tool_calls([("Bash", {"command": f"{PYTHON} check.py 2>&1 | tail -3"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done; check.py fails on purpose"})])
    result = Agent(registry, project, approver=allow).run("check it")
    assert "[FAILED · exit code 1]" in llm.requests[4]["messages"][-1]["content"]
    assert result.success and result.verdict == "failing" and result.failed_checks == [f"{PYTHON} check.py"]


def test_a_check_is_the_same_however_it_is_written(project):
    """H2a: a step's check is matched to what was run by the tool and its targets, not by its spelling."""
    same = ["pytest", "python -m pytest -q", ".venv/Scripts/python.exe -m pytest -q --tb=short", "FOO=1 pytest -x 2>&1"]
    assert {canonical(c) for c in same} == {"pytest"}
    assert canonical("`python -m pytest tests/test_a.py -q`") == "pytest tests/test_a.py"
    assert canonical("npx tsc --noEmit") == "tsc" and canonical("cd web && npm run build --silent") == "cd web && npm run build"
    assert canonical("RunTests") == "runtests"  # nothing to detect a command from
    (project / "tests").mkdir()
    (project / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    assert canonical("RunTests", project) == "pytest" and canonical("RunTests tests/test_a.py", project) == "pytest tests/test_a.py"
    assert canonical("ViewPage index.html expect document.title") == canonical("ViewPage index.html") == "viewpage index.html"

    log = CheckLog()
    log.observe("Bash", {"command": "python -m pytest -q"}, "2 passed\n[exit code 0]", False)
    assert log.proven("pytest", project) and log.proven("RunTests", project)
    assert log.proven("pytest tests/test_a.py", project)  # the whole suite ran: the narrower check is covered
    assert not log.proven("npm test", project) and not log.proven("", project)
    log.wrote()
    assert not log.proven("pytest", project)  # a file changed since: it proves nothing about the files now
    log.observe("ViewPage", {"url": "index.html", "steps": [{"eval": "document.title", "expect": "x"}]},
                "[page check PASSED]\n...", False)
    assert log.proven("ViewPage", project) and log.proven("ViewPage index.html", project)
    assert not log.proven("ViewPage other.html", project)
    narrow = CheckLog()
    narrow.observe("Bash", {"command": "pytest tests/test_a.py"}, "1 passed\n[exit code 0]", False)
    assert not narrow.proven("pytest", project)  # one file passing does not prove the suite


STEP_CHECK = f"{PYTHON} check.py"
OTHER_CHECK = f"{PYTHON} other.py"


def plan_of(*steps):
    return ("Plan", {"steps": [{"step": text, "status": status, **({"check": check} if check else {})}
                               for text, status, check in steps]})


def write_file(name: str) -> tuple[str, dict]:
    return ("Write", {"file_path": name, "content": "x\n"})


def run_plan(llm, registry, project, script):
    for name in ("check.py", "other.py"):
        (project / name).write_text("print('checked')\n", encoding="utf-8")
    for call in script:
        llm.add_tool_calls([call])
    events = []
    agent = Agent(registry, project, on_event=events.append, approver=allow)
    result = agent.run("do the plan")
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    return result, events, results


def test_a_passing_check_marks_the_current_step_completed(llm, registry, project):
    """H2a: the tick is the program's, on evidence; measured, a model's own plan stayed at 0 of 7 for 18 steps."""
    result, events, results = run_plan(llm, registry, project, [
        plan_of(("first", "in_progress", STEP_CHECK), ("second", "pending", OTHER_CHECK)),
        ("Bash", {"command": STEP_CHECK}),  # nothing written yet: a command that passes anyway proves no work
        write_file("a.txt"),
        ("Bash", {"command": f"FOO=1 {STEP_CHECK} 2>&1"}),  # the same check, written another way
        ("Bash", {"command": OTHER_CHECK}),  # the second step's check, and nothing was written for it yet
        write_file("b.txt"),
        ("Bash", {"command": OTHER_CHECK}),
        ("finish", {"success": True, "summary": "done"})])
    assert "[plan:" not in results[1] and "plan 0/2 done]" in results[1]
    assert (f"[plan: step 1 is verified by `{STEP_CHECK}` and marked completed. Next: 2. second (check: "
            f"`{OTHER_CHECK}`)]") in results[3] and results[3].endswith("plan 1/2 done]")
    assert "[plan:" not in results[4]
    assert "[plan: step 2 is verified" in results[6] and "Every step of the plan is completed.]" in results[6]
    plans = [e for e in events if e["type"] == "plan"]
    assert [[s["by"] for s in p["steps"]] for p in plans] == [["", ""], ["check", ""], ["check", "check"]]
    assert result.verdict == "verified" and result.plan.startswith(f"1. [x] first (check: `{STEP_CHECK}`, passed)")


def test_a_check_two_steps_name_ticks_neither(llm, registry, project):
    """H48: one pass cannot tell which of two steps naming the same check it proves (it used to tick them in turn)."""
    _, events, results = run_plan(llm, registry, project, [
        plan_of(("first", "in_progress", STEP_CHECK), ("second", "pending", STEP_CHECK)),
        write_file("a.txt"), ("Bash", {"command": STEP_CHECK}),
        write_file("b.txt"), ("Bash", {"command": STEP_CHECK}),
        ("finish", {"success": False, "summary": "stopped"})])
    assert "steps 1, 2 all name" in results[0]
    assert not any("is verified by" in r for r in results)
    assert [s["by"] for s in [e for e in events if e["type"] == "plan"][-1]["steps"]] == ["", ""]


def test_a_check_only_completes_the_step_being_worked_on(llm, registry, project):
    result, events, results = run_plan(llm, registry, project, [
        plan_of(("first", "pending", STEP_CHECK), ("second", "pending", OTHER_CHECK)),
        write_file("a.txt"),
        ("Bash", {"command": OTHER_CHECK}),  # the second step's check, while the first is the one not completed
        ("Plan", {"update": [{"id": 2, "status": "in_progress"}]}),
        ("Bash", {"command": OTHER_CHECK}),  # now it is in progress
        ("Plan", {"update": [{"id": 1, "status": "completed"}]}),  # the model's word: its check never ran
        ("Plan", {"update": [{"id": 1, "status": "completed"}]}),  # H3a asks once before accepting its word
        ("finish", {"success": True, "summary": "done"})])
    assert "[plan:" not in results[2] and "[plan: step 2 is verified" in results[4]
    last = [e for e in events if e["type"] == "plan"][-1]["steps"]
    assert [(s["status"], s["by"]) for s in last] == [("completed", "self"), ("completed", "check")]
    # The first step's check was never seen to pass, so the program cannot vouch for the whole.
    assert result.success and result.verdict == "unverified" and result.stale_checks == [STEP_CHECK]


def test_marking_a_step_whose_check_passed_is_recorded_as_checked(llm, registry, project):
    _, events, _ = run_plan(llm, registry, project, [
        write_file("a.txt"),
        ("Bash", {"command": STEP_CHECK}),
        plan_of(("first", "completed", STEP_CHECK), ("second", "completed", "")),
        ("finish", {"success": True, "summary": "done"})])
    assert [s["by"] for s in [e for e in events if e["type"] == "plan"][-1]["steps"]] == ["check", "self"]


def test_finish_completes_the_steps_whose_checks_pass_on_the_final_files(llm, registry, project):
    """The check ran before the last write; the program runs it again at finish (H14) and the step follows."""
    result, events, _ = run_plan(llm, registry, project, [
        plan_of(("first", "in_progress", STEP_CHECK)),
        ("Bash", {"command": STEP_CHECK}),
        write_file("a.txt"),
        ("finish", {"success": True, "summary": "done"})])
    assert result.success and result.steps == 4 and result.verdict == "verified"
    assert [e for e in events if e["type"] == "plan"][-1]["steps"][0] == {
        "id": 1, "step": "first", "status": "completed", "check": STEP_CHECK, "accept": "", "by": "check",
        "strength": "strong"}


def test_a_step_marked_on_the_models_word_is_told_its_check_and_verified_when_it_runs(llm, registry, project):
    """Measured: two tasks whose whole suite passed ended unverified, their steps' own checks never run as written."""
    result, events, results = run_plan(llm, registry, project, [
        plan_of(("first", "in_progress", STEP_CHECK), ("second", "pending", "")),
        write_file("a.txt"),
        ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]}),
        ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]}),
        ("Bash", {"command": STEP_CHECK}),
        ("finish", {"success": True, "summary": "done"})])
    assert ("[note: 1 step(s) are marked on your word only: their checks have not passed on the files as they are "
            f"now. Run each as written and the program records it as verified:\n1. `{STEP_CHECK}`]") in results[3]
    plans = [e for e in events if e["type"] == "plan"]
    assert [[s["by"] for s in p["steps"]] for p in plans[1:]] == [["self", "self"], ["check", "self"]]
    assert result.verdict == "verified" and result.stale_checks == []


def test_a_steps_check_inside_a_longer_command_is_still_its_check(llm, registry, project):
    """Measured: `pytest -q; echo ...; git status --short` logged pytest only, and the step naming git status stayed unproven."""
    status = "git --version"
    result, events, _ = run_plan(llm, registry, project, [
        plan_of(("first", "in_progress", STEP_CHECK), ("tidy", "pending", status)),
        write_file("a.txt"),
        ("Bash", {"command": f"{STEP_CHECK}; echo done; {status}"}),  # the last part: the exit code is its own
        ("finish", {"success": True, "summary": "done"})])
    last = [e for e in events if e["type"] == "plan"][-1]["steps"]
    assert [(s["status"], s["by"]) for s in last] == [("completed", "check"), ("completed", "check")]
    assert result.success and result.steps == 4 and result.verdict == "verified"

    log = CheckLog()
    log.declared = {status, "ls"}
    log.observe("Bash", {"command": f"{status} 2>&1; ls | tail -2; echo ok"}, "git version 2\n[exit code 0]", False)
    assert [(c.command, c.passed) for c in log.latest()] == [(status, None)]  # ran, outcome not its own; ls was piped

    # Measured in the UI: a step's check that is itself two commands, run at the end of a longer && chain,
    # was not recognized, and a task whose every check had passed was shown as not verified.
    pair = "tool add bolt 3 && tool report"
    log = CheckLog()
    log.declared = {pair, status, "ls"}
    log.observe("Bash", {"command": f"{status} && {pair} && echo ok"}, "ok\n[exit code 0]", False)
    assert {(c.command, c.passed) for c in log.latest()} == {(status, True), (pair, True)}  # a chain of && that exits 0
    log.observe("Bash", {"command": f"ls; {pair}; echo ok"}, "ok\n[exit code 0]", False)
    assert {c.command: c.passed for c in log.latest()}[pair] is None and {c.command: c.passed for c in log.latest()}["ls"] is None
    log.observe("Bash", {"command": f"{status} && {pair}"}, "boom\n[exit code 1]", False)
    assert {c.command: c.passed for c in log.latest()} == {"ls": None, status: None, pair: False}


def test_without_the_rule_the_plan_is_only_the_models(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    result, events, results = run_plan(llm, registry, project, [
        plan_of(("first", "in_progress", STEP_CHECK), ("second", "pending", OTHER_CHECK)),
        write_file("a.txt"),
        ("Bash", {"command": STEP_CHECK}),
        ("finish", {"success": True, "summary": "done"})])
    assert "[plan:" not in results[2] and len([e for e in events if e["type"] == "plan"]) == 1
    assert result.verdict == "verified" and result.stale_checks == []  # the check log alone, as before


def test_the_terminal_says_which_review_round_and_what_still_fails():
    from io import StringIO

    from rich.console import Console

    from familiar.cli.render import TerminalRenderer

    out = StringIO()
    render = TerminalRenderer(Console(file=out, width=200, color_system=None))
    render({"type": "review", "model": "m", "clean": False, "findings": "1. x", "round": 1})
    render({"type": "checks_rerun", "count": 2, "failed": 1, "output": "..."})
    render({"type": "review", "model": "m", "clean": False, "findings": "1. y", "round": 2})
    render({"type": "review", "model": "", "clean": False, "findings": "", "skipped": "too many files"})
    render({"type": "review", "model": "m", "clean": False, "findings": "1. REGRESSION: z", "round": 2,
            "fix_again": True})
    render({"type": "finish", "success": True, "summary": "ok", "reason": "finished", "steps": 1, "total_tokens": 10,
            "elapsed": 1.0, "failed_checks": ["npm test"]})
    text = out.getvalue()
    assert "found problems; fixing them" in text and "ran the author's 2 check(s) again for the reviewer: 1 failed" in text
    assert "still found problems after the fix (reported, not fixed again)" in text
    assert "found something the fix broke; fixing it once more (not reviewed again)" in text
    assert "not reviewed: too many files" in text and "still failing when it finished: npm test" in text


def test_the_log_can_be_switched_off_for_a_controlled_comparison(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_CHECKS", "off")
    command = write_checker(project, passes=False)
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    agent = Agent(registry, project, approver=allow)
    result = agent.run("check it")
    assert result.success and len(llm.requests) == 2 and agent.checks.latest() == []  # not held, nothing logged


@pytest.mark.parametrize("command,lint", [
    ("ruff check .", True), ("python -m mypy src", True), ("npx tsc --noEmit", True), ("npm run lint", True),
    ("cd web && pnpm typecheck", True), ("cargo clippy", True), ("npm test", False), ("pytest", False),
    ("npm run build", False),
])
def test_is_lint(command, lint):
    assert is_lint(command) is lint


def test_lint_command_reads_only_configuration(project):
    assert lint_command(project) is None
    (project / "pyproject.toml").write_text("[project]\nname = 'x'\n\n[tool.mypy]\nstrict = true\n", encoding="utf-8")
    assert lint_command(project) == "mypy ."
    (project / "ruff.toml").write_text("line-length = 100\n", encoding="utf-8")
    assert lint_command(project) == "ruff check . && mypy ."
    web = project / "web"
    web.mkdir()
    (web / "tsconfig.json").write_text("{}", encoding="utf-8")
    assert lint_command(web) == "npx tsc --noEmit"
    (web / "package.json").write_text('{"scripts": {"typecheck": "tsc", "lint": "eslint ."}}', encoding="utf-8")
    assert lint_command(web) == "npm run lint && npm run typecheck"
    (web / "package.json").write_text("not json", encoding="utf-8")
    (project / "pyproject.toml").write_text("not [toml", encoding="utf-8")
    assert lint_command(web) == "npx tsc --noEmit" and lint_command(project) == "ruff check ."


def test_finish_reruns_leave_the_files_as_the_model_left_them(llm, registry, project):
    """Measured: finish ran a stale `npm run build` again, it emptied dist/, and the single-file page a later
    `build:single` had made was gone. The reruns are evidence, not changes: the folder is put back."""
    (project / "build.py").write_text(
        "import shutil, time, pathlib\nshutil.rmtree('dist', ignore_errors=True)\npathlib.Path('dist').mkdir()\n"
        "pathlib.Path('dist/index.html').write_text('page')\n"
        "pathlib.Path(f'dist/bundle-{time.time_ns()}.js').write_text('code')\n", encoding="utf-8")
    (project / "single.py").write_text("import pathlib\npathlib.Path('dist/palace.html').write_text('all in one')\n",
                                       encoding="utf-8")
    llm.add_tool_calls([("Bash", {"command": f"{PYTHON} build.py"})])
    llm.add_tool_calls([("Write", {"file_path": "README.md", "content": "run build.py, then single.py\n"})])
    llm.add_tool_calls([("Bash", {"command": f"{PYTHON} single.py"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "built"})])

    events = []
    agent = Agent(registry, project, approver=allow, on_event=events.append)
    result = agent.run("build it")
    assert result.success
    rerun = next(e for e in events if e["type"] == "checks_rerun")
    assert "build.py" in rerun["output"]  # the stale build did run again
    dist = sorted(p.name for p in (project / "dist").iterdir())
    bundles = [name for name in dist if name.startswith("bundle-")]
    assert "palace.html" in dist and len(bundles) == 1, dist  # the model's bundle, not the rerun's
    notice = next(e["text"] for e in events if e["type"] == "notice" and "put back" in e["text"])
    assert "dist/palace.html" in notice


def test_kept_files_remove_what_the_reruns_made_and_name_what_they_could_not_keep(tmp_path):
    from familiar.agent.checks import KeptFiles

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.js").write_text("a", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    with KeptFiles(tmp_path) as kept:
        (tmp_path / "src" / "a.js").write_text("changed", encoding="utf-8")
        (tmp_path / "out" / "deep").mkdir(parents=True)
        (tmp_path / "out" / "deep" / "b.js").write_text("b", encoding="utf-8")
        (tmp_path / "node_modules" / "cache.bin").write_text("x", encoding="utf-8")
    assert (tmp_path / "src" / "a.js").read_text(encoding="utf-8") == "a"
    assert not (tmp_path / "out").exists()  # made by the reruns, folders and all
    assert (tmp_path / "node_modules" / "cache.bin").exists()  # not the task's files
    assert kept.restored == ["src/a.js"] and kept.lost == []

    with KeptFiles(tmp_path, limit=0) as kept:
        (tmp_path / "src" / "a.js").unlink()
    assert kept.lost == ["src/a.js"] and "could not be put back" in kept.note()
