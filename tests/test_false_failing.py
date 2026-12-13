"""A finished task is ``failing`` only over what its files get wrong, and handoff notes are told only of files that
are not there.

Measured on four qwen4 runs of 2026-12-10. A restaurant app that passed every check ended `failing` over two early
test runs: one fixed long before, one whose test had been deleted; finish's five reruns all went to later page
checks. A stock report ended `failing` over a script in ./tmp that had tried a web site and been refused. And 30 of
the 34 paths that handoff notes were told do not exist did exist, in a subfolder.
"""

import shlex
import sys
from pathlib import Path

import pytest

from familiar.agent.checks import MAX_FAILED_RERUNS, MAX_RERUNS, CheckLog, web_probe
from familiar.agent.handoff import note_comparison, note_corrections
from familiar.tools.workspace import Workspace

PYTHON = shlex.quote(Path(sys.executable).as_posix())


def observe(log, ws, command, code):
    return log.observe("Bash", {"command": command}, f"output\n[exit code {code}]", False, ws=ws)


def script(project, name, code=0):
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"import sys\nsys.exit({code})\n", encoding="utf-8")
    return f"{PYTHON} {name}"


def test_finish_reruns_an_old_failure_that_later_checks_pushed_out(project):
    ws, log = Workspace(project), CheckLog()
    old = observe(log, ws, script(project, "old.py"), 1)  # it failed then; as the files are, it passes
    for n in range(MAX_RERUNS + 3):
        observe(log, ws, script(project, f"later{n}.py"), 0)
    log.wrote("app.py")
    ran = log.refresh(ws)
    assert old in ran and old.passed and len(ran) == MAX_RERUNS + 1
    assert log.failing() == [] and log.verdict() == "unverified"  # the later ones that were not rerun are stale


def test_an_old_failure_that_still_fails_is_failing(project):
    ws, log = Workspace(project), CheckLog()
    old = observe(log, ws, script(project, "old.py", 3), 1)
    for n in range(MAX_RERUNS + 3):
        observe(log, ws, script(project, f"later{n}.py"), 0)
    log.wrote("app.py")
    assert old in log.refresh(ws) and old.exit_code == 3
    assert log.failing() == [old] and log.verdict() == "failing"


def test_an_old_failure_whose_test_was_deleted_is_dropped(project):
    ws, log = Workspace(project), CheckLog()
    (project / "test_app.py").write_text("def test_kept():\n    pass\n", encoding="utf-8")
    deleted = observe(log, ws, f"{PYTHON} -m pytest test_app.py::test_debug -q", 1)
    for n in range(MAX_RERUNS + 1):
        observe(log, ws, script(project, f"later{n}.py"), 0)
    log.wrote("app.py")
    log.refresh(ws)
    assert deleted not in log.latest() and log.failing() == []


def test_only_so_many_failures_are_rerun(project):
    ws, log = Workspace(project), CheckLog()
    for n in range(MAX_FAILED_RERUNS + 2):
        observe(log, ws, script(project, f"old{n}.py"), 1)
    log.wrote("app.py")
    assert len(log.refresh(ws)) == MAX_FAILED_RERUNS
    assert len(log.failing()) == 2 and log.verdict() == "failing"  # not known to be fixed


def test_a_test_run_with_other_report_options_replaces_the_failure(project):
    ws, log = Workspace(project), CheckLog()
    observe(log, ws, "pytest tests/test_a.py::test_x -q --tb=long -p no:cacheprovider --showlocals", 1)
    observe(log, ws, "pytest tests/test_a.py::test_x -q -p no:cacheprovider -s", 0)
    assert [c.passed for c in log.latest()] == [True]
    observe(log, ws, "python -m unittest discover -p test_a.py", 1)  # -p names what runs here
    observe(log, ws, "python -m unittest discover -p test_b.py", 0)
    assert [c.passed for c in log.latest()] == [True, False, True]


FETCH = "import urllib.request\nurllib.request.urlopen('{}').read()\n"


@pytest.mark.parametrize("name, source, probe", [
    ("tmp/try_site.py", FETCH.format("https://quotes.example.com/nvda.csv"), True),
    ("tmp/deep/try_site.py", FETCH.format("https://quotes.example.com/nvda.csv"), True),
    ("tmp/try_site.mjs", "const r = await fetch('https://quotes.example.com/nvda');\n", True),
    ("tmp/smoke.py", FETCH.format("http://localhost:8000/api/menu"), False),  # the project's own server
    ("tmp/smoke.py", FETCH.format("http://127.0.0.1:8000/api/menu"), False),
    ("tmp/shots.mjs", "import { chromium } from 'playwright-core';\nawait page.goto(process.argv[2]);\n", False),
    ("tmp/parse.py", "# from https://quotes.example.com/nvda\nprint(open('tmp/nvda.html').read())\n", False),
    ("scripts/fetch.py", FETCH.format("https://quotes.example.com/nvda.csv"), False),  # the work itself
])
def test_a_scratch_script_that_fetches_from_the_web_is_no_check(project, name, source, probe):
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    command = f"node {name}" if name.endswith("mjs") else f"python {name}"
    ws, log = Workspace(project), CheckLog()
    assert web_probe(command, project) is probe
    observe(log, ws, command, 1)
    assert (log.failing() == []) is probe


def test_a_web_probe_the_plan_names_is_the_steps_check(project):
    (project / "tmp").mkdir()
    (project / "tmp/try_site.py").write_text(FETCH.format("https://quotes.example.com/a"), encoding="utf-8")
    ws, log = Workspace(project), CheckLog()
    log.declared = {"python tmp/try_site.py"}
    assert observe(log, ws, "python tmp/try_site.py", 1) in log.failing()


def test_notes_may_call_a_file_by_its_name_alone(project):
    for path in ("src/engine/roof.js", "dist/宫殿.html", "app/routers/menu.py", "node_modules/three/three.js"):
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_text("", encoding="utf-8")
    text = "Fix `roof.js` and engine/roof.js, rebuild `宫殿.html`; routers/menu.py is done. `oof.js`, `three.js`, gone.py."
    _, compared = note_comparison(text, [], CheckLog())
    assert note_corrections(text, project, compared)["missing_paths"] == ["oof.js", "three.js", "gone.py"]
