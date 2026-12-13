"""The program's verdict on a task (H14): what the checks prove about the files as they are, beside what the model says."""

import shlex
import sys
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

from familiar.agent import Agent, ChatSession
from familiar.agent.checks import CheckLog
from familiar.cli.render import TerminalRenderer
from familiar.store import Store
from familiar.tools.browser import BROWSER_ENV, find_browser, make_view_page_tool
from familiar.tools.workspace import Workspace

# Read at import, before conftest turns ViewPage off for the other tests (as tests/test_browser.py does).
BROWSER = find_browser()
needs_browser = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium on this machine")
PYTHON = shlex.quote(Path(sys.executable).as_posix())
CHECK = f"{PYTHON} check.py"
FINISH = ("finish", {"success": True, "summary": "done"})


def allow(*_args, **_kwargs) -> bool:
    return True  # the venv's python is outside the project, which asks for approval


def checker(project: Path) -> None:
    """check.py passes unless a.txt says "bad", and counts its runs in .cache/runs.txt: a folder the program does not
    put back after its own reruns (``KeptFiles``)."""
    (project / ".cache").mkdir(exist_ok=True)
    (project / "a.txt").write_text("good\n", encoding="utf-8")
    (project / "check.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "with open('.cache/runs.txt', 'a') as f:\n    f.write('x')\n"
        "bad = 'bad' in Path('a.txt').read_text()\n"
        "print('a.txt is bad' if bad else 'a.txt is fine')\nsys.exit(1 if bad else 0)\n", encoding="utf-8")


def runs(project: Path) -> int:
    counted = project / ".cache" / "runs.txt"
    return len(counted.read_text()) if counted.is_file() else 0


def write(text: str) -> tuple[str, dict]:
    return ("Write", {"file_path": "a.txt", "content": text})


def run(llm, registry, project, script, task="t"):
    for calls in script:
        llm.add_tool_calls(calls if isinstance(calls, list) else [calls])
    events = []
    agent = Agent(registry, project, on_event=events.append, approver=allow)
    return agent.run(task), events, agent


def test_a_result_goes_stale_with_the_next_write_and_the_program_runs_it_again(project):
    checker(project)
    log, ws = CheckLog(), Workspace(project)
    assert log.verdict() == "unverified"  # nothing was checked
    log.observe("Bash", {"command": CHECK}, "a.txt is fine\n[exit code 0]", False)
    assert log.verdict() == "verified" and log.unconfirmed() == []
    log.wrote()
    check = log.latest()[0]
    assert log.stale(check) and log.verdict() == "unverified" and log.unconfirmed() == [check]

    assert log.refresh(ws) == [check] and runs(project) == 1
    assert check.by == "program" and check.passed and not log.stale(check) and log.verdict() == "verified"
    assert log.refresh(ws) == [] and runs(project) == 1  # fresh: nothing to run

    (project / "a.txt").write_text("bad\n", encoding="utf-8")
    log.wrote()
    assert log.refresh(ws) == [check] and not check.passed and check.exit_code == 1
    assert "[FAILED · exit code 1]" in check.output and "a.txt is bad" in check.output
    assert log.verdict() == "failing"
    assert log.refresh(ws) == []  # it failed on the files as they are: nothing to learn from another run
    (project / "a.txt").write_text("good\n", encoding="utf-8")
    log.wrote()
    assert log.refresh(ws) == [check] and log.verdict() == "verified"  # fixed since: the program finds out


def test_checked_after_the_last_write_is_verified(llm, registry, project):
    checker(project)
    result, events, _ = run(llm, registry, project, [("Read", {"file_path": "a.txt"}), write("better\n"),
                                                     ("Bash", {"command": CHECK}), FINISH])
    assert result.success and result.verdict == "verified" and result.stale_checks == []
    assert next(e for e in events if e["type"] == "finish")["verdict"] == "verified"
    assert runs(project) == 1 and not any(e["type"] == "checks_rerun" for e in events)  # fresh: not run again


def test_a_write_after_the_check_is_checked_again_by_the_program_without_a_step(llm, registry, project):
    checker(project)
    result, events, _ = run(llm, registry, project, [("Bash", {"command": CHECK}), ("Read", {"file_path": "a.txt"}),
                                                     write("better\n"), FINISH])
    assert result.success and result.verdict == "verified" and result.steps == 4  # the model was not asked
    assert runs(project) == 2
    rerun = next(e for e in events if e["type"] == "checks_rerun")
    assert rerun["at"] == "finish" and rerun["count"] == 1 and rerun["failed"] == 0


