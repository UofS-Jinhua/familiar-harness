"""A task whose process died is interrupted, not running; `fam audit` counts a task and its Continues once (H33).

Measured on the second restaurant run: the task whose `fam run` was killed stayed `running` with no end,
and `fam audit` showed only the Continue: success 100%, no plan, no review, no crash.
"""

import json
import subprocess
import sys
import threading

import pytest
from scripted_server import ScriptedLLM
from test_e2e_resume import FINDING, TASK, chain, fam, output, wait_for_requests

from familiar import audit
from familiar.agent import ChatSession
from familiar.cli.main import main
from familiar.processes import ABANDONED, close_abandoned
from familiar.store import Store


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


def killed_after_a_plan_and_a_review(server, work):
    server.add_tool_calls([("Plan", {"steps": [{"step": "write half()", "status": "in_progress",
                                                "check": "test -f half.py"}]})])
    server.add_tool_calls([("Write", {"file_path": "half.py", "content": "def half(x):\n    return x / 0\n"})])
    server.add_tool_calls([("Bash", {"command": "test -f half.py"})])
    server.add_tool_calls([("finish", {"success": True, "summary": "added half()"})])
    server.add_tool_calls([("finish", {"success": False, "summary": FINDING})])  # the reviewer
    server.add_tool_calls([("Read", {"file_path": "half.py"})])
    hold = threading.Event()
    server.add_text("## Next\nKeep going.", hold=hold)
    process = fam("--review", TASK, work=work)
    try:
        wait_for_requests(server, len(server.requests) + 7, process, work)
        process.kill()
        process.wait(30)
    finally:
        hold.set()


def audited(work, *extra) -> dict:
    done = subprocess.run([sys.executable, "-m", "familiar.cli.main", "audit", "-w", str(work), "--json", *extra],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout)


def test_a_killed_task_is_marked_interrupted_the_next_time_familiar_starts(server, work):
    killed_after_a_plan_and_a_review(server, work)
    store, [crashed] = chain(work)
    assert crashed.finished is None
    state = crashed.state

    audited(work)  # any start of the CLI that opens the database
    store, [ended] = chain(work)
    assert (ended.reason, ended.success, ended.result) == ("interrupted", False, ABANDONED)
    assert ended.finished is not None and ended.created <= ended.finished and ended.elapsed > 0
    # The author's 4 steps and the fix pass's 2, as a finished task counts them; the reviewer's step is not one.
    assert ended.steps == 6
    assert ended.state == state and ended.plan == crashed.plan  # left as they were for a Continue
    assert ChatSession.continuable(store, ended.chat_id).id == ended.id


def test_a_task_whose_process_still_runs_is_left_alone(tmp_path):
    store = Store(tmp_path / "live.db")
    chat = store.new_chat(tmp_path)
    task_id = store.add_task(chat, "running here", "test", tmp_path)  # owned by this very process
    assert close_abandoned(store) == []
    assert store.tasks(chat)[0].finished is None
    store.close()


def test_a_crash_and_its_continue_count_as_one_delegation(server, work):
    killed_after_a_plan_and_a_review(server, work)
    server.add_tool_calls([("Read", {"file_path": "half.py"})])
    server.add_tool_calls([("Edit", {"file_path": "half.py", "old_string": "x / 0", "new_string": "x / 2"})])
    for _ in range(2):
        server.add_tool_calls([("finish", {"success": True, "summary": "fixed the divisor"})])
    server.add_tool_calls([("finish", {"success": True, "summary": "The divisor is 2 now."})])
    done = fam("--resume", "--review", work=work)
    text = output(done, work)
    assert done.returncode == 0, text

    [group] = audited(work)["groups"]
    assert group["tasks"] == 1 and group["success_rate"] == 1.0
    assert group["continued"] == 1 and group["crashes"] == 1
    assert group["plan_steps"] == 1  # the plan the crashed run made, carried by the Continue
    assert group["reviews"] == {"clean": 1}

    each = audited(work, "--tasks")
    [single] = each["groups"]
    assert single["tasks"] == 2 and single["success_rate"] == 0.5 and single["crashes"] == 1
    assert {t["reason"] for t in each["tasks"]} == {"interrupted", "finished"}

    store, tasks = chain(work)
    rows = audit.chained(audit.collect(store))
    [row] = rows
    assert row.links == 2 and row.steps == sum(t.steps for t in tasks) and row.task_id == tasks[0].id
    assert row.reason == "finished" and row.success
