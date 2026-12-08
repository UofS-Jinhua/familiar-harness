"""The program runs the plan's checks itself, and ticks on evidence (docs/harness-plan-appendix.md H25).

Measured on the 2026-11-20 restaurant runs: 14 of 14 stale-plan reminders went unanswered, steps were marked
only when step-evidence refused a finish, and the checks run then were chained with `;` so nothing could be
read from them. Every test here runs a real agent against the scripted model, with real files and commands.
"""

import subprocess
import sys

import pytest
from conftest import rules_except
from test_plan_rules import FINISH, rules, run

from familiar.agent.checks import UNVERIFIED, VERIFIED

# The project's own interpreter, as a task's checks name it: a command outside the folder needs the user's
# approval, which the program never asks for. A venv without pip is made in about a second.
PYTHON = ".venv/Scripts/python" if sys.platform == "win32" else ".venv/bin/python"
CHECK = f"{PYTHON} check.py"
CHECKER = ("import pathlib, sys\n"
           "text = pathlib.Path('report.py').read_text() if pathlib.Path('report.py').exists() else ''\n"
           "print('ok' if 'category' in text else 'missing category')\n"
           "sys.exit(0 if 'category' in text else 1)\n")
PLAN = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress", "check": CHECK},
                           {"step": "the CLI takes --category", "status": "pending"}]})
GOOD = ("Write", {"file_path": "report.py", "content": "def group(rows):\n    return 'category'\n"})
BAD = ("Write", {"file_path": "report.py", "content": "def group(rows):\n    return rows\n"})
WRITE_CHECKER = ("Write", {"file_path": "check.py", "content": CHECKER})


@pytest.fixture(autouse=True)
def venv(project):
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")], check=True)


def globs(count: int) -> list[tuple[str, dict]]:
    return [("Glob", {"pattern": f"*{index}*"}) for index in range(count)]


def program_checks(events) -> list[dict]:
    return [e for e in events if e["type"] == "step_check"]


def last_plan(events) -> list[dict]:
    return [e for e in events if e["type"] == "plan"][-1]["steps"]


def test_instead_of_a_stale_plan_reminder_the_program_runs_the_step_and_ticks_it(llm, registry, project):
    """H25a: four steps after the write the reminder was due; the check passes, so the step is ticked instead."""
    result, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_CHECKER, GOOD, *globs(4), ("Plan", {"update": [{"id": 2, "status": "completed"}]}), FINISH])
    [ran] = program_checks(events)
    assert (ran["step"], ran["at"], ran["passed"], ran["strength"]) == (1, "plan-stale", True, "strong")
    assert not [r for r in rules(events) if r[0] == "plan-stale"]  # no reminder: nothing was left to remind of
    told = next(r for r in results if "the program ran step 1's check" in r)
    assert f"`{CHECK}` itself: it passed, so step 1 is marked completed. Next: 2. the CLI takes --category" in told
    assert last_plan(events)[0]["by"] == "check" and result.success


def test_a_check_that_fails_is_in_the_reminder_with_its_output(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, [
        PLAN, WRITE_CHECKER, BAD, *globs(4), GOOD, ("Bash", {"command": CHECK}), FINISH, FINISH])
    [ran, *_] = program_checks(events)
    assert (ran["passed"], ran["exit_code"]) == (False, 1)
    reminder = next(r for r in results if "[plan: not updated for" in r)
    assert f"The program ran it just now, and it failed: `{CHECK}` exit code 1:" in reminder
    assert "missing category" in reminder
    assert rules(events)[0] == ("plan-stale", "reminded")
    # A failure of the program's own run is not the author's: no rework is counted for it.
    assert ("step-rework", "reminded") not in rules(events)


def _run_until_plan_stale(llm, registry, project):
    # The first write starts the strict four-step interval. Finish on the request right after it expires.
    finish = ("finish", {"success": False, "summary": "the check still fails"})
    _, events, results, _ = run(llm, registry, project, [PLAN, WRITE_CHECKER, BAD, *globs(3), finish])
    return events, results


