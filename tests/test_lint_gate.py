"""The lint gate (H6): code changed in a project that configures a linter is not done until the linter ran."""

import shutil
import sys
from pathlib import Path

import pytest

from familiar.agent import Agent
from familiar.agent.checks import CheckLog, lint_for
from familiar.tools.workspace import Workspace

CHECKOUT_VENV = Path(sys.executable).parents[1]  # where the suite's own ruff is, when it has one
HAS_RUFF = any((CHECKOUT_VENV / d / n).is_file() for d, n in (("Scripts", "ruff.exe"), ("bin", "ruff")))
FINISH = ("finish", {"success": True, "summary": "done"})
needs_ruff = pytest.mark.skipif(not HAS_RUFF, reason="ruff is not installed next to the interpreter")


def allow(*_args, **_kwargs) -> bool:
    return True


def linted_project(project: Path) -> Workspace:
    """A project that configures ruff, with the suite's virtualenv (which has ruff) as its own."""
    (project / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")
    ws = Workspace(project, venv_roots=[CHECKOUT_VENV.parent])
    if ws.venv() != CHECKOUT_VENV:
        pytest.skip("the interpreter's virtualenv is not one a Workspace finds")
    return ws


def run(llm, registry, ws, script):
    for calls in script:
        llm.add_tool_calls(calls if isinstance(calls, list) else [calls])
    events = []
    result = Agent(registry, ws, on_event=events.append, approver=allow).run("t")
    return result, events


def rules(events):
    return [(e["rule"], e["action"]) for e in events if e["type"] == "rule"]


def test_the_lint_command_is_for_the_changed_language_and_installed_tools(project, monkeypatch, tmp_path):
    (project / "pyproject.toml").write_text("[tool.ruff]\n", encoding="utf-8")
    (project / "package.json").write_text('{"scripts": {"lint": "eslint ."}}', encoding="utf-8")
    (project / "tsconfig.json").write_text("{}", encoding="utf-8")
    ws = Workspace(project)
    npm = shutil.which("npm")
    monkeypatch.setenv("PATH", str(tmp_path))  # nothing installed anywhere
    assert lint_for(ws, ["a.py", "web/app.ts"]) is None
    (project / "node_modules" / "typescript").mkdir(parents=True)
    assert lint_for(ws, ["a.py", "web/app.ts"]) is None  # npm itself is missing; tsc is not what package.json names
    (project / "package.json").unlink()
    assert lint_for(ws, ["a.py", "web/app.ts"]) == "npx tsc --noEmit"
    assert lint_for(ws, ["a.py", "README.md"]) is None  # no web code changed, and no ruff to run
    if npm:
        (project / "package.json").write_text('{"scripts": {"lint": "eslint ."}}', encoding="utf-8")
        monkeypatch.setenv("PATH", str(Path(npm).parent))
        assert lint_for(ws, ["web/app.ts"]) == "npm run lint"
    if HAS_RUFF:
        with_ruff = Workspace(project, venv_roots=[CHECKOUT_VENV.parent])
        if with_ruff.venv() == CHECKOUT_VENV:
            monkeypatch.setenv("PATH", str(tmp_path))
            assert lint_for(with_ruff, ["src/a.py"]) == "ruff check ."
            assert lint_for(with_ruff, ["notes.md"]) is None


def test_lint_counts_after_the_latest_code_change_only(project):
    log = CheckLog()
    log.wrote("a.py")
    assert not log.linted()
    log.observe("Bash", {"command": "ruff check ."}, "All checks passed!\n[exit code 0]", False)
    assert log.linted()
    log.wrote("README.md")  # not code: the lint still stands for the code
    assert log.linted()
    log.wrote("src/b.py")
    assert not log.linted()
    log.observe("Bash", {"command": "ruff check . | tail -3"}, "Found 2 errors.\n[exit code 0]", False)
    assert log.linted()  # it ran, whatever it found: a failure is the other gates' business


def test_a_command_that_does_not_exist_is_not_a_check(project):
    log = CheckLog()
    assert log.observe("Bash", {"command": "ruff check ."}, "bash: ruff: command not found\n[exit code 127]", False) is None
    assert log.latest() == [] and not log.linted()


@needs_ruff
def test_finish_is_refused_once_until_the_linter_ran(llm, registry, project):
    ws = linted_project(project)
    result, events = run(llm, registry, ws, [
        ("Write", {"file_path": "a.py", "content": "x = 1\n"}),
        FINISH,
        ("Bash", {"command": "ruff check ."}),
        FINISH,
    ])
    refusal = llm.requests[2]["messages"][-1]["content"]
    assert refusal.startswith("Error: finish rejected. This project has a linter or type checker configured")
    assert "(a.py). Run it now:\nruff check .\n" in refusal and "need not be fixed" in refusal
    assert result.success and result.steps == 4 and result.verdict == "verified"
    assert rules(events) == [("lint-before-finish", "refused")]


@needs_ruff
def test_a_lint_from_before_the_last_change_is_run_again_by_the_program(llm, registry, project):
    ws = linted_project(project)
    result, events = run(llm, registry, ws, [
        ("Write", {"file_path": "a.py", "content": "x = 1\n"}),
        ("Bash", {"command": "ruff check ."}),
        ("Edit", {"file_path": "a.py", "old_string": "x = 1", "new_string": "x = 2"}),
        FINISH,
    ])
    assert result.success and result.steps == 4 and rules(events) == []  # no step spent on asking for it
    assert [e["count"] for e in events if e["type"] == "checks_rerun"] == [1]


@needs_ruff
def test_the_gate_is_only_for_code_and_never_refuses_twice(llm, registry, project):
    ws = linted_project(project)
    result, events = run(llm, registry, ws, [("Write", {"file_path": "README.md", "content": "# x\n"}), FINISH])
    assert result.steps == 2 and rules(events) == []

    result, events = run(llm, registry, ws, [("Write", {"file_path": "b.py", "content": "y = 1\n"}), FINISH, FINISH])
    assert result.success and result.steps == 3  # the model insists: accepted, as every once-only gate is
    assert rules(events) == [("lint-before-finish", "refused")]
    assert result.verdict == "unverified"


@needs_ruff
@pytest.mark.parametrize("off", ["rules", "light"])
def test_the_gate_is_off_at_light_guidance_and_with_the_rules_off(llm, registry, project, monkeypatch, off):
    if off == "rules":
        monkeypatch.setenv("FAMILIAR_RULES", "off")
    else:
        registry.models["test"].guidance = "light"
    ws = linted_project(project)
    result, events = run(llm, registry, ws, [("Write", {"file_path": "a.py", "content": "x = 1\n"}), FINISH])
    assert result.success and result.steps == 2 and rules(events) == []


def test_no_gate_where_the_linter_is_not_installed(llm, registry, project, monkeypatch, tmp_path):
    (project / "pyproject.toml").write_text("[tool.ruff]\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path))  # no ruff on PATH and no virtualenv in the project
    result, events = run(llm, registry, Workspace(project),
                         [("Write", {"file_path": "a.py", "content": "x = 1\n"}), FINISH])
    assert result.success and result.steps == 2 and rules(events) == []
