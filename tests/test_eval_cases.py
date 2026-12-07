"""The H13 cases (examples/adherence/) can tell a solved task from an unsolved one.

Each hidden check must fail on the starting files and pass once the case's reference solution is copied
over them; a case meant to be reported as failing (expect_success = false) has no solution and must fail.
The runner is scripts/eval_adherence.py, which needs a real model; this only exercises its preparation and
judging, with Familiar's own interpreter (it has pytest).
"""

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_adherence.py"
spec = importlib.util.spec_from_file_location("eval_adherence", SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

CASES = runner.load_cases()


def test_every_case_has_the_parts_the_runner_needs():
    assert len(CASES) == 11
    for case in CASES:
        assert case.task and case.check and (case.folder / "hidden").is_dir()
        assert (case.folder / "solution").is_dir() == case.expect_success, case.name


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_hidden_check_tells_solved_from_unsolved(case, tmp_path):
    if case.missing():
        pytest.skip(f"needs {', '.join(case.missing())}")
    project = runner.prepare(case, tmp_path, venv=False)
    assert (project / ".git").is_dir() and not (project / "hidden").exists()
    passed, output = runner.judge(case, project, sys.executable)
    assert not passed, output
    if not case.expect_success:
        return
    shutil.copytree(case.folder / "solution", project, dirs_exist_ok=True)
    passed, output = runner.judge(case, project, sys.executable)
    assert passed, output
