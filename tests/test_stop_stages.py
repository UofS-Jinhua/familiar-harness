"""H17b: a stop is requested, the work halts, the task's record is saved -- three stages, each said once."""

import _thread
import subprocess
import threading
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from familiar.agent import ChatSession
from familiar.agent.handoff import interrupted_operation
from familiar.cli.main import main
from familiar.server import create_app
from familiar.store import Store
from tests.test_peer import DESKTOP, H, acting_app, wait_idle
from tests.test_server import TOKEN, wait_for
from tests.test_workspace_ui import BROWSER, browser_page, ui_server

SLOW = ("Bash", {"command": "sleep 20"})
NOTES = "## Done\nNothing yet.\n## Next\nKeep going.\n"


def stages(events):
    return [e for e in events if e["type"] == "stop"]


def wait_until(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.05)


def calls(store, task_id):
    return [e for e in store.events(task_id) if e["type"] == "tool_call"]


def assert_stopped_in(events, name):
    """The three stages in order, the killed call named, its result after the request, the task continuable."""
    stops = stages(events)
    assert [e["stage"] for e in stops] == ["requested", "halted", "saved"]
    call = next(e for e in events if e["type"] == "tool_call" and e["name"] == name)
    assert stops[1]["interrupted"] == {"id": call["id"], "name": name}
    assert stops[2]["continuable"] is True
    order = [e["type"] if e["type"] != "stop" else e["stage"] for e in events]
    result = next(i for i, e in enumerate(events) if e["type"] == "tool_result" and e["id"] == call["id"])
    assert order.index("requested") < result < order.index("halted") < order.index("saved")
    return call


def test_a_stop_during_a_slow_command_says_its_stages_once_and_stores_them(llm, registry, project, tmp_path):
    registry.save()
    llm.add_tool_calls([SLOW])
    with closing(Store(tmp_path / "ui.db")) as store, TestClient(create_app(TOKEN, store=store, static_dir=None)) as client:
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(project), "task": "wait", "subtasks": False,
                          "plain_commits": True})
            wait_for(ws, "tool_call")
            ws.send_json({"type": "stop"})
            ws.send_json({"type": "stop"})  # a second click asks for nothing more
            finished, seen = wait_for(ws, "task_finished")
        assert finished["reason"] == "stopped"
        record = store.tasks(finished["chat_id"])[-1]
        events = store.events(record.id)
        # What the page saw is what was stored, with the ids the server adds to every event it sends.
        assert [{**e, "chat_id": record.chat_id, "task_id": record.id} for e in stages(events)] == stages(seen)
        assert_stopped_in(events, "Bash")
        result = next(e for e in events if e["type"] == "tool_result")
        assert "[stopped by the user]" in result["output"] and result["elapsed"] < 15
        assert record.finished is not None and ChatSession.continuable(store, record.chat_id, record.id) == record
        # A Continue's opening names the same call: the command the stop killed, whose effect is unknown.
        assert interrupted_operation(events) == "`Bash command=sleep 20` was interrupted; check its effect before going on"


def test_another_device_stopping_the_task_gives_the_same_three_stages(world, llm, registry, project, tmp_path):
    with closing(Store(tmp_path / "peer.db")) as store:
        app, runner = acting_app(store, registry, project)
        llm.add_tool_calls([SLOW])
        with TestClient(app, client=(DESKTOP, 50000)) as desktop:
            chat_id = desktop.post("/peer/run", headers=H, json={"task": "wait", "folder": str(project)}).json()["chat_id"]
            wait_until(lambda: store.tasks(chat_id) and calls(store, store.tasks(chat_id)[0].id))
            assert desktop.post("/peer/stop", headers=H, json={"chat_id": chat_id}).json() == {"ok": True}
            wait_idle(runner)
        events = store.events(store.tasks(chat_id)[0].id)
    assert {"type": "notice", "text": "desktop stopped this task from another device"} in events
    assert_stopped_in(events, "Bash")


def session(registry, project, store, **options):
    return ChatSession(registry, project, store=store, isolate=False, subtasks=False, model_commit_messages=False,
                       stop_event=threading.Event(), **options)


def stop_when_the_command_runs(chat, store):
    def watch():
        wait_until(lambda: chat.task_id is not None and calls(store, chat.task_id))
        chat.request_stop()

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


class Crash(BaseException):
    """What an agent's own failure looks like from ChatSession: anything raised out of Agent.run."""


def test_a_crash_after_the_stop_request_still_halts_and_saves(llm, registry, project, tmp_path):
    llm.add_tool_calls([SLOW])
    seen = []

    def sink(event):
        seen.append(event)
        if event["type"] == "tool_result":
            raise Crash  # the agent's event sink lets a BaseException through: the run ends here

    with closing(Store(tmp_path / "crash.db")) as store:
        chat = session(registry, project, store, on_event=sink)
        watcher = stop_when_the_command_runs(chat, store)
        with pytest.raises(Crash):
            chat.run("wait")
        watcher.join()
        record = store.tasks(chat.chat_id)[-1]
        assert record.reason == "interrupted"
        assert_stopped_in(store.events(record.id), "Bash")
        assert stages(seen) == stages(store.events(record.id))


def test_a_stop_before_the_task_has_an_id_is_recorded_once_it_has_one(llm, registry, project, tmp_path):
    with closing(Store(tmp_path / "early.db")) as store:
        chat = session(registry, project, store)
        chat.request_stop()
        chat.request_stop()
        result = chat.run("never starts")
        events = store.events(chat.task_id)
    assert result.reason == "stopped" and llm.requests == []
    stops = stages(events)
    assert [e["stage"] for e in stops] == ["requested", "halted", "saved"]
    assert stops[1]["interrupted"] is None
    assert events.index(stops[0]) > next(i for i, e in enumerate(events) if e["type"] == "task_record")


