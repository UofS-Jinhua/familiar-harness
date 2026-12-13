"""A check that fails over something new each time is getting further, not stuck; and a task that does get stuck goes
on once in a fresh session instead of stopping.

Measured on four stops of palace and restaurant runs on a local model (2026-12-11): in two of them every run of the
task's own test had got past what stopped the run before it, and all the palace runs finished once continued.
"""

import pytest

from familiar.agent import Agent
from familiar.agent.checks import Check, failed_over
from familiar.agent.prompts import STARTED_OVER_INTRO
from familiar.agent.rules import Stall, _Streak
from tests.test_plan_rules import PYTHON

NOTES = "## Next\nUse the library's own mesh instead of engine.py.\n\n## Do not retry\n- the smoke test of it"
DONE = ("finish", {"success": True, "summary": "done"})
GIVE_UP = ("finish", {"success": False, "summary": "blocked"})

NODE = ("AssertionError [ERR_ASSERTION]: {}\n\n{}\n\n    at file:///C:/p/tmp/test.mjs:{}:10\n"
        "    at ModuleJob.run (node:internal/modules/esm/module_job:439:25)\n\nNode.js v24.19.0\n[exit code 1]")


@pytest.fixture(autouse=True)
def default_rules(monkeypatch):
    monkeypatch.delenv("FAMILIAR_RULES", raising=False)
    monkeypatch.delenv("LOCALAGENT_RULES", raising=False)


def pytest_says(*tests):
    names = "\n".join(f"FAILED tests/test_a.py::{t} - AssertionError" for t in tests)
    return f"=========================== short test summary info ===========================\n{names}\n[exit code 1]"


@pytest.mark.parametrize("outputs, counts", [
    # Measured: a palace's own test of its buildings, one part further each time. It was stopped at the fourth.
    (['台基 写入 12617\nFAIL: 台基: 48 voxels break mirror symmetry, e.g. {"x":-28}\nexit=1',
      "台基 写入 12611\n主殿 写入 24498\nFAIL: gate opening at x=-11 is blocked\nexit=1",
      '主殿 写入 24498\nFAIL: 山门: 45 voxels break mirror symmetry, e.g. {"x":-2}\nexit=1',
      '山门 写入 8664\nFAIL: 钟鼓楼: 62 voxels break mirror symmetry, e.g. {"x":33}\nexit=1'], [1, 1, 1, 1]),
    # Measured: the test of a roof. Only its figures moved.
    (["zanjian: 层数=11 檐口 14×14 ok\njuanpeng: 层数=1\n  PROBLEM: 层数过少 (1)\nFAIL: 屋面形态异常",
      "zanjian: 层数=17 檐口 14×14 ok\njuanpeng: 层数=1\n  PROBLEM: 层数过少 (1)\nFAIL: 屋面形态异常",
      "zanjian: 层数=17 檐口 13×13 ok\njuanpeng: 层数=2\n  PROBLEM: 层数过少 (2)\nFAIL: 屋面形态异常"], [1, 2, 3]),
    # Two tests failing, then one of them, then that one again (measured on a restaurant's test of its 2-hour rule).
    ([pytest_says("test_book", "test_cancel"), pytest_says("test_book"), pytest_says("test_book")], [1, 1, 2]),
    ([pytest_says("test_a"), pytest_says("test_a", "test_b")], [1, 2]),  # worse
    ([pytest_says("test_a"), pytest_says("test_b"), pytest_says("test_a")], [1, 1, 2]),  # back where it was
    (["FAIL one", "FAIL two\nFAIL three\nFAIL four\nFAIL five"], [1, 2]),  # one mended, four broken
    ([NODE.format("AO should be darker", "0.5 !== 0.6", 96), NODE.format("x=0 mirrors x=-1", "52 !== 65", 137)], [1, 1]),
    ([NODE.format("not equal", "402 !== 500", 64), NODE.format("not equal", "4 !== 3", 151)], [1, 2]),  # only figures
    (["", "", ""], [1, 2, 3]),
    (["FAIL one", ""], [1, 2]),  # a run that says nothing is no progress
    # Ten tests failing, then a syntax error before any of them: short, and no progress.
    ([pytest_says(*"abcdefghij"), 'Traceback\n  File "a.py", line 1\nSyntaxError: invalid syntax'], [1, 2]),
    # An import error, then the tests run: further; then one of four mended and two broken: not further.
    (["E   ImportError: cannot import name 'grid'", pytest_says(*"abcd"), pytest_says(*"abcef")], [1, 1, 2]),
    (["E   ImportError: cannot import name 'grid'", pytest_says(*"abcd"), pytest_says(*"abc")], [1, 1, 1]),
    # The same for a script that prints FAIL lines, which names no test: five checks failing, then a syntax error...
    (["FAIL: a\nFAIL: b\nFAIL: c\nFAIL: d\nFAIL: e", "file:///p/t.mjs:3\nSyntaxError: Unexpected token ')'"], [1, 2]),
    # ...and a syntax error, then the script gets to its five checks.
    (["file:///p/t.mjs:3\nSyntaxError: Unexpected token ')'", "FAIL: a\nFAIL: b\nFAIL: c\nFAIL: d\nFAIL: e"], [1, 1]),
    # Ten tests failing, then pytest cannot collect the file (its ERROR line looks like a failed test).
    ([pytest_says(*"abcdefghij"), ("ERROR collecting tests/test_a.py\nE   ImportError: cannot import name 'x'\n"
                                   "ERROR tests/test_a.py\n!!! Interrupted: 1 error during collection")], [1, 2]),
    (["Traceback\n  File \"a.py\", line 3\nNameError: name 'x' is not defined",
      "Traceback\n  File \"a.py\", line 9\nNameError: name 'lerp' is not defined"], [1, 1]),
])
def test_what_counts_as_the_same_failure(outputs, counts):
    streak, found = _Streak(Check("node tmp/test.mjs", False, 1)), []
    for output in outputs:
        streak.add(output)
        found.append(streak.same)
    assert found == counts


