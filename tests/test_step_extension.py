"""H18c: real progress buys bounded fresh sessions, with real approvals and stored settings."""

import json
import queue
import threading
import time
from contextlib import closing
from io import StringIO
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from familiar.agent import Agent, ChatSession
from familiar.agent import loop
from familiar.agent.checks import CheckLog
from familiar.audit import collect, summarize
from familiar.cli.console_input import ConsoleInput
from familiar.cli.main import main
from familiar.server import create_app
from familiar.server.runner import Approvals, RunRequest
from familiar.store import Store
from familiar.tools.workspace import Workspace
from tests.test_plan_rules import PYTHON
from tests.test_workspace_ui import BROWSER, browser_page, ui_server, wait_setting

NOTES = ("## Done\nThe files listed in the program record were written.\n"
         "## Next\nContinue the remaining work, preserving these files and checking the result.\n")
FINISH = ("finish", {"success": False, "summary": "stopped deliberately after the extension"})
READ = ("Glob", {"pattern": "*.txt"})


def write(n):
    return "Write", {"file_path": f"file-{n}.txt", "content": f"value {n}\n"}


def look(n):
    return "Glob", {"pattern": f"file-{n}*.txt"}


def add_steps(llm, count=6):
    for n in range(count):
        llm.add_tool_calls([write(n)])


def execute(registry, project, **options):
    events = []
    with closing(Agent(registry, project, max_steps=6, on_event=events.append,
                       approver=lambda *_args, **_kwargs: True, **options)) as agent:
        result = agent.run("write the remaining files")
    return result, events


def extensions(events):
    return [e for e in events if e["type"] == "rule" and e["rule"] == "step-extension"]


def test_auto_uses_half_increments_fresh_context_and_a_hard_cap(llm, registry, project):
    for n in range(18):
        llm.add_tool_calls([write(n)])
        if n + 1 in (6, 9, 12, 15, 18):
            llm.add_text(NOTES)
    result, events = execute(registry, project, max_sessions=1)
    assert (result.reason, result.steps, result.sessions) == ("max_steps", 18, 5)
    assert [e["detail"].split(";")[0] for e in extensions(events)] == [
        f"Step limit extended to {n}" for n in (9, 12, 15, 18)]
    assert next(e for e in events if e["type"] == "task_start")["max_steps_hard"] == 18
    assert len(list(project.glob("file-*.txt"))) == 18
    openings = [r["messages"][1]["content"] for r in llm.requests if len(r["messages"]) == 2]
    assert len(openings) == 5
    assert all("## Done\nThe files listed in the program record were written." in text
               and "## Next\nContinue the remaining work, preserving these files and checking the result." in text
               for text in openings[1:])
    assert all(e["clean"] is False for e in events if e["type"] == "handoff")
    assert any("The step limit was extended" in str(r["messages"][-1]) for r in llm.requests)
    assert "No visible progress" not in result.summary


def test_off_stops_with_notes_at_the_original_limit(llm, registry, project):
    add_steps(llm)
    llm.add_text(NOTES)
    result, events = execute(registry, project, step_extension="off")
    assert (result.reason, result.steps, result.sessions) == ("max_steps", 6, 1)
    assert result.notes == NOTES.strip() + (
        "\n\n## Program corrections\n\nChanged files not mentioned in the notes (coverage only):\n"
        + "\n".join(f"- `file-{n}.txt`" for n in range(6)))
    assert not extensions(events)
    assert events[-1]["progress"] == "6 files changed"


def test_no_progress_reports_current_step_and_last_failed_check(llm, registry, project):
    command = f'{PYTHON} -c "raise SystemExit(1)"'
    llm.add_tool_calls([("Plan", {"steps": [{"step": "make the check pass", "status": "in_progress",
                                            "check": command}]})])
    llm.add_tool_calls([("Bash", {"command": command})])
    for n in range(4):
        llm.add_tool_calls([look(n)])  # reach the limit without stall's identical-call signal
    llm.add_text(NOTES)
    result, events = execute(registry, project)
    assert result.reason == "max_steps" and not extensions(events)
    assert f"No visible progress in the last {result.steps} steps" in result.summary  # never more than it took
    assert "Current plan step 1: make the check pass" in result.summary
    assert command in result.summary and "exit code 1" in result.summary
    assert events[-1]["progress"] == ""