def test_without_its_text_plan_stale_still_runs_the_check(llm, registry, project, monkeypatch):
    """Withholding the reminder preserves a real failed check and records the suppression."""
    monkeypatch.setenv("FAMILIAR_RULES", "all,-plan-stale-text")
    events, results = _run_until_plan_stale(llm, registry, project)
    [ran] = [e for e in program_checks(events) if e["at"] == "plan-stale"]
    assert ran["ran"] and ran["passed"] is False
    assert ("plan-stale", "suppressed") in rules(events)
    assert ("plan-stale", "reminded") not in rules(events)
    assert not any("[plan: not updated for" in text for text in results)


def test_without_plan_stale_the_periodic_check_does_not_run(llm, registry, project, monkeypatch):
    """Excluding the entire rule prevents both the periodic check and the rule event."""
    monkeypatch.setenv("FAMILIAR_RULES", "all,-plan-stale")
    events, _ = _run_until_plan_stale(llm, registry, project)
    assert not any(e["at"] == "plan-stale" for e in program_checks(events))
    assert not any(name == "plan-stale" for name, _ in rules(events))


def test_the_default_plan_stale_runs_the_check_and_reminds(llm, registry, project, monkeypatch):
    """The default still runs a due check and tells the model about its failure."""
    monkeypatch.delenv("FAMILIAR_RULES", raising=False)
    monkeypatch.delenv("LOCALAGENT_RULES", raising=False)
    events, results = _run_until_plan_stale(llm, registry, project)
    [ran] = [e for e in program_checks(events) if e["at"] == "plan-stale"]
    assert ran["ran"] and ran["passed"] is False
    assert ("plan-stale", "reminded") in rules(events)
    assert "[plan: not updated for" in results[-1]


def test_an_enable_list_keeps_the_plan_stale_text(llm, registry, project, monkeypatch):
    """The text switch is off only when excluded by name: an enable list that names plan-stale (and not the
    switch) still gives the model its reminder, as before the switch existed."""
    monkeypatch.setenv("FAMILIAR_RULES", "plan-stale,program-checks,plan-checks")
    events, results = _run_until_plan_stale(llm, registry, project)
    assert ("plan-stale", "reminded") in rules(events)
    assert "[plan: not updated for" in results[-1]


def test_before_refusing_a_plan_update_the_program_runs_the_steps_it_can(llm, registry, project):
    """H25b: the update claims two steps; one's check passes when the program runs it, so only the other is refused."""
    two = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress", "check": CHECK},
                              {"step": "the CLI takes --category", "status": "pending",
                               "check": f"{PYTHON} -c \"import cli\""}]})
    claim = ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]})
    _, events, results, _ = run(llm, registry, project, [two, WRITE_CHECKER, GOOD, claim, claim, FINISH, FINISH])
    refusal = next(r for r in results if r.startswith("Error: Plan update rejected"))
    assert "(a) unproven steps 2" in refusal and "unproven steps 1" not in refusal
    assert "(the program ran it just now: `" in refusal and "No module named 'cli'" in refusal
    first, second = program_checks(events)[:2]
    assert (first["step"], first["passed"], second["step"], second["passed"]) == (1, True, 2, False)
    assert second["strength"] == "weak"  # only an import
    plans = [e["steps"] for e in events if e["type"] == "plan"]
    assert any(p[0]["status"] == "completed" and p[0]["by"] == "check" and p[1]["status"] != "completed"
               for p in plans)  # step 1 ticked by the program before the refusal


def test_a_check_whose_outcome_a_pipe_hid_is_run_on_its_own_right_away(llm, registry, project):
    """H25c: `check | tail -3` used to wait for finish; now its outcome is known in the same step."""
    _, events, results, agent = run(llm, registry, project, [
        PLAN, WRITE_CHECKER, GOOD, ("Bash", {"command": f"{CHECK} 2>&1 | tail -3"}), FINISH, FINISH])
    piped = results[3]
    assert f"the program ran `{CHECK}` on its own: it passed." in piped
    assert "[plan: step 1 is verified by" in piped  # and the step it proves is ticked
    [ran] = program_checks(events)
    assert (ran["at"], ran["passed"], ran["step"]) == ("hidden", True, None)
    assert agent.checks.verdict() == VERIFIED