@pytest.mark.parametrize("output, over", [
    ("At least 5 bars expected, got 3\n[exit code 1]", {"At least # bars expected, got #"}),
    ("Passed 3/10, failed 7\n[exit code 1]", {"Passed #/#, failed #"}),
    ("ok 1 - loads\nnot ok 2 - draws\n[exit code 1]", {"not ok # - draws"}),
    ("    at Object.<anonymous> (/p/t.js:3:9)\nError: boom\n[exit code 1]", {"Error: boom"}),
])
def test_lines_that_say_what_failed_are_kept(output, over):
    assert failed_over(output) == over


def stalls(events):
    return [(e["action"], e["detail"]) for e in events if e["type"] == "rule" and e["rule"] == "stall"]


def play(llm, registry, project, *sessions, **kwargs):
    """Run an agent on the calls of each session; every session but the last is ended by its notes."""
    for n, calls in enumerate(sessions):
        if n:
            llm.add_text(NOTES)
        for call in calls:
            llm.add_tool_calls([call])
    events = []
    agent = Agent(registry, project, on_event=events.append, approver=lambda *_a, **_k: True, **kwargs)
    return agent.run("build the palace"), events


def says(text):
    """state.txt, which check.py prints as what it fails over."""
    return "Write", {"file_path": "state.txt", "content": f"FAIL: {text}\n"}


CHECK = ("Bash", {"command": f"{PYTHON} check.py"})
THINGS = ["the base", "the gate", "the hall", "the tower", "the wall", "the roof", "the pond"]


@pytest.fixture
def checker(project):
    (project / "check.py").write_text("import pathlib, sys\nprint(pathlib.Path('state.txt').read_text())\nsys.exit(1)\n",
                                      encoding="utf-8")
    (project / "read.txt").write_text("a line\n", encoding="utf-8")


def test_a_check_that_gets_further_is_no_stall_up_to_six_failures(llm, registry, project, checker):
    calls = [call for thing in THINGS[:Stall.TRIES - 1] for call in (says(thing), CHECK)]
    _, events = play(llm, registry, project, [*calls, GIVE_UP])
    assert stalls(events) == []