def test_old_writes_and_repeated_writes_are_not_recent_progress(llm, registry, project, monkeypatch):
    monkeypatch.setattr(loop, "PROGRESS_WINDOW", 3)
    llm.add_tool_calls([write(1)])
    for n in range(4):
        llm.add_tool_calls([look(n)])
    llm.add_tool_calls([write(1)])
    llm.add_text(NOTES)
    result, events = execute(registry, project)
    assert result.steps == 6 and not extensions(events)
    assert "No visible progress in the last 3 steps" in result.summary


def test_program_verified_plan_is_progress_without_a_recent_write(llm, registry, project, monkeypatch):
    monkeypatch.setattr(loop, "PROGRESS_WINDOW", 2)
    command = f'{PYTHON} -c "assert 2 + 2 == 4"'
    llm.add_tool_calls([("Plan", {"steps": [{"step": "prove it", "status": "pending", "check": command}]})])
    llm.add_tool_calls([write(1)])
    for _ in range(3):
        llm.add_tool_calls([READ])
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_text(NOTES)
    llm.add_tool_calls([FINISH])
    result, events = execute(registry, project)
    assert result.sessions == 2
    assert extensions(events)[0]["detail"] == "Step limit extended to 9; plan 1/1 verified"


def test_recovery_counts_even_when_another_check_fails_in_the_same_step(llm, registry, project, monkeypatch):
    monkeypatch.setattr(loop, "PROGRESS_WINDOW", 2)
    (project / "state.txt").write_text("1", encoding="utf-8")
    (project / "check.py").write_text("from pathlib import Path\nraise SystemExit(int(Path('state.txt').read_text()))\n",
                                     encoding="utf-8")
    command = f"{PYTHON} check.py"
    llm.add_tool_calls([("RunTests", {"command": command})])
    llm.add_tool_calls([("Read", {"file_path": "state.txt"})])
    llm.add_tool_calls([("Edit", {"file_path": "state.txt", "old_string": "1", "new_string": "0"})])
    for _ in range(2):
        llm.add_tool_calls([READ])
    llm.add_tool_calls([("RunTests", {"command": command}),
                        ("RunTests", {"command": f'{PYTHON} -c "raise SystemExit(1)"'})])
    llm.add_text(NOTES)
    llm.add_tool_calls([FINISH])
    result, events = execute(registry, project)
    assert result.sessions == 2
    assert extensions(events)[0]["detail"] == "Step limit extended to 9; checks now pass after failing"


def test_program_rerun_records_a_recovery_on_the_current_step(project):
    path = project / "check.py"
    path.write_text("raise SystemExit(1)\n", encoding="utf-8")
    log = CheckLog()
    log.observe("RunTests", {"command": f"{PYTHON} check.py"}, "[tests FAILED · exit code 1]", False, step=1)
    path.write_text("raise SystemExit(0)\n", encoding="utf-8")
    log.wrote("check.py")
    assert len(log.refresh(Workspace(project), step=6)) == 1
    assert log.last_recovery_step == 6 and not log.unresolved()


def test_verified_progress_survives_a_later_plan_replacement(llm, registry, project, monkeypatch):
    monkeypatch.setattr(loop, "PROGRESS_WINDOW", 2)
    command = f'{PYTHON} -c "assert 2 + 2 == 4"'
    llm.add_tool_calls([("Plan", {"steps": [{"step": "prove it", "status": "pending", "check": command}]})])
    llm.add_tool_calls([write(1)])
    for _ in range(2):
        llm.add_tool_calls([READ])
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("Plan", {"steps": [{"step": "remaining work", "status": "pending"}]})])
    llm.add_text(NOTES)
    llm.add_tool_calls([FINISH])
    result, events = execute(registry, project)
    assert result.sessions == 2
    assert extensions(events)[0]["detail"] == "Step limit extended to 9; 1 plan steps verified recently"