def test_a_hidden_check_after_an_export_is_left_to_the_model(llm, registry, project):
    (project / "check.py").write_text("print('ok')\n", encoding="utf-8")
    _, events, results, _ = run(llm, registry, project, [
        ("Bash", {"command": f"export MODE=fast; {PYTHON} check.py | tail -1"}), FINISH, FINISH])
    assert not program_checks(events)  # run alone it would run without MODE
    assert "the check was piped or followed by other commands" in results[0]


def test_what_needs_approval_or_keeps_running_is_not_run_by_the_program(llm, registry, project):
    (project.parent / "outside.py").write_text("print('ok')\n", encoding="utf-8")
    plan = ("Plan", {"steps": [{"step": "it runs from the parent folder", "status": "in_progress",
                                "check": f"{PYTHON} ../outside.py"}, {"step": "serve", "status": "pending"}]})
    _, events, _, _ = run(llm, registry, project, [plan, GOOD, *globs(4), FINISH, FINISH])
    [skipped] = program_checks(events)
    assert not skipped["ran"] and "approval" in skipped["why"]
    assert ("plan-stale", "reminded") in rules(events)  # the reminder, as before

    serve = ("Plan", {"steps": [{"step": "the server answers", "status": "in_progress",
                                 "check": f"{PYTHON} -m uvicorn app:app --port 8765"}]})
    app = ("Write", {"file_path": "app.py", "content": "app = None\n"})
    _, events, _, _ = run(llm, registry, project, [serve, app, *globs(4), FINISH, FINISH])
    [skipped] = program_checks(events)
    assert not skipped["ran"] and "keeps running" in skipped["why"]


def test_a_weak_check_ticks_the_step_but_does_not_make_the_task_verified(llm, registry, project):
    weak = ("Plan", {"steps": [{"step": "write the report module", "status": "in_progress",
                                "check": "test -f report.py"}]})
    result, events, results, _ = run(llm, registry, project, [weak, GOOD, *globs(4), FINISH])
    [ran] = program_checks(events)
    assert ran["passed"] and ran["strength"] == "weak"
    assert last_plan(events)[0]["strength"] == "weak"
    assert any("only looks at files or imports" in r for r in results)
    assert result.verdict == UNVERIFIED  # a file that exists proves nothing about what it does

    strong = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress", "check": CHECK}]})
    result, _, _, _ = run(llm, registry, project, [strong, WRITE_CHECKER, GOOD, ("Bash", {"command": CHECK}), FINISH])
    assert result.verdict == VERIFIED


def test_a_step_reopened_after_its_check_passed_counts_from_that_pass(llm, registry, project, monkeypatch):
    """Measured on the H27 run: a step's check passed at step 27, a review reopened it in the same turn, and the
    step went on counting from step 1, so the task was stopped as stalled at step 36 with 39 tests passing."""
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("program-checks"))  # the stall rule alone
    writes = [("Write", {"file_path": f"w{index}.py", "content": f"x = {index}\n"}) for index in range(24)]
    for call in [PLAN, WRITE_CHECKER, *writes, GOOD]:
        llm.add_tool_calls([call])
    # The check passes and the step is reopened in the same turn, as the step review did inside the tick.
    llm.add_tool_calls([("Bash", {"command": CHECK}), ("Plan", {"update": [{"id": 1, "status": "in_progress"}]})])
    more = [("Write", {"file_path": f"v{index}.py", "content": f"y = {index}\n"}) for index in range(10)]
    result, events, _, _ = run(llm, registry, project, [
        *more, ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]}),
        FINISH, FINISH])
    stalls = [r for r in rules(events) if r[0] == "stall"]
    assert stalls == [("stall", "reminded")]  # the reminder at 25 steps; no stop after the step's check passed
    assert result.reason != "stalled"


