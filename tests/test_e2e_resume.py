"""The resume path end to end, through the real ``fam run`` (H27, docs/harness-plan-appendix.md).

The restaurant runs of 2026-11-20 broke on the paths between a review and a Continue: a fix pass whose
process was killed, a Continue whose review started over, a second look that ended without a word. The unit
tests each cover one piece; these run the whole chain the way a user does: ``fam run --review`` in an empty
folder, unattended (stdin from NUL, no ``-y``), the process killed in the middle of the fix pass, then
``fam run --resume --review``. Every way the second look can end has to leave a ``review`` event.
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from scripted_server import ScriptedLLM

from familiar.cli.main import main
from familiar.config import home_dir
from familiar.fsutil import remove_tree
from familiar.store import Store
from familiar.worktree import direct

TASK = "add half()"
FINDING = "1. half.py divides by zero."


def fam(*args: str, work: Path) -> subprocess.Popen:
    """``fam run`` as its own process, unattended: what an evaluation (and a crash) does to it.

    Its output goes to a file, not a pipe nobody reads while it runs (a full pipe would stall it).
    """
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    log = (work.parent / "fam.log").open("ab")
    try:
        return subprocess.Popen([sys.executable, "-m", "familiar.cli.main", "run", "-w", str(work), *args],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)
    finally:
        log.close()


def logged(work: Path) -> str:
    return (work.parent / "fam.log").read_text(encoding="utf-8", errors="replace")


def wait_for_requests(server: ScriptedLLM, count: int, process: subprocess.Popen, work: Path,
                      timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while len(server.requests) < count:
        if process.poll() is not None:
            raise AssertionError(f"fam ended early:\n{logged(work)}")
        if time.monotonic() > deadline:
            process.kill()
            process.wait(30)
            raise AssertionError(f"only {len(server.requests)} of {count} requests arrived:\n{logged(work)}")
        time.sleep(0.05)


def output(process: subprocess.Popen, work: Path, timeout: float = 120) -> str:
    process.wait(timeout)
    return logged(work)


def chain(work: Path) -> tuple[Store, list]:
    store = Store(home_dir() / "familiar.db")
    return store, store.tasks(store.latest_chat(str(work)))


def reviews(store: Store, task_id: str) -> list[dict]:
    return [e for e in store.events(task_id) if e["type"] == "review"]


def killed_in_the_fix_pass(server: ScriptedLLM, work: Path) -> None:
    """The author writes half.py, the reviewer finds a bug, and the process dies while the fix is under way."""
    server.add_tool_calls([("Write", {"file_path": "half.py", "content": "def half(x):\n    return x / 0\n"})])
    server.add_tool_calls([("finish", {"success": True, "summary": "added half()"})])
    server.add_tool_calls([("finish", {"success": False, "summary": FINDING})])  # the reviewer
    server.add_tool_calls([("Read", {"file_path": "half.py"})])  # the fix pass begins
    hold = threading.Event()
    server.add_text("## Next\nKeep going.", hold=hold)  # never answered: the process is killed
    process = fam("--review", TASK, work=work)
    try:
        wait_for_requests(server, 5, process, work)
        process.kill()  # what `taskkill //F //IM python.exe` did to the second run
        process.wait(30)
    finally:
        hold.set()


@pytest.fixture
def work(tmp_path, isolated_home):
    folder = tmp_path / "restaurant"
    folder.mkdir()
    return folder


@pytest.fixture
def server(work):
    with ScriptedLLM(lmstudio=True) as scripted:
        assert main(["init", "--base-url", scripted.base_url]) == 0
        yield scripted


def test_a_killed_fix_pass_is_resumed_and_its_findings_get_their_second_look(server, work):
    killed_in_the_fix_pass(server, work)
    store, tasks = chain(work)
    [crashed] = tasks
    assert crashed.finished is None  # what a killed process leaves
    assert FINDING.removeprefix("1. ") in crashed.state["review_findings"] and crashed.state["review_base"]
    # The crash leaves the baseline held by its ref, so a compaction before the Continue keeps it (H28).
    held = subprocess.run(["git", f"--git-dir={direct.snapshot_dir(work.resolve())}", "for-each-ref",
                           "--format=%(objectname)", direct.BASE_REFS + crashed.id],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert held == crashed.state["review_base"]
    assert [(r["round"], r["clean"]) for r in reviews(store, crashed.id)] == [(1, False)]

    server.add_tool_calls([("Read", {"file_path": "half.py"})])
    server.add_tool_calls([("Edit", {"file_path": "half.py", "old_string": "x / 0", "new_string": "x / 2"})])
    for _ in range(2):  # finish, and the memory reminder the review's findings bring
        server.add_tool_calls([("finish", {"success": True, "summary": "fixed the divisor"})])
    server.add_tool_calls([("finish", {"success": True, "summary": "The divisor is 2 now."})])  # the reviewer
    done = fam("--resume", "--review", work=work)
    text = output(done, work)
    assert done.returncode == 0, text

    store, tasks = chain(work)
    first, resumed = tasks
    assert resumed.continues == first.id and resumed.success
    assert [(r["round"], r["clean"]) for r in reviews(store, resumed.id)] == [(2, True)]
    look = server.requests[-1]["messages"][1]["content"]
    assert "# What you found the first time" in look and "divides by zero" in look and "x / 2" in look
    assert "checked the fix: no problems left" in resumed.result
    assert (work / "half.py").read_text(encoding="utf-8") == "def half(x):\n    return x / 2\n"


def resume_the_fix(server: ScriptedLLM, work: Path, *edit: tuple) -> tuple[Store, object, str]:
    server.add_tool_calls([("Read", {"file_path": "half.py"})])
    if edit:
        server.add_tool_calls(list(edit))
    for _ in range(2):
        server.add_tool_calls([("finish", {"success": True, "summary": "fixed the divisor"})])
    done = fam("--resume", "--review", work=work)
    text = output(done, work)
    store, tasks = chain(work)
    return store, tasks[-1], text


def test_a_second_look_that_reaches_no_verdict_says_so(server, work):
    killed_in_the_fix_pass(server, work)
    # No reply is queued for the reviewer: its request fails, which is no verdict.
    store, resumed, text = resume_the_fix(
        server, work, ("Edit", {"file_path": "half.py", "old_string": "x / 0", "new_string": "x / 2"}))
    [review] = reviews(store, resumed.id)
    assert review["round"] == 2 and review["skipped"].startswith("the review did not finish"), text
    assert resumed.success


def test_a_second_look_whose_baseline_is_gone_says_so(server, work):
    killed_in_the_fix_pass(server, work)
    remove_tree(home_dir() / "snapshots")  # what a cleanup of the private snapshots could do between the runs
    store, resumed, text = resume_the_fix(
        server, work, ("Edit", {"file_path": "half.py", "old_string": "x / 0", "new_string": "x / 2"}))
    [review] = reviews(store, resumed.id)
    assert review["round"] == 2 and review["skipped"] and review["skipped"] != "no changes are left to review", text


def test_a_fix_that_leaves_nothing_to_look_at_says_so(server, work):
    killed_in_the_fix_pass(server, work)
    # The fix takes the broken file out again: compared with where the first run started, nothing is left.
    store, resumed, text = resume_the_fix(server, work, ("Bash", {"command": "rm half.py"}))
    [review] = reviews(store, resumed.id)
    assert (review["round"], review["skipped"]) == (2, "no changes are left to review"), text


def test_a_crash_before_any_review_still_has_the_crashed_work_reviewed(server, work):
    """The process dies while the author is still writing: the Continue's review covers both runs' files."""
    server.add_tool_calls([("Write", {"file_path": "half.py", "content": "def half(x):\n    return x / 2\n"})])
    hold = threading.Event()
    server.add_text("## Next\nKeep going.", hold=hold)
    process = fam("--review", TASK, work=work)
    try:
        wait_for_requests(server, 2, process, work)
        process.kill()
        process.wait(30)
    finally:
        hold.set()

    server.add_tool_calls([("Write", {"file_path": "test_half.py",
                                      "content": "from half import half\n\n\ndef test_half():\n"
                                                 "    assert half(4) == 2\n"})])
    server.add_tool_calls([("finish", {"success": True, "summary": "added half() and its test"})])
    server.add_tool_calls([("finish", {"success": True, "summary": "Both files are fine."})])  # the reviewer
    done = fam("--resume", "--review", work=work)
    text = output(done, work)
    store, tasks = chain(work)
    [review] = reviews(store, tasks[-1].id)
    assert review["clean"] and review["round"] == 1, text
    looked_at = server.requests[-1]["messages"][1]["content"]
    assert "+++ b/half.py" in looked_at and "+++ b/test_half.py" in looked_at, looked_at[:3000]