@pytest.mark.parametrize("answer,setting,extended", [(True, "off", True), (False, "auto", False),
                                                   (None, "auto", True), (None, "off", False)])
def test_attended_answer_or_timeout(llm, registry, project, monkeypatch, answer, setting, extended):
    from familiar.server import runner

    monkeypatch.setattr(runner, "EXTEND_TIMEOUT", 0.03)
    asked = queue.Queue()
    published = []

    def publish(event):
        published.append(event)
        if event["type"] == "approval_request":
            asked.put(event)

    approvals = Approvals(publish)
    replies = []
    if answer is not None:
        def reply():
            request = asked.get(timeout=5)
            replies.append(approvals.answer(request["id"], answer))
        worker = threading.Thread(target=reply)
        worker.start()
    add_steps(llm)
    llm.add_text(NOTES)
    if extended:
        llm.add_tool_calls([FINISH])
    result, events = execute(registry, project, step_extension=setting, extension_approver=approvals.ask)
    if answer is not None:
        worker.join(5)
        assert replies == [True]
    assert (result.sessions == 2) == extended
    request = next(e for e in published if e["type"] == "approval_request")
    assert request["kind"] == "extend" and request["command"] == "Used 6 steps; 6 files changed. Allow 3 more?"
    assert "expires_at" in request
    assert published[-1]["allowed"] is answer
    assert [e["action"] for e in extensions(events)] == (["forced"] if extended else ["refused"] if answer is False else [])


def test_extensions_ask_every_time_and_paid_web_is_still_once():
    requests = queue.Queue()
    approvals = Approvals(lambda event: requests.put(event) if event["type"] == "approval_request" else None)
    results = []

    def work():
        for kind in ("extend", "extend", "paid_web", "paid_web"):
            results.append(approvals.ask("question", "reason", kind))

    worker = threading.Thread(target=work)
    worker.start()
    for kind in ("extend", "extend", "paid_web"):
        event = requests.get(timeout=5)
        assert event["kind"] == kind
        assert approvals.answer(event["id"], True)
    worker.join(5)
    assert results == [True] * 4 and requests.empty()


@pytest.mark.parametrize("feature", [True, False])
def test_passive_handoffs_still_spend_the_session_allowance(llm, registry, project, monkeypatch, feature):
    if not feature:
        monkeypatch.setenv("FAMILIAR_RULES", "off")
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([READ], prompt_tokens=100)
    llm.add_tool_calls([READ], prompt_tokens=800)
    llm.add_text(NOTES)
    result, _ = execute(registry, project, max_sessions=1)
    assert (result.reason, result.steps, result.sessions) == ("sessions_exhausted", 2, 1)


@pytest.mark.parametrize("feature", [True, False])
def test_requested_handoff_only_spends_the_old_allowance_when_feature_is_off(llm, registry, project, monkeypatch, feature):
    if not feature:
        monkeypatch.setenv("FAMILIAR_RULES", "off")
    llm.add_tool_calls([READ])
    llm.add_text(NOTES)
    llm.add_tool_calls([FINISH])
    with closing(Agent(registry, project, max_steps=6, max_sessions=1)) as agent:
        agent.request_handoff()
        result = agent.run("continue in a fresh session")
    assert result.reason == ("finished" if feature else "sessions_exhausted")
    assert result.sessions == (2 if feature else 1)


def test_requested_handoff_at_the_limit_is_satisfied_by_the_extension(llm, registry, project):
    add_steps(llm)
    llm.add_text(NOTES)
    llm.add_tool_calls([READ])
    llm.add_tool_calls([FINISH])
    events = []
    with closing(Agent(registry, project, max_steps=6, max_sessions=1)) as agent:
        def observe(event):
            events.append(event)
            if event["type"] == "step_start" and event["step"] == 6:
                agent.request_handoff()
        agent.on_event = observe
        result = agent.run("write files")
    assert result.reason == "finished" and result.sessions == 2 and result.steps == 8
    assert len([e for e in events if e["type"] == "handoff"]) == 1