def test_a_check_that_does_not_exist_here_is_named_and_does_not_stall_the_task(llm, registry, project):
    """Measured on the H25 run: the step's check named `.venv/bin/python` on Windows. Every program run said the
    command did not exist, the reminder never said so, and the stall rule stopped the task with 50 tests passing."""
    absent = ".venv/no-such-dir/python -c \"import report\""
    plan = ("Plan", {"steps": [{"step": "the report module", "status": "in_progress", "check": absent},
                               {"step": "the CLI", "status": "pending"}]})
    writes = [("Write", {"file_path": f"w{index}.py", "content": f"x = {index}\n"}) for index in range(40)]
    result, events, results, agent = run(llm, registry, project, [plan, GOOD, *writes, FINISH, FINISH])
    reminder = next(r for r in results if "[plan: not updated for" in r)
    assert "that command does not exist on this machine" in reminder
    assert 'update=[{"id": 1, "check": "<a command that runs here>"}]' in reminder
    assert " ".join(absent.split()) in agent.checks.missing
    assert not [r for r in rules(events) if r[0] == "stall"] and result.reason != "stalled"


def test_a_refused_plan_update_says_to_replace_a_check_that_cannot_run(llm, registry, project):
    """Measured on a voxel-island run: the check `dev server + ViewPage screenshots at day/night` could not run, and
    the refusal told the model to run it exactly as written."""
    prose = "dev server + ViewPage screenshots at day/night"
    plan = ("Plan", {"steps": [{"step": "look at the page", "status": "in_progress", "check": prose}]})
    claim = ("Plan", {"update": [{"id": 1, "status": "completed"}]})
    _, events, results, agent = run(llm, registry, project, [plan, GOOD, claim, claim, FINISH, FINISH])
    refusal = next(r for r in results if r.startswith("Error: Plan update rejected"))
    assert f"1. `{prose}` (the program tried it: its command is not found here." in refusal
    assert "install it as the project says and run the check again" in refusal  # a missing tool is not prose
    assert 'if it is no command at all, replace it in this Plan call: update=[{"id": 1, "check":' in refusal
    assert "exactly as written" not in refusal
    [tried] = program_checks(events)
    assert not tried["ran"] and "strength" not in tried  # it proved nothing, strong or weak
    assert " ".join(prose.split()) in agent.checks.missing


def test_a_refused_plan_update_says_to_replace_a_check_that_cannot_prove_the_step(llm, registry, project):
    """A check the program knows is no evidence before running it (one that cannot fail, a description) is to be
    replaced, not run: found in review, it sat under "run each check exactly as written"."""
    plain = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress"}]})
    claim = ("Plan", {"update": [{"id": 1, "status": "completed", "check": "test -f report.py || true"}]})
    _, _, results, _ = run(llm, registry, project, [plain, GOOD, claim, claim, FINISH, FINISH])
    refusal = next(r for r in results if r.startswith("Error: Plan update rejected"))
    assert ("1. `test -f report.py || true` (this check cannot prove the step: it cannot fail: `|| true` makes its "
            "exit code 0") in refusal
    assert "Do not run it; replace it in this Plan call:" in refusal


def test_a_plan_call_that_swaps_a_check_and_marks_its_step_is_judged_on_the_new_check(llm, registry, project):
    """Found in review: the program ran the call's new check and completed the step of the plan as it was, with its
    old check, before the call was merged; a reviewer then saw the old check. Now the run is evidence, and the step
    is completed with the call."""
    old = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress",
                               "check": "test -f never.flag"}]})
    swap = ("Plan", {"update": [{"id": 1, "status": "completed", "check": CHECK}]})
    _, events, results, _ = run(llm, registry, project, [old, WRITE_CHECKER, GOOD, swap, FINISH])
    assert not any(r.startswith("Error: Plan update rejected") for r in results)
    marked = [e["steps"][0] for e in events if e["type"] == "plan" and e["steps"][0]["status"] == "completed"]
    assert marked and all(s["check"] == CHECK for s in marked)  # never completed while it had the old check
    assert marked[0]["by"] == "check"
    assert not any("the program ran step 1's check" in r for r in results)  # it was the call that marked it