def test_a_change_that_broke_the_check_is_refused_with_the_output_and_recorded_as_failing(llm, registry, project):
    checker(project)
    result, events, _ = run(llm, registry, project, [
        ("Bash", {"command": CHECK}), ("Read", {"file_path": "a.txt"}), write("bad\n"), FINISH,
        ("finish", {"success": True, "summary": "done; the check is wrong about a.txt"})])
    refusal = llm.requests[4]["messages"][-1]["content"]
    assert refusal.startswith("Error: finish rejected. You changed files after these checks last ran")
    assert "[FAILED · exit code 1]" in refusal and "a.txt is bad" in refusal
    assert [(e["rule"], e["action"]) for e in events if e["type"] == "rule"] == [("stale-checks", "refused")]
    # The model insisted: it is believed, and the record says what the program found.
    assert result.success and result.verdict == "failing" and result.failed_checks == [CHECK]
    finish = next(e for e in events if e["type"] == "finish")
    assert finish["success"] and finish["verdict"] == "failing"
    assert runs(project) == 2  # the second finish changed nothing since: not run a third time


def test_fixing_it_after_the_refusal_is_checked_again(llm, registry, project):
    checker(project)
    result, _, _ = run(llm, registry, project, [
        ("Bash", {"command": CHECK}), ("Read", {"file_path": "a.txt"}), write("bad\n"), FINISH,
        write("good again\n"), FINISH])
    # The failure is stale now, so the program runs the check once more instead of asking the model to.
    assert result.success and result.verdict == "verified" and result.steps == 6 and runs(project) == 3


COUNTER = """<!doctype html><title>Counter</title><body><button id="inc">+</button><span id="count">0</span>
<script>
const STEP = 1;
document.getElementById("inc").onclick = () => {
  const count = document.getElementById("count");
  count.textContent = String(Number(count.textContent) + STEP);
};
</script></body>"""
READ_COUNT = "document.getElementById('count').textContent"
PAGE_CHECK = ("ViewPage", {"url": "counter.html", "steps": [{"click": "#inc"}, {"click": "#inc"},
                                                           {"eval": READ_COUNT, "expect": "2"}]})


@needs_browser
def test_a_page_check_from_before_the_last_write_is_tried_again_by_the_program(llm, registry, project, monkeypatch):
    """H14b: the program repeats the call with the same arguments; no shell is involved."""
    monkeypatch.setenv(BROWSER_ENV, BROWSER)
    (project / "counter.html").write_text(COUNTER, encoding="utf-8")
    retitled = ("Write", {"file_path": "counter.html", "content": COUNTER.replace("<title>Counter", "<title>Count")})
    result, events, _ = run(llm, registry, project, [PAGE_CHECK, ("Read", {"file_path": "counter.html"}), retitled,
                                                     FINISH])
    assert result.success and result.verdict == "verified" and result.steps == 4 and result.stale_checks == []
    rerun = next(e for e in events if e["type"] == "checks_rerun")
    assert (rerun["at"], rerun["count"], rerun["failed"]) == ("finish", 1, 0)
    assert f"$ ViewPage counter.html expect {READ_COUNT}\n[PASSED]" in rerun["output"]

    broken = ("Write", {"file_path": "counter.html", "content": COUNTER.replace("STEP = 1", "STEP = 0")})
    result, events, _ = run(llm, registry, project, [
        PAGE_CHECK, ("Read", {"file_path": "counter.html"}), broken, FINISH,
        ("finish", {"success": True, "summary": "done; the page is right"})])
    refusal = next(m["content"] for m in reversed(llm.requests[-1]["messages"]) if m["role"] == "tool")
    assert refusal.startswith("Error: finish rejected.") and 'returned "0", expected "2"' in refusal
    assert result.success and result.verdict == "failing"
    assert result.failed_checks == [f"ViewPage counter.html expect {READ_COUNT}"]


@needs_browser
def test_a_page_that_cannot_be_opened_again_stays_unconfirmed(project):
    """The server the author started may be gone at finish: that is not a failure of the page."""
    import functools
    import http.server
    import threading

    (project / "counter.html").write_text(COUNTER, encoding="utf-8")

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(project)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ws = Workspace(project)
    tool = make_view_page_tool(ws, BROWSER)
    args = {"url": f"http://127.0.0.1:{server.server_address[1]}/counter.html", "steps": PAGE_CHECK[1]["steps"]}
    log = CheckLog()
    log.page = lambda again: tool.call(again).text
    try:
        check = log.observe("ViewPage", args, tool.call(args).text, False)
    finally:
        server.shutdown()
        server.server_close()
    assert check.passed and log.verdict() == "verified"
    log.wrote()
    assert log.refresh(ws) == [] and check.passed and log.stale(check)
    assert log.verdict() == "unverified" and log.unconfirmed() == [check]
    log.page = None  # an agent without the tool (FAMILIAR_BROWSER=off since): the same answer
    assert log.refresh(ws) == [] and log.verdict() == "unverified"


