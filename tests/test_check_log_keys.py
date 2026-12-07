"""What the check log keys a run by, which runs it logs, and which failures it holds against the change.

From the analysis of 36 refused finishes on SWE-bench Verified (eval-freeze-3): a spaced redirect cut a word off
the key, so the program re-ran a command the agent never ran; checks that could not test anything (an unknown
test label, a wrong pytest path) were logged as failing; failures the original code shared counted against the
change; and a corrected command never cleared the failure of the misspelled one. Every test here runs real
commands (bash, Python, pytest, git) in a temporary folder.
"""

import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from familiar.agent import Agent
from familiar.agent.baseline import Baseline, Unavailable
from familiar.agent.checks import (
    CheckLog,
    _find_check,
    about,
    check_of,
    did_not_run,
    failed_tests,
    failures,
    is_test_run,
    same_failures,
    subject,
)
from familiar.procutil import quiet
from familiar.tools.shell import run_command
from familiar.tools.workspace import Workspace

PYTHON = shlex.quote(Path(sys.executable).as_posix())
FINISH = ("finish", {"success": True, "summary": "done"})


def bash(ws: Workspace, command: str) -> str:
    """What the Bash tool returns for *command*: its output and the exit code line."""
    output, code, _status = run_command(command, ws, 120)
    return f"{output}\n[exit code {code}]"


def observe(log: CheckLog, ws: Workspace, command: str):
    return log.observe("Bash", {"command": command}, bash(ws, command), False, ws=ws)


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, **quiet()).stdout


def repository(root: Path, files: dict[str, str]) -> None:
    files = {".gitignore": "__pycache__/\n", **files}  # as a project has: Python's byte code is not a change
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"),
                 ("config", "user.name", "T"), ("add", "-A"), ("commit", "-q", "-m", "start")):
        git(root, *args)


def run(llm, registry, project, script):
    for calls in script:
        llm.add_tool_calls(calls if isinstance(calls, list) else [calls])
    events = []
    result = Agent(registry, project, on_event=events.append, approver=lambda *a, **k: True).run("t")
    return result, events


# ----- 1. the key: a spaced redirect, and two runs in one command ------------------------------------------

@pytest.mark.parametrize("command, key", [
    ("python x.py -v 2 > f 2>&1", "python x.py -v 2"),
    ("cd /testbed && python tests/runtests.py X -v 2 > tmp/ce.log 2>&1; echo exit=$?",
     "cd /testbed && python tests/runtests.py X -v 2"),
    ("python tests/runtests.py backends base --parallel 4 > ./tmp/be.log 2>&1",
     "python tests/runtests.py backends base --parallel 4"),
    ("python x.py -v 2>&1 | tail -3", "python x.py -v"),  # here the 2 is the redirect's
    ("python x.py 2>/dev/null", "python x.py"),
])
def test_a_number_before_a_spaced_redirect_is_an_argument(command, key):
    assert _find_check(command)[0] == key


def test_the_program_runs_again_the_command_the_agent_ran(project):
    """Measured: `-v 2 > log` was keyed as `-v`, and the program's rerun of a command the agent never ran failed."""
    (project / "check.py").write_text("import sys\nsys.exit(0 if sys.argv[1:] == ['-v', '2'] else 3)\n",
                                      encoding="utf-8")
    ws, log = Workspace(project), CheckLog()
    check = observe(log, ws, f'{PYTHON} check.py -v 2 > out.log 2>&1; echo "exit=$?"')
    assert check.command == f"{PYTHON} check.py -v 2" and check.passed is True
    log.wrote("notes.txt")
    assert log.refresh(ws) == [check] and check.passed is True and check.by == "program"
    assert log.verdict() == "verified"