def test_the_programs_own_failed_runs_are_not_a_failure_streak(llm, registry, project):
    """Measured on the H25 run: three program reruns of a piped `pytest -q`, failing while the model was still
    writing the tests, stopped the task as stalled (`failed 3 consecutive runs`)."""
    calls = [WRITE_CHECKER]
    for index in range(3):
        calls += [("Write", {"file_path": "report.py", "content": f"def group(rows):\n    return {index}\n"}),
                  ("Bash", {"command": f"{CHECK} 2>&1 | tail -3"})]
    _, events, _, _ = run(llm, registry, project, [PLAN, *calls, GOOD, ("Bash", {"command": CHECK}), FINISH, FINISH])
    assert [e["passed"] for e in program_checks(events) if e["at"] == "hidden"][:3] == [False, False, False]
    assert not [r for r in rules(events) if r[0] == "stall"]


def test_a_check_that_cannot_fail_is_not_kept_and_ticks_nothing(llm, registry, project):
    """Measured on a voxel-scene run: the step "verify the page in a headless browser" had the check
    `test -f tmp/verify.md || true`, and the program ran it and ticked the step. Such a check is dropped when the
    plan is recorded, the model is told why, and a step it then marks is on its word."""
    forced = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress",
                                  "check": "test -f report.py || true"},
                                 {"step": "the CLI takes --category", "status": "pending",
                                  "check": f"{PYTHON} -m pytest -q | tail -3"}]})
    claim = ("Plan", {"update": [{"id": 1, "status": "completed"}]})
    _, events, _, _ = run(llm, registry, project, [forced, GOOD, *globs(4), claim, FINISH, FINISH])
    told = llm.requests[1]["messages"][-1]["content"]
    assert "step 1's check `test -f report.py || true` cannot fail: `|| true` makes its exit code 0" in told
    assert "step 2's check" in told and "its exit code is that of `tail`" in told
    first = next(e for e in events if e["type"] == "plan")
    assert [s["check"] for s in first["steps"]] == ["", ""]
    assert not program_checks(events)  # nothing left for the program to run
    assert last_plan(events)[0]["by"] == "self"


def test_a_check_that_cannot_fail_is_not_run_when_a_plan_call_claims_its_step(llm, registry, project):
    """The same check given in the update that completes the step: step-evidence asks the program to run it
    before the plan is recorded, and the program does not."""
    plain = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress"}]})
    claim = ("Plan", {"update": [{"id": 1, "status": "completed", "check": "test -f report.py || true"}]})
    _, events, _, _ = run(llm, registry, project, [plain, GOOD, claim, claim, FINISH, FINISH])
    assert not [e for e in program_checks(events) if e["ran"]]
    assert last_plan(events)[0]["check"] == "" and last_plan(events)[0]["by"] == "self"


@pytest.mark.parametrize("command,why", [
    ("test -f tmp/verify.md || true", "`|| true`"),
    ("node -e \"import('./src/terrain.js')\" || true", "`|| true`"),
    ("pytest -q; echo done", "`; echo done`"),
    ("pytest -q || exit 0", "`|| exit 0`"),
    ("npm run build 2>&1 | tail -8", "`tail`"),
    ("bash -c 'pytest -q || :'", "`|| :`"),
    ("set -o pipefail; pytest -q | tail -3", ""),
    ("set -e; pytest -q; echo done", ""),  # set -e ends the line at pytest's failure
    ("pytest -q && git diff --stat | head", ""),  # after &&, pytest's failure is the line's status
    ("set +o pipefail; pytest -q | tail -3", "`tail`"),  # pipefail switched off, not on
    ("pytest -q | tail -3  # pipefail", "`tail`"),  # the word alone sets nothing
    ("pip list | grep -i fastapi", ""),
    ("test -f index.html && echo ok", ""),
    ("pytest -q || echo failed && exit 1", ""),
    ("npm run build", ""),
    ("true", ""),
])
def test_which_checks_cannot_fail(command, why):
    from familiar.tools.shell_syntax import always_passes

    found = always_passes(command)
    assert (why in found) if why else found == ""