def test_no_check_is_unverified_and_no_change_is_not_applicable(llm, registry, project):
    (project / "a.txt").write_text("good\n", encoding="utf-8")
    result, _, _ = run(llm, registry, project, [("Read", {"file_path": "a.txt"}), write("better\n"), FINISH])
    assert result.success and result.verdict == "unverified" and result.failed_checks == []

    answered, _, _ = run(llm, registry, project, [("Read", {"file_path": "a.txt"}), FINISH], task="what does a.txt say?")
    assert answered.verdict == "n/a"

    llm.add_tool_calls([FINISH])
    assert Agent(registry, project, read_only=True).run("review it").verdict == "n/a"


def test_a_check_whose_outcome_a_pipe_hid_is_run_plainly_by_the_program(llm, registry, project, monkeypatch):
    """Measured: `ruff check . || true` and `pytest -q | tail -2; echo ...` left 9 of 10 tasks unverified."""
    checker(project)
    piped = [("Read", {"file_path": "a.txt"}), write("better\n"), ("Bash", {"command": f"{CHECK} 2>&1 | tail -3"}),
             FINISH]
    result, events, _ = run(llm, registry, project, piped)
    assert result.success and result.verdict == "verified" and result.stale_checks == [] and result.steps == 4
    assert runs(project) == 2 and next(e for e in events if e["type"] == "checks_rerun")["at"] == "finish"

    monkeypatch.setenv("FAMILIAR_RULES", "off")  # without the rule the outcome stays unknown, and is named
    result, _, _ = run(llm, registry, project, piped[1:])
    assert result.success and result.verdict == "unverified" and result.stale_checks == [CHECK]
    assert runs(project) == 3


def test_a_tool_that_is_not_installed_is_not_a_failing_check(llm, registry, project):
    """Measured: `python -m ruff check . 2>&1 | tail -5` without ruff ended a task as failing."""
    checker(project)
    missing = f"{PYTHON} -m no_such_linter check ."
    log = CheckLog()
    said = "python.exe: No module named no_such_linter\n[exit code 1]"
    assert log.observe("Bash", {"command": missing}, said, False) is None and log.latest() == []

    result, events, agent = run(llm, registry, project, [
        ("Read", {"file_path": "a.txt"}), write("better\n"), ("Bash", {"command": CHECK}),
        ("Bash", {"command": f"{missing} 2>&1 | tail -5"}), FINISH])  # piped: the outcome is unknown until finish
    assert result.success and result.steps == 5 and result.verdict == "verified"
    assert result.failed_checks == [] and [c.command for c in agent.checks.latest()] == [CHECK]
    assert not any(e["type"] == "rule" for e in events)


def test_a_reply_without_a_tool_call_is_held_to_the_rerun_too(llm, registry, project):
    checker(project)
    for calls in ([("Bash", {"command": CHECK})], [("Read", {"file_path": "a.txt"})], [write("bad\n")]):
        llm.add_tool_calls(calls)
    for text in ("All done.", "All done.", "Done; the check is wrong.", "Done; the check is wrong."):
        llm.add_text(text)
    result = Agent(registry, project, approver=allow).run("t")
    refused = llm.requests[5]["messages"][-1]
    assert refused["role"] == "user" and "called no tool" in refused["content"] and "a.txt is bad" in refused["content"]
    assert result.reason == "implicit_finish" and result.success and result.verdict == "failing"


def test_a_task_that_runs_out_of_steps_still_gets_a_verdict(llm, registry, project):
    checker(project)
    for calls in ([("Bash", {"command": CHECK})], [("Read", {"file_path": "a.txt"})], [write("better\n")]):
        llm.add_tool_calls(calls)
    llm.add_text("Notes: changed a.txt; the check has not been run since. " * 3)
    events = []
    result = Agent(registry, project, on_event=events.append, approver=allow, max_steps=3,
                   step_extension="off").run("t")
    assert result.reason == "max_steps" and not result.success
    assert result.verdict == "unverified" and result.stale_checks == [CHECK] and runs(project) == 1