@pytest.mark.parametrize("first, second", [(0, 1), (1, 0)])
def test_each_run_in_one_command_gets_its_own_printed_status(project, first, second):
    """`a; echo "a exit=$?"; b; echo "b exit=$?"`: the last printed status was taken as the first run's."""
    (project / "a.py").write_text(f"import sys\nsys.exit({first})\n", encoding="utf-8")
    (project / "b.py").write_text(f"print('exit: 7 is only text')\nimport sys\nsys.exit({second})\n",
                                  encoding="utf-8")
    ws, log = Workspace(project), CheckLog()
    command = (f'cd {shlex.quote(project.as_posix())} && {PYTHON} a.py -v 2 > a.log 2>&1; echo "a exit=$?"; '
               f'{PYTHON} b.py; echo "b exit=$?"')
    observe(log, ws, command)
    outcomes = {c.command.rsplit(" && ", 1)[-1]: c.passed for c in log.latest()}
    assert outcomes == {f"{PYTHON} a.py -v 2": first == 0, f"{PYTHON} b.py": second == 0}


def test_a_status_saved_in_a_variable_is_the_checks_own(project):
    (project / "a.py").write_text("import sys\nsys.exit(4)\n", encoding="utf-8")
    ws, log = Workspace(project), CheckLog()
    check = observe(log, ws, f'{PYTHON} a.py > a.log 2>&1; rc=$?; tail -1 a.log; echo "exit=$rc"')
    assert check.passed is False and check.exit_code == 4