def test_a_check_that_is_a_description_is_not_kept(llm, registry, project):
    """Measured on a voxel-island run: the check `node --input-type=module smoke test of terrain/meshing count`
    is a sentence. The program ran it at every stale-plan reminder, it failed each time, and the step it belonged
    to stalled the task twice. Dropped when the plan is recorded, and the model is told to write the command."""
    prose = ("Plan", {"steps": [{"step": "the report groups by category", "status": "in_progress",
                                 "check": f"{PYTHON} smoke test of the report grouping"},
                                {"step": "the CLI takes --category", "status": "pending", "check": CHECK}]})
    _, events, _, _ = run(llm, registry, project, [prose, GOOD, *globs(4), FINISH, FINISH])
    told = llm.requests[1]["messages"][-1]["content"]
    assert "step 1's check" in told and "is not a command that can run" in told
    assert "would run a file named `smoke`, and there is none" in told
    first = next(e for e in events if e["type"] == "plan")
    assert [s["check"] for s in first["steps"]] == ["", CHECK]  # a real command stays
    assert not [e for e in program_checks(events) if e["step"] == 1]


@pytest.mark.parametrize("command,prose", [
    ("node --input-type=module smoke test of terrain/meshing count", True),
    ("pytest passes for terrain", True),
    ("python check the island shape now", True),
    ("npm run build && node smoke test of x", True),
    ("npx vite --port 5173 (background) then ViewPage checks", True),
    ("node -e smoke test of terrain gen (counts > 0, bay present)", True),
    ("node -e smoke test of terrain gen", True),
    ("npm ls three vite (run1/project 下)", True),
    ("pytest -k 'unclosed", True),
    ("node tmp/smoke.mjs", False),
    ("node build a b", False),  # build.js is a file here
    ("node app", False),  # one word: app.js may simply not be written yet
    ("node -e \"console.log(1)\" x y z", False),
    ("node -e \"import('./src/x.js').then(m => console.log(m))\"", False),
    ("python -c \"assert (1 + 1) == 2\"", False),
    ("(cd web && npm test)", False),
    ("cd web && (npm run build)", False),
    ("test $(wc -l < build.js) -ge 0", False),
    ("curl -sf http://localhost:$(cat port.txt)/#app", False),
    ("test $((1 + 1)) -eq 2", False),
    ("python -m pytest tests -q", False),
    ("pytest -k 'island and bay' tests", False),
    ("bash scripts/check.sh one two", False),
    ("node app port=80 host=x", False),
    # Measured on a voxel-island run with a Chinese prompt: these were run as written and failed.
    ("npm run build 通过", True),
    ("node -e \"require('three/package.json')\" 通过且 npm ls 正常", True),
    ("node 打印高度图统计与海湾存在性", True),
    ("构建通过", True),
    ("npm run check 退出码 0", True),
    ("npm run build（无报错）", True),
    ("grep -q 通过 out.txt", False),  # a pattern is data
    ("echo 完成", False),
    ("node 校验.mjs", False),  # a file name
    ("pytest tests/测试_岛.py", False),
    ("node -e \"console.log('通过')\"", False),  # quoted
    ("python -m pytest -k \"海湾\"", False),
    ("cat 说明", False),  # a file here
])
def test_which_checks_are_descriptions(tmp_path, command, prose):
    from familiar.tools.shell_syntax import not_a_command

    (tmp_path / "build.js").write_text("", encoding="utf-8")
    (tmp_path / "说明").write_text("", encoding="utf-8")
    assert bool(not_a_command(command, tmp_path)) == prose