@pytest.mark.parametrize("setting", ["off", "plan-checks"])
def test_feature_off_keeps_the_old_limit_events_and_summary(llm, registry, project, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    add_steps(llm)
    llm.add_text(NOTES)
    result, events = execute(registry, project)
    assert result.summary == f"Stopped after reaching the step limit (6). Where it got to:\n\n{NOTES.strip()}"
    assert result.sessions == 1 and not extensions(events)
    assert "max_steps_hard" not in next(e for e in events if e["type"] == "task_start")
    assert "progress" not in events[-1]


@pytest.mark.parametrize("setting,steps", [("off", 6), ("auto", 7)])
def test_cli_reads_saved_setting_unattended(llm, registry, project, setting, steps):
    registry.save()
    with closing(Store()) as store:
        store.save_settings({"step_extension": setting})
    add_steps(llm)
    llm.add_text(NOTES)
    if setting == "auto":
        llm.add_tool_calls([FINISH])
    main(["run", "-w", str(project), "--max-steps", "6", "--no-subtasks", "--plain-commits", "do it"])
    with closing(Store()) as store:
        record = store.tasks(store.latest_chat(project))[-1]
        assert record.steps == steps


@pytest.mark.parametrize("setting", ["off", "auto"])
def test_web_run_request_reaches_agent_and_unanswered_uses_setting(llm, registry, project, tmp_path, monkeypatch, setting):
    from familiar.server import runner
    from tests.test_server import wait_for

    monkeypatch.setattr(runner, "EXTEND_TIMEOUT", 0.03)
    registry.save()
    add_steps(llm)
    llm.add_text(NOTES)
    if setting == "auto":
        llm.add_tool_calls([FINISH])
    with closing(Store(tmp_path / "web.db")) as store, TestClient(create_app("token", store=store, static_dir=None)) as client:
        with client.websocket_connect("/ws?token=token") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(project), "task": "do it", "max_steps": 6,
                          "subtasks": False, "plain_commits": True, "step_extension": setting})
            _, events = wait_for(ws, "task_finished")
        finish = next(e for e in events if e["type"] == "finish")
        assert finish["steps"] == (7 if setting == "auto" else 6)
        assert any(e["type"] == "approval_request" and e["kind"] == "extend" for e in events)


@pytest.mark.parametrize("setting,steps", [("off", 6), ("auto", 7)])
def test_peer_reads_saved_setting_without_asking(llm, registry, project, tmp_path, world, setting, steps):
    from tests.test_peer import DESKTOP, H, acting_app, wait_idle

    with closing(Store(tmp_path / "peer.db")) as store:
        store.save_settings({"step_extension": setting, "max_steps": 6})
        app, runner = acting_app(store, registry, project)
        add_steps(llm)
        llm.add_text(NOTES)
        if setting == "auto":
            llm.add_tool_calls([FINISH])
        with TestClient(app, client=(DESKTOP, 50000)) as client:
            response = client.post("/peer/run", headers=H, json={"task": "do it", "folder": str(project)})
            assert response.status_code == 200
            wait_idle(runner)
        record = store.tasks(response.json()["chat_id"])[-1]
        assert record.steps == steps
        assert not any(e["type"] == "approval_request" for e in store.events(record.id))


