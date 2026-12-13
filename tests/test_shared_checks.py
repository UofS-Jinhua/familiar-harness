"""One check named by several plan steps proves none of them; checks that are sentences are not kept (H48).

Measured on the H48 voxel-palace runs (2026-12-09): five of seven steps named `npm run build`, each was ticked by it as
soon as it became current, and at finish four open steps were ticked by one build; a step whose check was `each
building appears in screenshot` stayed current for 110 steps; most `ViewPage ...` checks were sentences no call could
cover. Real agents against the scripted model, real files and commands.
"""

import pytest
from test_plan_rules import FINISH, rules, run
from test_program_checks import (  # noqa: F401
    BAD,
    CHECK,
    GOOD,
    WRITE_CHECKER,
    last_plan,
    program_checks,
    venv,
)

from familiar.agent.checks import not_a_page, shared_checks
from familiar.tools.plan import Step
from familiar.tools.shell_syntax import not_a_command

ON = "all,step-driver"
SHARED = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress", "check": CHECK},
                             {"step": "the CLI takes --category", "status": "pending", "check": CHECK}]})


def test_which_steps_share_a_check(tmp_path):
    steps = [Step(1, "a", check="npm run build"), Step(2, "b", check="npm run build --silent"),
             Step(3, "c", check="npx vitest run tests/a.test.js"), Step(4, "d", check="ViewPage"),
             Step(5, "e", check="ViewPage"), Step(6, "f")]
    # Options are not what a check runs (canonical): the two builds are one check. Bare ViewPage is no check.
    assert shared_checks(steps, tmp_path) == {1: [1, 2], 2: [1, 2]}


def test_a_shared_check_completes_no_step_and_the_plan_says_why(llm, registry, project):
    result, events, results, _ = run(llm, registry, project, [
        SHARED, WRITE_CHECKER, GOOD, ("Bash", {"command": CHECK}),
        ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]}), FINISH])
    assert "steps 1, 2 all name" in results[0] and "completes none of them" in results[0]
    assert "the program ran step" not in results[3] and "marked completed" not in results[3]
    assert [s["by"] for s in last_plan(events)] == ["self", "self"]  # the model's word, not the check's
    assert not [r for r in rules(events) if r[0] == "step-evidence"]  # taken like a step without a check
    assert result.success


def test_at_finish_a_shared_check_ticks_nothing(llm, registry, project):
    """The finish ticks open steps whose check passes on the final files; one pass must not close two steps."""
    _, events, _, _ = run(llm, registry, project, [
        SHARED, WRITE_CHECKER, GOOD, ("Bash", {"command": CHECK}), FINISH, FINISH])
    assert [s["status"] for s in last_plan(events)] == ["in_progress", "pending"]
    assert ("plan-open", "refused") in rules(events)


def test_a_check_of_its_own_still_ticks(llm, registry, project):
    own = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress", "check": CHECK},
                              {"step": "the CLI takes --category", "status": "pending"}]})
    _, events, _, _ = run(llm, registry, project, [own, WRITE_CHECKER, GOOD, ("Bash", {"command": CHECK}), FINISH,
                                                    FINISH])
    assert last_plan(events)[0]["by"] == "check"


def test_the_driver_does_not_run_a_shared_check_and_says_why(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", ON)
    cli = ("Write", {"file_path": "cli.py", "content": "import sys\n"})
    _, events, results, _ = run(llm, registry, project, [
        SHARED, WRITE_CHECKER, BAD, *[("Glob", {"pattern": f"*{i}*"}) for i in range(2)], cli,
        ("finish", {"success": False, "summary": "stopped"})])
    assert results[5].startswith("Error: not written yet.")
    assert "step 2 names it too, so a pass cannot tell which step it proves" in results[5]
    assert not program_checks(events)


@pytest.mark.parametrize("check, prose", [
    ("each building appears in screenshot", True),
    ("build passes and page renders", True),
    ("Screenshot shows a full hall with roof, columns, stairs", True),
    ("jiuxiao-danque.html exists and renders when opened via file:", True),
    ("npm run build succeeds and http://localhost:5173 renders", True),
    ("node -e \"require('three')\" && npx vite build succeeds on skeleton", True),
    ("node tmp/shots.mjs dist/a.html reports fps and no errors", True),
    ("node tools/scene.mjs builds a hall on a plaza and prints cell counts", True),
    ("node tmp/smoke.mjs → exit 0 with a sane voxel count", True),
    ("node tools/count.mjs --prints", False),
    ("npm run dev + ViewPage screenshot shows scene, console clean", True),
    ("pytest -q -k passes", False),
    ("npx vitest run renders", False),
    ("grep -q works README.md", False),
    ("node tmp/smoke.mjs", False),
    ("npm run build", False),
    ("git status --short", False),
    ("cd tests && pytest", False),
    ("make test", False),  # two words: too short to call a sentence, whether or not make is here
])
def test_which_plain_english_checks_are_descriptions(tmp_path, check, prose):
    assert bool(not_a_command(check, tmp_path)) is prose


def test_a_script_of_the_project_is_no_description(tmp_path):
    (tmp_path / "verify").write_text("#!/bin/sh\n")
    assert not_a_command("verify each building appears", tmp_path) == ""


@pytest.mark.parametrize("check, prose", [
    ("ViewPage", False),
    ("ViewPage http://localhost:5173/", False),
    ("ViewPage http://127.0.0.1:8099/jiuxiao.html — screenshot shows the main hall", False),
    ("ViewPage localhost:5173", False),
    ("ViewPage dist/index.html", False),
    ("ViewPage 截图全貌，中轴对称、间距合理", True),
    ("ViewPage eval fps >= 30", True),
    ("ViewPage on http://localhost:5173/ with an fps eval step returning >= 30", True),
    ("ViewPage ?time=0.75 dark night", True),
    ("ViewPage: page loads, console clean", True),
])
def test_which_page_checks_name_no_page(tmp_path, check, prose):
    assert bool(not_a_page(check, tmp_path)) is prose


def test_a_page_check_that_names_no_page_is_not_kept(llm, registry, project):
    plan = ("Plan", {"steps": [{"step": "the scene renders", "status": "in_progress", "check": "ViewPage eval fps >= 30"}]})
    _, events, results, _ = run(llm, registry, project, [plan, ("finish", {"success": False, "summary": "x"})])
    assert "is not a command that can run: `eval` is no page" in results[0]
    assert last_plan(events)[0]["check"] == ""