def test_prose_with_parentheses_or_unquoted_eval_is_dropped_at_plan_creation(llm, registry, project):
    """Measured on H45 runs: checks like `npx vite --port 5173 (background) then ViewPage checks` and
    `node -e smoke test of terrain gen (counts > 0, bay present)` slipped past creation and left tasks failing."""
    plan = ("Plan", {"steps": [
        {"step": "terrain check", "status": "in_progress",
         "check": "node -e smoke test of terrain gen (counts > 0, bay present)"},
        {"step": "preview check", "status": "pending",
         "check": "npx vite --port 5173 (background) then ViewPage checks"},
        {"step": "real check", "status": "pending", "check": CHECK},
    ]})
    done = ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"},
                                {"id": 3, "status": "completed"}]})
    result, events, _, agent = run(llm, registry, project, [
        plan, WRITE_CHECKER, GOOD, ("Bash", {"command": CHECK}), done, done, FINISH])
    first = next(e for e in events if e["type"] == "plan")
    assert [s["check"] for s in first["steps"]] == ["", "", CHECK]
    assert not [e for e in program_checks(events) if e["step"] in (1, 2)]
    assert result.verdict == UNVERIFIED and result.failed_checks == []
    assert "node -e smoke test of terrain gen (counts > 0, bay present)" in result.stale_checks
    assert "npx vite --port 5173 (background) then ViewPage checks" in result.stale_checks
    assert all(c.command == CHECK for c in agent.checks.latest())


def test_a_check_the_program_may_not_run_is_named_and_does_not_stall_the_task(llm, registry, project):
    """Measured on a restaurant run: step 1's check was `pip list | findstr ...`; findstr lies outside the folder,
    so the program, with nobody to approve, did not run it, 9 times. The reminders said nothing of why, and the
    stall rule stopped the task after 34 minutes of real work."""
    outside = f'"{sys.executable}" -c "import report"'  # an interpreter outside the project folder
    plan = ("Plan", {"steps": [{"step": "the report module", "status": "in_progress", "check": outside},
                               {"step": "the CLI", "status": "pending"}]})
    writes = [("Write", {"file_path": f"w{index}.py", "content": f"x = {index}\n"}) for index in range(40)]
    result, events, results, agent = run(llm, registry, project, [plan, GOOD, *writes, FINISH, FINISH])
    reminder = next(r for r in results if "[plan: not updated for" in r)
    assert "The program cannot run it for you: it needs the user's approval" in reminder
    assert " ".join(outside.split()) in agent.checks.blocked
    assert not [r for r in rules(events) if r[0] == "stall"] and result.reason != "stalled"


def test_a_dropped_check_leaves_the_task_unverified(llm, registry, project):
    """A check that cannot fail is dropped (the step is then the model's word); left so, the task's verdict cannot be
    `verified` on the other checks alone. Replaced by a real check, the step counts again."""
    plan = ("Plan", {"steps": [{"step": "the page works", "status": "in_progress", "check": "test -f page.html || true"},
                               {"step": "the report groups by category", "status": "pending", "check": CHECK}]})
    done = ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]})
    script = [plan, WRITE_CHECKER, GOOD, ("Bash", {"command": CHECK}), done, done, FINISH, FINISH]
    result, _, _, _ = run(llm, registry, project, script)
    assert result.verdict == UNVERIFIED and "test -f page.html || true" in result.stale_checks


def test_a_dropped_check_replaced_by_a_real_one_counts_again(llm, registry, project):
    plan = ("Plan", {"steps": [{"step": "the page works", "status": "in_progress", "check": "test -f page.html || true"},
                               {"step": "the report groups by category", "status": "pending", "check": CHECK}]})
    fixed = ("Plan", {"update": [{"id": 1, "check": CHECK}]})
    done = ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]})
    result, _, _, _ = run(llm, registry, project, [plan, fixed, WRITE_CHECKER, GOOD, ("Bash", {"command": CHECK}),
                                                   done, FINISH, FINISH])
    assert result.verdict == VERIFIED