def test_without_the_rule_nothing_is_run_again_and_the_verdict_says_so(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    checker(project)
    result, events, _ = run(llm, registry, project, [("Bash", {"command": CHECK}), ("Read", {"file_path": "a.txt"}),
                                                     write("bad\n"), FINISH])
    assert result.success and result.steps == 4 and runs(project) == 1  # as before the rule: accepted unchecked
    assert result.verdict == "unverified" and result.stale_checks == [CHECK]


def test_the_review_uses_the_rerun_from_finish_and_the_verdict_is_stored(llm, registry, project, tmp_path):
    checker(project)
    for calls in (("Bash", {"command": CHECK}), ("Read", {"file_path": "a.txt"}), write("better\n"), FINISH,
                  ("finish", {"success": True, "summary": "the check passes"})):  # the last one: the reviewer
        llm.add_tool_calls([calls])
    events = []
    store = Store(tmp_path / "verdict.db")
    try:
        session = ChatSession(registry, project, store=store, review=True, model_commit_messages=False,
                              approver=allow, on_event=events.append)
        result = session.run("improve a.txt")
        record = store.tasks(session.chat_id)[0]
        chat = store.chat(session.chat_id)
    finally:
        store.close()
    assert runs(project) == 2  # the author's, and the program's at finish; not a third time for the reviewer
    assert [e.get("at", "review") for e in events if e["type"] == "checks_rerun"] == ["finish", "review"]
    assert "[PASSED · exit code 0]" in llm.requests[4]["messages"][1]["content"]
    assert result.verdict == record.verdict == chat.last_verdict == "verified" and record.success


def test_old_databases_get_the_verdict_column(tmp_path, project):
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE chats (id TEXT PRIMARY KEY, created REAL NOT NULL, work_dir TEXT NOT NULL, title TEXT NOT NULL DEFAULT '');"
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, created REAL NOT NULL, finished REAL, "
        "task TEXT NOT NULL, result TEXT NOT NULL DEFAULT '', success INTEGER, reason TEXT NOT NULL DEFAULT 'running', "
        "model TEXT NOT NULL DEFAULT '', work_dir TEXT NOT NULL, steps INTEGER NOT NULL DEFAULT 0, "
        "sessions INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0, elapsed REAL NOT NULL DEFAULT 0);"
        "INSERT INTO chats VALUES ('c1', 1, 'x', 't');"
        "INSERT INTO tasks (id, chat_id, created, task, work_dir, success) VALUES ('t1', 'c1', 1, 'old task', 'x', 1);"
    )
    old.commit()
    old.close()
    store = Store(path)
    try:
        assert store.tasks("c1")[0].verdict == "" and store.tasks("c1")[0].success  # an old task: no verdict
        task = store.add_task("c1", "new", "m", project)
        store.finish_task(task, success=True, result="done", reason="finished", verdict="failing")
        assert store.tasks("c1")[1].verdict == "failing" and store.chat("c1").last_verdict == "failing"
    finally:
        store.close()


def test_terminal_reports_work_places_at_task_start(tmp_path):
    out = StringIO()
    render = TerminalRenderer(Console(file=out, width=500, color_system=None))
    for kind, where, commits in [
        ("branch", "la/test", "chat-branch"),
        ("folder", "main", "current-branch"),
        ("folder", str(tmp_path), "current-branch"),
        ("folder", str(tmp_path), "none"),
    ]:
        render({"type": "task_record", "work_place": {"kind": kind, "where": where, "commits": commits}})
    render({"type": "task_record"})
    assert out.getvalue().splitlines() == [
        "Working on branch la/test · changes are committed to it",
        "Working directly on the current branch main · changes are committed to it",
        f"Working directly in the folder {tmp_path} · changes are committed here",
        "Working directly in the folder · nothing is committed this time",
    ]


def test_the_terminal_shows_the_verdict_beside_done():
    out = StringIO()
    render = TerminalRenderer(Console(file=out, width=200, color_system=None))
    base = {"type": "finish", "success": True, "summary": "ok", "reason": "finished", "steps": 1, "total_tokens": 10,
            "elapsed": 1.0}
    render({**base, "verdict": "verified"})
    render({**base, "verdict": "unverified"})
    render({**base, "verdict": "unverified", "stale_checks": ["npm test"]})
    render({**base, "verdict": "failing", "failed_checks": ["npm run build"]})
    render({**base, "verdict": "n/a"})
    render({"type": "checks_rerun", "count": 1, "failed": 0, "output": "...", "at": "finish"})
    text = out.getvalue()
    assert "done · recorded checks pass" in text and "done · not verified" in text and "no check was run on this change" in text
    assert "not run again after the last change: npm test" in text
    assert "reported done · checks failing" in text and "still failing when it finished: npm run build" in text
    assert text.count("✔ done ─") == 1  # n/a keeps the plain title
    assert "again before finishing, on the files as they are now: all passed" in text
