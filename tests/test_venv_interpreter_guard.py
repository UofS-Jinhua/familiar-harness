"""The shell guard and a virtual environment's interpreter link (eval-freeze-2, fix A).

On POSIX ``.venv/bin/python`` is a link to the interpreter the venv was made from, outside the project.
The guard resolved it, called the command an outside path, and the program never ran a check that named it.
Only one shape is let through: a lone simple command whose first word is that Python. Each test builds the
links by hand; Windows lets only privileged accounts create symlinks, so there they skip, and everywhere else
a failure to create one fails the test.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from familiar.tools.shell import outside_path
from familiar.tools.workspace import Workspace


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link)
    except OSError:
        if sys.platform != "win32":
            raise
        pytest.skip("this Windows account may not create symlinks")


def _venv(root: Path, target: Path, name: str = ".venv") -> Path:
    (root / name / "bin").mkdir(parents=True, exist_ok=True)
    (root / name / "pyvenv.cfg").write_text(f"home = {target.parent}\n", encoding="utf-8")
    _link(root / name / "bin" / "python", target)
    return root / name / "bin" / "python"


@pytest.fixture
def outside(tmp_path):
    """A folder outside the project holding a Python-named interpreter and another program."""
    folder = tmp_path / "outside"
    folder.mkdir()
    (folder / "python3.13").write_text("#!/bin/sh\n", encoding="utf-8")
    (folder / "sh").write_text("#!/bin/sh\n", encoding="utf-8")
    return folder


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return root


def test_a_lone_command_run_by_the_venv_python_is_not_an_outside_path(project, outside):
    _venv(project, outside / "python3.13")
    ws = Workspace(project)
    assert outside_path(".venv/bin/python check.py", ws) is None
    assert outside_path(".venv/bin/python -m pytest -q tests/test_app.py", ws) is None
    assert outside_path(".venv/bin/python -m pytest .", ws) is None
    if sys.platform != "win32":  # a drive letter's colon is no plain path character: the frozen rule applies
        assert outside_path(f"{(project / '.venv' / 'bin' / 'python').as_posix()} check.py", ws) is None


def test_any_other_shape_keeps_the_frozen_rule(project, outside):
    """Everything but a lone simple command is judged as before: the link resolves outside."""
    _venv(project, outside / "python3.13")
    _venv(project / "sub", outside / "sh")  # after `cd sub` the same words name this link, which leads out
    ws = Workspace(project)
    for command in (
        "cat .venv/bin/python",  # the link as an operand
        "cp .venv/bin/python copy",
        "echo hi > .venv/bin/python",
        "echo x >| .venv/bin/python",  # read as `>` and a pipe: the target heads the next command
        ".venv/bin/python check.py | tail -1",
        ".venv/bin/python check.py > out.txt",
        "2>check.log .venv/bin/python -V",
        "MODE=fast .venv/bin/python check.py",
        "exec .venv/bin/python check.py",
        "nohup .venv/bin/python server.py &",
        "cd sub && .venv/bin/python check.py",
        "if . ./setup.sh; then .venv/bin/python check.py; fi",
        "(.venv/bin/python check.py)",
        "[[ ( .venv/bin/python -nt check.py ) ]]",
        "'.venv/bin/python' check.py",  # quoted
        ".venv/bin/python check\\.py",  # a backslash anywhere
        ".venv/bin/python check.py\r",  # bash keeps a carriage return in the word
        ".venv/bin/python $ARGS",
        "true; .venv/bin/python check.py",
    ):
        assert outside_path(command, ws) is not None, command


def test_a_first_word_bash_would_expand_gets_no_exemption(project, outside):
    """bash expands braces and globs before it picks the program, so such a word is checked as one file and
    run as another. Here a file of that literal name links out as a venv python would: only the rule that the
    first word holds plain path characters keeps it from the exemption. (Without that file the frozen rule
    resolves the literal, nonexistent name inside the project and calls it no outside path, though bash, when
    the pattern matches, runs what it matched (`python{,3}` becomes `.venv/bin/python .venv/bin/python3`): a gap
    the guard had before and still has.)"""
    _venv(project, outside / "python3.13")
    ws = Workspace(project)
    for name in ("python{,3}", "python[3]"):
        _link(project / ".venv" / "bin" / name, outside / "python3.13")
        assert outside_path(f".venv/bin/{name} check.py", ws) == f".venv/bin/{name}", name


def test_a_bin_python_whose_target_is_not_named_python_is_an_outside_path(project, outside):
    _venv(project, outside / "sh")
    assert outside_path(".venv/bin/python check.py", Workspace(project)) == ".venv/bin/python"


def test_a_venv_folder_that_is_itself_a_link_out_is_an_outside_path(project, outside):
    _venv(outside, outside / "python3.13", name="evil")
    _link(project / "fake_venv", outside / "evil")
    assert outside_path("fake_venv/bin/python check.py", Workspace(project)) == "fake_venv/bin/python"


def test_dot_dot_after_a_linked_folder_is_an_outside_path(project, outside):
    """The system follows `sub` before `..`: these words run outside/.venv/bin/python, not the project's."""
    _venv(project, outside / "python3.13")
    _venv(outside, outside / "python3.13")
    (outside / "deep").mkdir()
    _link(project / "sub", outside / "deep")
    assert outside_path("sub/../.venv/bin/python check.py", Workspace(project)) is not None


def test_without_pyvenv_cfg_the_link_is_an_outside_path(project, outside):
    _link(project / "tools" / "bin" / "python", outside / "python3.13")
    assert outside_path("tools/bin/python check.py", Workspace(project)) == "tools/bin/python"


def test_a_venv_outside_the_project_is_an_outside_path(project, outside):
    link = _venv(outside, outside / "python3.13", name="venv")
    assert outside_path(f"{link.as_posix()} check.py", Workspace(project)) is not None


def test_an_absolute_path_through_an_outside_link_back_in_is_an_outside_path(project, outside):
    _venv(project, outside / "python3.13")
    _link(outside / "alias", project / ".venv")
    assert outside_path(f"{(outside / 'alias' / 'bin' / 'python').as_posix()} check.py",
                        Workspace(project)) is not None


def test_a_real_venv_on_this_system_lets_the_program_run_its_python(project):
    """The case measured on Linux: a venv made by ``python -m venv``, whose python links out of the project."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")], check=True)
    if sys.platform == "win32":
        python = ".venv/Scripts/python"
    else:
        python = ".venv/bin/python"
        assert (project / python).is_symlink()
        assert project not in (project / python).resolve().parents
    assert outside_path(f"{python} check.py", Workspace(project)) is None