def test_six_failures_in_a_row_are_one_whatever_they_are_over(llm, registry, project, checker):
    calls = [call for thing in THINGS[:Stall.TRIES] for call in (says(thing), CHECK)]
    _, events = play(llm, registry, project, [*calls, GIVE_UP])
    [(action, detail)] = stalls(events)
    assert action == "reminded" and "failed 6 consecutive runs" in detail and "over one thing after another" in detail


def test_the_same_failure_is_still_a_stall_at_three(llm, registry, project, checker):
    calls = [call for n in range(3) for call in (says(f"{n} cells of the base"), CHECK)]
    _, events = play(llm, registry, project, [*calls, GIVE_UP])
    [(action, detail)] = stalls(events)
    assert action == "reminded" and "failed 3 consecutive runs" in detail


def test_running_a_failing_check_again_without_a_change_neither_counts_nor_resets(llm, registry, project, checker):
    base = [call for n in range(2) for call in (says(f"{n} cells of the base"), CHECK)]
    _, events = play(llm, registry, project, [*base, CHECK, says("2 cells of the base"), CHECK, GIVE_UP])
    [(action, detail)] = stalls(events)
    assert action == "reminded" and "failed 3 consecutive runs" in detail


SAME = [("Read", {"file_path": "read.txt"})] * 4  # reminded at the third, ended at the fourth


def test_a_task_that_stalls_goes_on_in_a_fresh_session(llm, registry, project, checker):
    result, events = play(llm, registry, project, SAME, [DONE])
    assert result.success and result.reason == "finished" and result.sessions == 2
    assert [action for action, _ in stalls(events)] == ["reminded", "forced"]
    asked = llm.requests[4]["messages"][-1]["content"]
    assert "kept going round in circles" in asked and "a fresh session will go on" in asked
    opening = llm.requests[5]["messages"]
    assert len(opening) == 2 and "Use the library's own mesh instead of engine.py." in opening[1]["content"]
    assert STARTED_OVER_INTRO in opening[1]["content"] and "ran out of context" not in opening[1]["content"]
    assert any(e["type"] == "notice" and "in a fresh session" in e["text"] for e in events)


def test_stalling_again_stops_it(llm, registry, project, checker):
    """The count starts over with the session: again a reminder first."""
    llm_calls = [SAME, SAME]
    for n, calls in enumerate(llm_calls):
        for call in calls:
            llm.add_tool_calls([call])
        llm.add_text(NOTES)
    events = []
    result = Agent(registry, project, on_event=events.append, approver=lambda *_a, **_k: True).run("t")
    assert not result.success and result.reason == "stalled" and result.sessions == 2
    assert [action for action, _ in stalls(events)] == ["reminded", "forced", "reminded", "forced"]


@pytest.mark.parametrize("how", ["switched off", "sub-agent", "read-only", "no steps left"])
def test_who_stops_at_once(llm, registry, project, checker, monkeypatch, how):
    if how == "switched off":
        monkeypatch.setenv("FAMILIAR_RULES", "all,-stall-restart")
    kwargs = {"sub-agent": {"role": "subagent"}, "read-only": {"read_only": True},
              "no steps left": {"max_steps": 4, "step_extension": "off"}}.get(how, {})
    for call in SAME:
        llm.add_tool_calls([call])
    llm.add_text(NOTES)
    result = Agent(registry, project, approver=lambda *_a, **_k: True, **kwargs).run("t")
    assert result.reason == "stalled" and result.sessions == 1


def test_a_pass_after_three_failures_is_no_stall(llm, registry, project, checker):
    (project / "check.py").write_text("import pathlib, sys\ntext = pathlib.Path('state.txt').read_text()\nprint(text)\n"
                                      "sys.exit(0 if 'all' in text else 1)\n", encoding="utf-8")
    calls = [call for n in range(3) for call in (says(f"{n} cells of the base"), CHECK)]
    result, events = play(llm, registry, project, [*calls, says("all fine"), CHECK, DONE])
    assert result.reason == "finished" and [action for action, _ in stalls(events)] == ["reminded"]