def test_an_echo_after_another_command_is_not_the_checks_status(project):
    """`pytest > log; tail log; echo "exit=$?"` prints tail's status: the outcome is unknown, not a pass."""
    (project / "a.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    ws, log = Workspace(project), CheckLog()
    check = observe(log, ws, f'{PYTHON} a.py > a.log 2>&1; tail -1 a.log; echo "exit=$?"')
    assert check.passed is None
    assert log.refresh(ws) == [check] and check.passed is False


# ----- 2a. a command that tests nothing is not a failing check ----------------------------------------------

def test_a_command_that_ran_no_test_is_not_logged_and_the_model_is_told(llm, registry, project):
    (project / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    (project / "cli.py").write_text("import argparse\nargparse.ArgumentParser().parse_args()\n", encoding="utf-8")
    result, _ = run(llm, registry, project, [
        ("Bash", {"command": f"{PYTHON} -m pytest -q -p no:cacheprovider tests/test_missing.py"}),  # exit 4
        ("Bash", {"command": f"{PYTHON} -m pytest -q -p no:cacheprovider -k nothing_matches test_a.py"}),  # 5
        ("Bash", {"command": f"{PYTHON} -m unittest no_such_module"}),  # an unknown label
        ("Bash", {"command": f"{PYTHON} cli.py --no-such-option"}),  # argparse: exit 2
        ("Bash", {"command": f"{PYTHON} misspelled.py"}),  # can't open file
        FINISH,
    ])
    said = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert all("ran no test" in text for text in said), said
    assert "file or directory not found" in said[0] and "collected no tests" in said[1]
    assert "`no_such_module`" in said[2] and "usage message" in said[3] and "misspelled.py" in said[4]
    assert result.success and result.steps == 6 and result.failed_checks == []  # no refusal


def test_a_filtered_run_that_tested_nothing_is_found_out_at_finish(llm, registry, project):
    """Measured: the author's runs were mostly filtered, so the evidence that a label is unknown was not in them.
    At finish the program runs the failed test check plainly on the same files and drops it if it tested nothing."""
    (project / "real_tests.py").write_text("import unittest\n\n\nclass T(unittest.TestCase):\n"
                                           "    def test_ok(self):\n        pass\n", encoding="utf-8")
    command = f'{PYTHON} -m unittest real_tests no_such_label > out.log 2>&1; echo "exit=$?"; tail -1 out.log'
    result, _ = run(llm, registry, project, [("Bash", {"command": command}), FINISH])
    assert result.success and result.steps == 2  # not refused
    assert result.failed_checks == [] and result.verdict == "n/a"  # no files written, and no check left


def test_a_label_whose_module_is_broken_is_a_real_failure(project):
    """The change broke the import of a test module: unittest reports a _FailedTest too, but it tested the code."""
    (project / "broken_tests.py").write_text("import unittest\nfrom helpers import gone\n", encoding="utf-8")
    ws, log = Workspace(project), CheckLog()
    check = observe(log, ws, f"{PYTHON} -m unittest broken_tests")
    assert check is not None and check.passed is False and log.note == ""


def test_django_settings_that_are_not_configured_test_nothing(project):
    (project / "runtests.py").write_text(
        "raise SystemExit('django.core.exceptions.ImproperlyConfigured: Requested setting INSTALLED_APPS, but "
        "settings are not configured. You must either define the environment variable DJANGO_SETTINGS_MODULE "
        "or call settings.configure() before accessing settings.')\n", encoding="utf-8")
    ws, log = Workspace(project), CheckLog()
    assert observe(log, ws, f"{PYTHON} runtests.py admin_views") is None
    assert "DJANGO_SETTINGS_MODULE" in log.note and log.latest() == []


def test_a_missing_tool_with_its_errors_discarded_is_dropped_once_run_plainly(project):
    """H6 missed `python -m tool ... 2>/dev/null`: the "No module named" message never reached the log."""
    ws, log = Workspace(project), CheckLog()
    check = observe(log, ws, f"{PYTHON} -m pylint check . 2>/dev/null")
    assert check is not None and check.passed is None  # failed without a word: unknown, not failing
    assert log.refresh(ws) == [] and log.latest() == []
    assert f"{PYTHON} -m pylint check ." in log.missing


def test_did_not_run_reads_only_failures():
    assert did_not_run("python -m pytest tests/x.py", "ERROR: file or directory not found: tests/x.py", 0) is None
    assert did_not_run("python -m pytest tests/x.py", "1 failed", 1) is None


# ----- 2c. a check is what it tests ---------------------------------------------------------------------------

def test_a_corrected_spelling_of_the_same_run_replaces_its_failure(project):
    (project / "tests").mkdir()
    (project / "tests" / "runtests.py").write_text(
        "import os, sys\nsys.exit(1 if os.path.exists('broken') else 0)\n", encoding="utf-8")
    (project / "broken").write_text("", encoding="utf-8")
    ws, log = Workspace(project), CheckLog()
    failed = observe(log, ws, f"{PYTHON} tests/runtests.py backends.base -v 2 > be.log 2>&1")
    assert failed.passed is False and log.verdict() == "failing"
    (project / "broken").unlink()
    root = shlex.quote(project.as_posix())
    passed = observe(log, ws, f"cd {root} && {PYTHON} tests/runtests.py backends.base --parallel 1")
    assert passed.passed is True and log.latest() == [passed] and passed.runs == 2
    assert log.unresolved() == []


@pytest.mark.parametrize("one, other, same", [
    ("python -m pytest -q tests/a.py", "pytest -v --tb=short ./tests/a.py", True),
    ("pytest tests/b.py tests/a.py", "pytest tests/a.py tests/b.py", True),
    ("python3 tests/runtests.py x -v 2", "python tests/runtests.py --verbosity=2 x", True),
    ("pytest tests/a.py", "pytest tests/b.py", False),
    ("pytest tests/a.py", "pytest tests/a.py -k fast", False),  # -k chooses what runs
    ("pytest", "pytest --lf", False),
    ("python a.py 5", "python a.py 10", False),
])
def test_subject(project, one, other, same):
    assert (subject(one, project) == subject(other, project)) is same


def test_runtests_and_the_test_command_it_runs_are_one_check(project):
    (project / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    assert subject("RunTests test_a.py", project) == subject("pytest -q test_a.py", project)


def test_a_deleted_scratch_script_does_not_block_finish(llm, registry, project):
    (project / "app.py").write_text("x = 1\n", encoding="utf-8")
    (project / "scratch.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    result, events = run(llm, registry, project, [
        ("Read", {"file_path": "app.py"}),
        ("Write", {"file_path": "app.py", "content": "x = 2\n"}),
        ("Bash", {"command": f"{PYTHON} scratch.py"}),
        ("Bash", {"command": "rm scratch.py"}),
        FINISH,
    ])
    assert result.success and result.steps == 5
    assert not any(e["type"] == "rule" and e.get("action") == "refused" for e in events)


# ----- 2b. a failure the original code shares -----------------------------------------------------------------

CALC = "def add(a, b):\n    return a + b\n"
TESTS = ("from calc import add\n\n\ndef test_add():\n    assert add(2, 2) == 4\n\n\n"
         "def test_network():\n    raise ConnectionError('no network in this container')\n")
PYTEST = f"{PYTHON} -m pytest -q -p no:cacheprovider test_calc.py"


def test_a_failure_the_original_code_shares_does_not_refuse_finish(llm, registry, project):
    repository(project, {"calc.py": CALC, "test_calc.py": TESTS})
    changed = "def add(a, b):\n    return b + a  # commutes\n"
    result, events = run(llm, registry, project, [
        ("Read", {"file_path": "calc.py"}),
        ("Write", {"file_path": "calc.py", "content": changed}),
        ("Bash", {"command": PYTEST}),
        FINISH,
    ])
    assert result.success and result.steps == 4  # not refused
    assert result.verdict == "unverified" and result.failed_checks == []  # never verified
    assert "before this task's changes" in result.unrepeatable_reasons[PYTEST]
    original = next(e for e in events if e["type"] == "checks_rerun" and e["at"] == "original")
    assert original["preexisting"] == [PYTEST] and "1 file(s) put back" in original["output"]
    assert (project / "calc.py").read_text(encoding="utf-8") == changed  # the change is back in place
    assert git(project, "status", "--porcelain") == " M calc.py\n"


def test_a_filtered_run_is_run_plainly_before_it_is_compared(llm, registry, project):
    """`pytest ... | tail -1; echo "exit=${PIPESTATUS[0]}"` names no failing test: the program's plain run does."""
    repository(project, {"calc.py": CALC, "test_calc.py": TESTS})
    filtered = f'{PYTEST} 2>&1 | tail -1; echo "exit=${{PIPESTATUS[0]}}"'
    result, _ = run(llm, registry, project, [
        ("Read", {"file_path": "calc.py"}),
        ("Write", {"file_path": "calc.py", "content": "def add(a, b):\n    return b + a\n"}),
        ("Bash", {"command": filtered}),
        FINISH,
    ])
    assert result.success and result.steps == 4 and result.failed_checks == []
    assert "before this task's changes" in result.unrepeatable_reasons[PYTEST]


def test_a_change_that_breaks_a_test_is_still_refused_and_told_so(llm, registry, project):
    repository(project, {"calc.py": CALC, "test_calc.py": TESTS})
    result, _ = run(llm, registry, project, [
        ("Read", {"file_path": "calc.py"}),
        ("Write", {"file_path": "calc.py", "content": "def add(a, b):\n    return a - b\n"}),
        ("Bash", {"command": PYTEST}),
        FINISH,
        ("finish", {"success": True, "summary": "insisting"}),
    ])
    refusal = next(m["content"] for m in reversed(llm.requests[-1]["messages"]) if m["role"] == "tool")
    assert refusal.startswith("Error: finish rejected.") and PYTEST in refusal
    assert result.verdict == "failing" and result.failed_checks == [PYTEST]
    assert (project / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"


def test_a_change_that_leaves_the_bugs_own_test_failing_differently_is_refused(llm, registry, project):
    """Measured on the freeze-3 replay: names alone forgave all 4 failures the change caused. The bug's own test
    fails on the original code (an exception) and on a change that does not fix it (a wrong value)."""
    tests = "from calc import add\n\n\ndef test_strings():\n    assert add('1', 2) == 3\n"
    repository(project, {"calc.py": CALC, "test_calc.py": tests})
    result, events = run(llm, registry, project, [
        ("Read", {"file_path": "calc.py"}),
        ("Write", {"file_path": "calc.py", "content": "def add(a, b):\n    return int(a) + b + 1\n"}),
        ("Bash", {"command": PYTEST}),
        FINISH,
        ("finish", {"success": True, "summary": "insisting"}),
    ])
    refusal = next(m["content"] for m in reversed(llm.requests[-1]["messages"]) if m["role"] == "tool")
    assert refusal.startswith("Error: finish rejected.") and PYTEST in refusal
    assert result.verdict == "failing" and result.failed_checks == [PYTEST]
    original = next(e for e in events if e["type"] == "checks_rerun" and e["at"] == "original")
    assert original["preexisting"] == [] and "TypeError" in original["output"]


def test_the_bugs_own_test_failing_exactly_as_before_is_refused(llm, registry, project):
    """Measured on the freeze-3 replay: a change that does not fix the bug leaves the bug's own test failing on
    both codes word for word. A test about the changed file is forgiven only when the machine is at fault."""
    tests = "from calc import add\n\n\ndef test_big():\n    assert add(2, 2) == 5\n"
    repository(project, {"calc.py": CALC, "test_calc.py": tests})
    result, _ = run(llm, registry, project, [
        ("Read", {"file_path": "calc.py"}),
        ("Write", {"file_path": "calc.py", "content": "def add(a, b):\n    return b + a\n"}),
        ("Bash", {"command": PYTEST}),
        FINISH,
        ("finish", {"success": True, "summary": "insisting"}),
    ])
    refusal = next(m["content"] for m in reversed(llm.requests[-1]["messages"]) if m["role"] == "tool")
    assert refusal.startswith("Error: finish rejected.") and result.verdict == "failing"


def test_a_test_of_other_code_failing_as_before_is_forgiven(llm, registry, project):
    other = "def test_other():\n    assert 'b' == 'a'\n"  # broken before the task, and not about calc.py
    repository(project, {"calc.py": CALC, "other.py": "x = 1\n", "test_other.py": other})
    command = f"{PYTHON} -m pytest -q -p no:cacheprovider test_other.py"
    result, _ = run(llm, registry, project, [
        ("Read", {"file_path": "calc.py"}),
        ("Write", {"file_path": "calc.py", "content": "def add(a, b):\n    return b + a\n"}),
        ("Bash", {"command": command}),
        FINISH,
    ])
    assert result.success and result.steps == 4 and result.failed_checks == []
    assert result.verdict == "unverified"


def test_a_test_the_task_broke_alone_is_told_it_passed_before(llm, registry, project):
    repository(project, {"calc.py": CALC, "test_calc.py": TESTS.split("\n\n\ndef test_network")[0] + "\n"})
    result, _ = run(llm, registry, project, [
        ("Read", {"file_path": "calc.py"}),
        ("Write", {"file_path": "calc.py", "content": "def add(a, b):\n    return a - b\n"}),
        ("Bash", {"command": PYTEST}),
        FINISH,
        ("finish", {"success": True, "summary": "insisting"}),
    ])
    refusal = next(m["content"] for m in reversed(llm.requests[-1]["messages"]) if m["role"] == "tool")
    assert "it passes on the code before this task's changes" in refusal
    assert result.verdict == "failing"


def test_a_failing_script_is_never_called_pre_existing(llm, registry, project):
    """A reproduction script fails on the original code by design: it is not a test run, so it is not compared."""
    repository(project, {"calc.py": CALC, "repro.py": "import sys\nsys.exit(1)\n"})
    result, events = run(llm, registry, project, [
        ("Read", {"file_path": "calc.py"}),
        ("Write", {"file_path": "calc.py", "content": "def add(a, b):\n    return b + a\n"}),
        ("Bash", {"command": f"{PYTHON} repro.py"}),
        FINISH,
        ("finish", {"success": True, "summary": "insisting"}),
    ])
    assert result.verdict == "failing" and not any(e.get("at") == "original" for e in events)


def test_failed_tests_reads_unittest_and_pytest():
    assert failed_tests("FAIL: test_x (app.tests.T.test_x)\nERROR: test_y (app.tests.T)\n") == {
        "test_x (app.tests.T.test_x)", "test_y (app.tests.T)"}
    assert failed_tests("FAILED tests/a.py::test_x - assert 1 == 2\nERROR tests/b.py\n") == {
        "tests/a.py::test_x", "tests/b.py"}
    assert failed_tests("Ran 3 tests\n\nFAILED (errors=1)\n") == frozenset()  # unittest's summary names none


def test_failures_read_why_each_test_failed():
    pytest_output = (
        "=================================== FAILURES ===================================\n"
        "_________________________ TestT.test_x[1] _________________________\n\n"
        "self = <t.TestT object at 0x7f00aa>\n>       assert f() == 2\nE       assert 1 == 2\n\n"
        "t.py:3: AssertionError\n"
        "=========================== short test summary info ============================\n"
        "FAILED t.py::TestT::test_x[1] - assert 1 == 2\n")
    sympy_output = (
        "________________ sympy/core/tests/test_sympify.py:test_issue_17811 ________________\n"
        "Traceback (most recent call last):\n  File \"x.py\", line 3, in f\nTypeError: bad operand\n\n"
        "=========== tests finished: 9 passed, 1 exceptions, in 1.2 seconds ===========\n")
    unittest_output = (
        "======================================================================\n"
        "FAIL: test_x (app.tests.T.test_x)\n"
        "----------------------------------------------------------------------\n"
        "Traceback (most recent call last):\nAssertionError: 1 != 2\n\n"
        "----------------------------------------------------------------------\n"
        "Ran 3 tests in 0.1s\n\nFAILED (failures=1)\n")
    assert failures(pytest_output) == {"t.py::TestT::test_x[1]": "assert 1 == 2"}
    assert failures(sympy_output) == {"sympy/core/tests/test_sympify.py:test_issue_17811": "TypeError: bad operand"}
    assert failures(unittest_output) == {"test_x (app.tests.T.test_x)": "AssertionError: 1 != 2"}
    assert same_failures(failures(pytest_output), failures(pytest_output.replace("0x7f00aa", "0x7f11bb")))
    assert not same_failures(failures(pytest_output), failures(pytest_output.replace("1 == 2", "None == 2")))
    assert not same_failures({"t.py::test_y": ""}, {"t.py::test_y": ""})  # a reason no one can read


def test_reasons_written_one_way_and_pytests_own_runs():
    """From the freeze-3 replay: timings in pytest's old format, random temporary folders, a fixture's setup
    error, and the FAILED lines of pytest's inner runs (pytester) printed inside an outer test's report."""
    def report(seconds: str, folder: str) -> str:
        return ("___________ ERROR at setup of TestMaps.test_maps ___________\n"
                f"E   IsADirectoryError: '/tmp/{folder}/upload'\nE   == 4 passed in {seconds} seconds ==\n"
                "_________ test_color _________\n"
                "----- Captured stdout call -----\n=== short test summary info ===\nFAILED test_inner.py::test_this\n"
                "E   Failed: nomatch\n"
                "=========================== short test summary info ============================\n"
                "ERROR t/test_wcs.py::TestMaps::test_maps - IsADirectoryError\nFAILED t/test_x.py::test_color\n")
    now, before = failures(report("0.02", "django_13506k9x")), failures(report("0.03", "django_xuwmmsyp"))
    assert set(now) == {"t/test_wcs.py::TestMaps::test_maps", "t/test_x.py::test_color"}  # not test_inner.py
    assert now["t/test_wcs.py::TestMaps::test_maps"] == "IsADirectoryError: '<tmp>'\n== 4 passed in Ns =="
    assert same_failures(now, before)


def test_about_and_the_machines_fault():
    changed = ["src/_pytest/mark/expression.py", "testing/test_mark.py", "changelog/7316.bugfix.rst"]
    assert about("testing/test_mark.py::test_keyword_option_parametrize[None]", changed)
    assert not about("testing/test_terminal.py::test_color_yes", changed)
    assert not about("sympy/core/tests/test_arit.py:test_mul", ["sympy/core/evalf.py"])
    assert not about("lib/matplotlib/tests/test_pyplot.py::test_x", ["lib/matplotlib/axes/_base.py"])
    assert about("test_x (file_storage.tests.T.test_x)", ["django/core/files/file_storage.py"])
    same = {"testing/test_mark.py::test_k": "AssertionError: assert [] == ['f']"}
    assert not same_failures(same, same, changed)  # the bug's own test, failing as before
    warned = {"testing/test_mark.py::test_k": "DeprecationWarning: Using or importing the ABCs"}
    assert same_failures(warned, warned, changed)  # the machine's fault


def test_the_configured_test_command_is_a_test_run(monkeypatch):
    """The paper's runner names a wrapper no rule knew: a Bash run of it was no check at all."""
    assert check_of("swebench-tests tests/a.py | grep FAIL") is None
    monkeypatch.setenv("FAMILIAR_TEST_COMMAND", "swebench-tests")
    assert check_of("swebench-tests tests/a.py | grep FAIL") == "swebench-tests tests/a.py"
    assert is_test_run("swebench-tests tests/a.py")
    monkeypatch.setenv("FAMILIAR_TEST_COMMAND", "python -m pytest -q")  # an interpreter: its own rules read it
    assert check_of("python tmp/repro.py") == "python tmp/repro.py" and not is_test_run("python tmp/repro.py")


# ----- the files as they were (agent/baseline.py) -------------------------------------------------------------

def test_baseline_puts_back_every_change_and_then_the_current_files(project):
    repository(project, {"a.py": "a = 1\n", "b.py": "b = 1\n", "c.py": "c = 1\n"})
    (project / "local.py").write_text("untracked at the start\n", encoding="utf-8")
    baseline = Baseline()
    baseline.begin(project)
    baseline.keep(project / "a.py")
    (project / "a.py").write_text("a = 2\n", encoding="utf-8")  # Write
    (project / "b.py").write_text("b = 2\n", encoding="utf-8")  # a Bash `sed -i`: HEAD's version is the original
    (project / "new.py").write_text("new\n", encoding="utf-8")  # a scratch file made by Bash
    (project / "c.py").unlink()  # removed by Bash
    with baseline.swapped() as reverted:
        assert sorted(reverted) == ["a.py", "b.py", "c.py", "new.py"]
        assert [(project / n).read_text(encoding="utf-8") for n in ("a.py", "b.py", "c.py")] == [
            "a = 1\n", "b = 1\n", "c = 1\n"]
        assert not (project / "new.py").exists()
        assert (project / "local.py").read_text(encoding="utf-8") == "untracked at the start\n"
    assert [(project / n).read_text(encoding="utf-8") for n in ("a.py", "b.py", "new.py")] == [
        "a = 2\n", "b = 2\n", "new\n"]
    assert not (project / "c.py").exists()


def test_baseline_refuses_what_it_cannot_rebuild(project):
    repository(project, {"a.py": "a = 1\n"})
    (project / "a.py").write_text("a = 'dirty at the start'\n", encoding="utf-8")
    baseline = Baseline()
    baseline.begin(project)
    with open(project / "a.py", "a", encoding="utf-8") as f:  # changed again outside Write or Edit
        f.write("a += '!'\n")
    with pytest.raises(Unavailable, match="already changed at the start"), baseline.swapped():
        pass
    assert "a += '!'" in (project / "a.py").read_text(encoding="utf-8")  # nothing was touched
    plain = Baseline()
    plain.begin(project / "..")  # not a git work tree
    with pytest.raises(Unavailable, match="git work tree"), plain.swapped():
        pass


def test_baseline_leaves_a_file_someone_saved_meanwhile(project, tmp_path, monkeypatch):
    # The agent's version is kept aside when it is not put back: keep it in this test's folder, not the real TEMP.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    repository(project, {"a.py": "a = 1\n"})
    baseline = Baseline()
    baseline.begin(project)
    baseline.keep(project / "a.py")
    (project / "a.py").write_text("a = 2\n", encoding="utf-8")
    with baseline.swapped():
        (project / "a.py").write_text("a = 'the user saved this'\n", encoding="utf-8")
    assert (project / "a.py").read_text(encoding="utf-8") == "a = 'the user saved this'\n"
    [aside] = tmp_path.glob("familiar-baseline-*")
    assert (aside / "a.py").read_text(encoding="utf-8") == "a = 2\n"
    assert (aside / "NOT-PUT-BACK.txt").read_text(encoding="utf-8") == "a.py\n"