def test_settings_are_normalized_at_the_request_boundary():
    assert RunRequest(".", "t").step_extension == "auto"
    assert RunRequest(".", "t", step_extension="invalid").step_extension == "auto"
    assert RunRequest(".", "t", step_extension="off").step_extension == "off"


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
@pytest.mark.parametrize("width,allow", [(1280, True), (390, False)])
def test_shipped_ui_setting_extension_buttons_countdown_and_reload(llm, registry, project, tmp_path, width, allow):
    from websockets.sync.client import connect
    from tests.test_approval_ui import wait_for

    registry.save()
    with closing(Store()) as store:
        store.open_folder(project)
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": "zh-Hans"})
    llm.add_tool_calls([write(1)])
    llm.add_text(NOTES)
    if allow:
        llm.add_tool_calls([FINISH])
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False})
        page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
        page.wait("!!document.querySelector('[aria-label=有进展时自动延长任务]')")
        page.click("[aria-label=有进展时自动延长任务]")
        wait_setting(url, "step_extension", "off")
        page.click("[aria-label=有进展时自动延长任务]")
        wait_setting(url, "step_extension", None)
        page.click(".settings-dialog [aria-label=关闭]")
        parts = urlsplit(url)
        token = parts.fragment.removeprefix("token=")
        with connect(f"ws://{parts.netloc}/ws?token={token}", max_size=None) as ws:
            ws.recv()
            ws.send(json.dumps({"type": "run", "work_dir": str(project), "task": "do it",
                                "max_steps": 1, "subtasks": False, "plain_commits": True}))
            request = wait_for(ws, "approval_request")
            assert request["kind"] == "extend"
            page.wait("!!document.querySelector('.modal.approval')")
            page.wait("document.querySelector('.approval').innerText.includes('剩余回答时间')")
            assert page.js("[...document.querySelectorAll('.approval button')].map(b=>b.innerText)") == ["不用了", "允许"]
            assert page.js("document.querySelector('.approval').innerText.includes('1 file changed')")
            before = page.js("document.querySelector('.approval').innerText")
            time.sleep(1.1)
            assert page.js("document.querySelector('.approval').innerText") != before
            page.cdp.call("Page.reload")
            page.wait("document.querySelector('.approval')?.innerText.includes('剩余回答时间')")
            page.js("document.fonts.ready")
            assert page.js("[...document.querySelectorAll('.approval button')].every(b => {const r=b.getBoundingClientRect(); "
                           "return r.top >= 0 && r.bottom <= innerHeight && r.right <= innerWidth;})")
            page.click(".approval .primary" if allow else ".approval .danger")
            wait_for(ws, "task_finished")
            page.wait("!document.querySelector('.modal.approval')")


def test_console_extension_times_out_and_is_not_cached(monkeypatch):
    from familiar.cli import console_input

    monkeypatch.setattr(console_input, "EXTEND_TIMEOUT", 0.01)
    console = Console(file=StringIO())
    terminal = ConsoleInput(console, lambda text: None)
    assert terminal.confirm("Allow 3 more?", "new files", "extend") is None
    assert terminal.confirm("Allow 3 more?", "new files", "extend") is None
    assert console.file.getvalue().count("Allow 3 more?") == 2
    assert terminal._answers is None


def test_audit_counts_extensions_and_both_kinds_of_limit_endings(llm, registry, project, tmp_path):
    with closing(Store(tmp_path / "audit.db")) as store:
        for index, setting in enumerate(("auto", "off", "auto")):
            root = project / str(index)
            root.mkdir()
            if index < 2:
                add_steps(llm)
            else:
                for n in range(6):
                    llm.add_tool_calls([look(n)])
            llm.add_text(NOTES)
            if index == 0:
                llm.add_tool_calls([FINISH])
            chat = ChatSession(registry, root, store=store, max_steps=6, step_extension=setting,
                               subtasks=False, isolate=False, model_commit_messages=False)
            chat.run("do it")
        summary = summarize(collect(store))
    assert summary["step_extensions"] == 1
    assert summary["max_steps_progress"] == {"with_progress": 1, "without_progress": 1}


def test_the_wrap_up_marks_wait_for_the_hard_cap_while_the_limit_would_move(llm, registry, project):
    """Measured in the UI: "3 steps left of 8: wrap up" came three steps before the limit moved to 12."""
    for n in range(24):
        llm.add_tool_calls([write(n)])
        if n + 1 in (8, 12, 16, 20, 24):
            llm.add_text(NOTES)
    events = []
    with closing(Agent(registry, project, max_steps=8, on_event=events.append,
                       approver=lambda *_args, **_kwargs: True)) as agent:
        result = agent.run("write the remaining files")
    assert (result.reason, result.steps) == ("max_steps", 24)
    marks = [e["detail"] for e in events if e["type"] == "rule" and e["rule"] == "step-reserve"]
    assert marks and all("of 24" in mark for mark in marks)  # only before the hard cap