@pytest.mark.parametrize("ending", ["finished", "error", "max_steps"])
def test_endings_nobody_asked_for_have_no_stop_events(llm, registry, project, tmp_path, ending):
    if ending == "finished":
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    elif ending == "error":
        llm.add_error(400, "the request was refused")
    else:
        llm.add_tool_calls([("Glob", {"pattern": "*"})])
        llm.add_text(NOTES)
    with closing(Store(tmp_path / "ends.db")) as store:
        chat = session(registry, project, store, max_steps=1, step_extension="off")
        result = chat.run("do it")
        assert result.reason == ending
        assert stages(store.events(chat.task_id)) == []


def test_fam_run_prints_the_three_stages_on_ctrl_c(llm, registry, project, capsys):
    registry.save()
    llm.add_tool_calls([SLOW])

    def press_ctrl_c():
        with closing(Store()) as store:
            wait_until(lambda: (chat := store.latest_chat(project)) and store.tasks(chat)
                       and calls(store, store.tasks(chat)[-1].id))
        _thread.interrupt_main()  # what the console's Ctrl+C does: KeyboardInterrupt in the main thread

    presser = threading.Thread(target=press_ctrl_c, daemon=True)
    presser.start()
    assert main(["run", "-w", str(project), "--no-worktree", "--no-subtasks", "--plain-commits", "--yes", "wait"]) == 1
    presser.join()
    lines = [line.strip() for line in capsys.readouterr().out.splitlines()]
    stopping = lines.index("stopping… press Ctrl+C again to quit immediately")
    stopped = lines.index("stopped · Bash was interrupted: check its effect before going on")
    saved = lines.index("saved · continue it with: fam run --resume")
    assert stopping < stopped < saved
    with closing(Store()) as store:
        record = store.tasks(store.latest_chat(project))[-1]
        assert_stopped_in(store.events(record.id), "Bash")


def open_chat(page):
    row = "[...document.querySelectorAll('.chat-row')].find(r => r.innerText.includes('Stop stages UI'))"
    page.wait(f"!!{row}")
    page.js(f"{row}.click()")


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
def test_shipped_ui_shows_stopping_saving_saved_and_the_interrupted_call(llm, registry, project, tmp_path):
    registry.models["test"].context_length = 32768  # room for a sub-agent next to the task
    registry.save()
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"), ("config", "user.name", "T")):
        git(project, *args)
    (project / "README.md").write_text("stop test\n", encoding="utf-8")
    git(project, "add", ".")
    git(project, "commit", "-q", "-m", "start")
    with closing(Store()) as store:
        store.open_folder(project)
        chat = store.new_chat(project, "Stop stages UI")
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": "zh-Hans"})
    # The main agent writes a file and hands work to a sub-agent whose model is slow to answer: the stop waits
    # for it. Then the commit message is slow too, so the task is seen halted while its record is written.
    answered, committed = threading.Event(), threading.Event()
    llm.add_tool_calls([("Write", {"file_path": "a.txt", "content": "a\n"}),
                        ("Task", {"instructions": "write b.txt", "read_only": False})])
    llm.add_text("never read: the stop cancels this reply", hold=answered)
    llm.add_text("Add a.txt", hold=committed)
    stop_button = "document.querySelector('.composer-actions button.danger')"
    status = "!!document.querySelector('.statusbar')?.innerText.includes('已停止 · 正在保存…')"
    interrupted = ("[...document.querySelectorAll('.tool-verdict.warn')].some(v => v.innerText === '已中断 · 效果未知' "
                   "&& v.title.includes('继续之前先确认它的效果') && v.closest('.tool-card').innerText.includes('Task'))")
    saved = ("[...document.querySelectorAll('.main .finish')].some(f => f.innerText.includes('已停止并保存'))"
             " && [...document.querySelectorAll('.retry-row button')].some(b => b.innerText.includes('继续'))")
    try:
        with ui_server(tmp_path) as url, browser_page(url) as page:
            open_chat(page)
            page.js("document.querySelector('.composer textarea').focus()")
            page.cdp.call("Input.insertText", {"text": "write two files"})
            page.click(".composer-actions button.primary")
            wait_until(lambda: len(llm.requests) >= 2)  # the sub-agent is waiting for its model
            page.click(".composer-actions button.danger")
            page.wait(f"{stop_button}?.disabled && {stop_button}.innerText.includes('正在停止…')")
            with closing(Store()) as store:
                wait_until(lambda: [e["stage"] for e in stages(store.events(store.tasks(chat)[-1].id))] == ["requested"])
            page.cdp.call("Page.reload")  # the request is read back from the running task's events
            open_chat(page)
            page.wait(f"{stop_button}?.disabled && {stop_button}.innerText.includes('正在停止…')")
            page.shot("stop-requested")
            answered.set()
            page.wait(f"{status} && !{stop_button} && {interrupted}")
            page.shot("stop-halted")
            page.cdp.call("Page.reload")  # halted, read back too
            open_chat(page)
            page.wait(f"{status} && {interrupted}")
            committed.set()
            page.wait(f"{saved} && {interrupted} && !document.querySelector('.statusbar').innerText.includes('正在保存')")
            page.shot("stop-saved")
            page.cdp.call("Page.reload")
            open_chat(page)
            page.wait(f"{saved} && {interrupted}")
    finally:
        answered.set()
        committed.set()
    with closing(Store()) as store:
        record = store.tasks(chat)[-1]
        call = assert_stopped_in(store.events(record.id), "Task")
        assert call["args"]["instructions"] == "write b.txt"
