"""Continuing a task that ended unfinished (H18a): the new task is the old one, opened with all it left."""

import pytest
from fastapi.testclient import TestClient
from scripted_server import ScriptedLLM

from familiar.agent import Agent, ChatSession
from familiar.agent.chat import CONTINUED_RESULT, MAX_RESULT_CHARS, continued_chain, format_history, unfinished_result
from familiar.agent.handoff import events_digest
from familiar.agent.loop import Resume
from familiar.cli.main import main
from familiar.server.app import create_app
from familiar.store import Store, TaskRecord

TASK = "build the terrain demo"
# Longer than the 2,000 characters a result gets in the chat history: what is left to do is at the end.
LONG_NOTES = ("Wrote index.html and src/main.js; the build passes. " * 60
              + "REMAINING: the waterfall falls through the terrain, fix the height lookup in carve().")
CORRECTED_NOTES = (LONG_NOTES + "\n\n## Program corrections\n\nWorkspace paths that do not exist:\n"
                   "- `index.html`\n- `src/main.js`")
PLAN = {"steps": [{"step": "scaffold", "status": "completed"}, {"step": "waterfall", "status": "in_progress"}]}
TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "resume.db")
    yield s
    s.close()


def out_of_steps(llm, notes=LONG_NOTES):
    """Script a run that records a plan, takes one more step and hits a step limit of 2."""
    llm.add_tool_calls([("Plan", PLAN)])
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text(notes)


def session(registry, project, store, **kwargs):
    return ChatSession(registry, project, store=store, isolate=False, model_commit_messages=False, **kwargs)


def test_the_step_limit_leaves_its_notes_whole(llm, registry, project):
    out_of_steps(llm)
    result = Agent(registry, project, max_steps=2).run(TASK)
    assert result.reason == "max_steps" and result.notes == CORRECTED_NOTES
    assert result.summary.startswith("Stopped after reaching the step limit (2)")


def test_a_resumed_run_opens_like_a_session_after_a_handoff(llm, registry, project):
    for _ in range(3):  # open plan, then the task's one memory reminder
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    resume = Resume(notes=LONG_NOTES, plan="- [x] scaffold\n- [>] waterfall", steers=["keep it under 200 lines"])
    agent = Agent(registry, project)
    result = agent.run(TASK, resume=resume)
    opening = llm.requests[0]["messages"][1]["content"]
    assert opening.startswith(f"# Task (work on it now)\n\n{TASK}")
    assert "1. keep it under 200 lines" in opening and "# Progress so far (continuation 1)" in opening
    assert "An earlier run of this task ended before the task was finished" in opening
    assert "### Notes from the earlier run" in opening and "fix the height lookup in carve()" in opening
    assert "# Plan so far" in opening and "- [>] waterfall" in opening and "# Continue" in opening
    assert result.success and result.notes == "" and agent.steers == ["keep it under 200 lines"]


def test_continue_runs_the_same_task_from_everything_it_left(llm, registry, project, store):
    out_of_steps(llm)
    first = session(registry, project, store, max_steps=2)
    first.on_event = lambda e: first.steer("keep it under 200 lines") if e["type"] == "tool_call" \
        and e["name"] == "Plan" else None
    assert first.run(TASK).reason == "max_steps"
    stopped = store.tasks(first.chat_id)[0]
    assert {key: stopped.state[key] for key in ("notes", "steers", "files", "checks")} == {
        "notes": CORRECTED_NOTES, "steers": ["keep it under 200 lines"], "files": [], "checks": []}
    assert [step["by"] for step in stopped.state["plan"]] == ["self", ""]
    assert len(stopped.result) > MAX_RESULT_CHARS  # the history alone would cut the end off

    for _ in range(3):  # open plan, then the task's one memory reminder
        llm.add_tool_calls([("finish", {"success": True, "summary": "the waterfall stays on the terrain"})])
    events = []
    second = session(registry, project, store, chat_id=first.chat_id, on_event=events.append)
    result = second.run("ignored: the task is the one being continued", continues=stopped.id)

    assert result.success
    task = store.tasks(first.chat_id)[1]
    assert task.task == TASK and task.continues == stopped.id and task.state == {}
    opening = llm.requests[3]["messages"][1]["content"]
    assert "REMAINING: the waterfall falls through the terrain" in opening  # the end of the notes survived
    assert opening.count("Wrote index.html and src/main.js") == 60  # ...and they are there once, not also as history
    assert CONTINUED_RESULT in opening and "Plan 1 when it stopped" not in opening
    assert "Where the previous run stopped" in opening and "- 2. waterfall" in opening
    assert "1. keep it under 200 lines" in opening
    # The stored plan is the continued run's plan again, numbers included: an update can name its steps.
    assert second.agent.plan == "1. [x] scaffold\n2. [>] waterfall"
    assert any(e["type"] == "notice" and "continuing the earlier task" in e["text"] for e in events)


def test_only_a_task_that_was_cut_short_can_be_continued(llm, registry, project, store):
    with pytest.raises(ValueError, match="no earlier task"):
        ChatSession.continuable(store, None)
    llm.add_tool_calls([("finish", {"success": False, "summary": "the task names a file that does not exist"})])
    chat = session(registry, project, store)
    chat.run("fix nope.py")
    with pytest.raises(ValueError, match="ended by itself"):
        ChatSession.continuable(store, chat.chat_id)
    out_of_steps(llm)
    session(registry, project, store, chat_id=chat.chat_id, max_steps=2).run(TASK)
    first, second = store.tasks(chat.chat_id)
    assert ChatSession.continuable(store, chat.chat_id).id == second.id
    with pytest.raises(ValueError, match="only the chat's last task"):
        ChatSession.continuable(store, chat.chat_id, first.id)


def test_a_stopped_task_leaves_the_record_of_what_it_did(llm, registry, project, store):
    (project / "a.txt").write_text("hello\n", encoding="utf-8")
    llm.add_tool_calls([("Read", {"file_path": "a.txt"})])
    chat = session(registry, project, store)
    chat.on_event = lambda e: chat.agent.stop_event.set() if e["type"] == "tool_result" else None
    assert chat.run("change hello to bye").reason == "stopped"
    notes = store.tasks(chat.chat_id)[0].state["notes"]
    assert "The session was stopped before it wrote notes." in notes and "Read(file_path=a.txt)" in notes
    assert notes.startswith("This is a mechanical record, with no next-step guidance.")

    # Writing a new message instead of continuing: the history has the record, not only "Stopped by the user."
    history = format_history(store.tasks(chat.chat_id))
    assert "Stopped by the user." in history and "Read(file_path=a.txt)" in history


def test_a_crashed_task_is_continued_from_its_events(llm, registry, project, store):
    chat_id = store.new_chat(project)
    task_id = store.add_task(chat_id, TASK, "test", project, mode="code")
    for event in ({"type": "tool_call", "id": "1", "name": "Glob", "args": {"pattern": "*"}},
                  {"type": "tool_result", "id": "1", "name": "Glob", "output": "a.txt", "is_error": False},
                  {"type": "handoff", "source": "model", "notes": "Scaffold done. Next: the waterfall."},
                  {"type": "steer", "text": "use WebGL2", "attachments": []},
                  {"type": "tool_call", "id": "2", "name": "Write", "args": {"file_path": "src/water.js", "content": "x"}},
                  {"type": "tool_result", "id": "2", "name": "Write", "output": "Wrote src/water.js", "is_error": False},
                  {"type": "tool_call", "id": "3", "name": "Bash", "args": {"command": "npm install"}}):
        store.record_event(task_id, event)
    digest = events_digest(store.events(task_id))
    assert digest.startswith("Scaffold done. Next: the waterfall.") and "Glob(" not in digest
    assert "- Write(file_path=src/water.js, content=x) -> Wrote src/water.js" in digest
    assert "- Bash(command=npm install) -> (interrupted: outcome unknown)" in digest
    assert events_digest([]) == ""

    with pytest.raises(ValueError, match="still running"):  # its owner is this very process
        ChatSession.continuable(store, chat_id)
    store._db.execute("UPDATE tasks SET owner = '1:1' WHERE id = ?", (task_id,))  # a process long gone

    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])  # memory reminder
    session(registry, project, store, chat_id=chat_id).run("", continues=task_id)
    opening = llm.requests[0]["messages"][1]["content"]
    assert "Scaffold done. Next: the waterfall." in opening and "npm install" in opening
    assert "1. use WebGL2" in opening and f"# Task (work on it now)\n\n{TASK}" in opening


def record(result: str, notes: str) -> TaskRecord:
    return TaskRecord("t1", "c", 1.0, 1.0, "task", result, False, "max_steps", "m", ".", 1, 1, 10, 1.0,
                      state={"notes": notes})


def test_the_history_keeps_what_is_next_of_an_unfinished_task():
    notes = "## Next\nFix carve() in src/terrain.js.\n\n## Done\n" + "Wrote a file. " * 400
    shown = unfinished_result(record(f"Stopped after reaching the step limit (2). Where it got to:\n\n{notes}", notes),
                              MAX_RESULT_CHARS)
    assert shown.startswith("## Next\nFix carve() in src/terrain.js.") and "Stopped after reaching the step limit" in shown
    assert len(shown) < MAX_RESULT_CHARS + 100

    plain = "Did things. " * 300 + "LEFT: the height lookup."
    shown = unfinished_result(record(plain, plain), MAX_RESULT_CHARS)
    assert shown.startswith("Did things.") and shown.endswith("LEFT: the height lookup.") and "characters omitted" in shown
    assert unfinished_result(record("short", "short"), MAX_RESULT_CHARS) == "short"


def test_the_history_keeps_one_line_of_every_run_the_task_continues():
    """H49. Measured: a task continued five times opened with five generations of notes, all superseded."""
    def run(name, continues=""):
        found = record(f"stopped. ## Next\nnotes of {name}", f"## Next\nnotes of {name}")
        found.id, found.continues = name, continues
        return found

    other, first, second = run("other"), run("first"), run("second", "first")
    assert continued_chain([other, first, second], "second") == {"first", "second"}
    assert continued_chain([other, first, second], "") == set()
    shown = format_history([other, first, second], continued="second")
    assert shown.count(CONTINUED_RESULT) == 2 and "notes of first" not in shown and "notes of second" not in shown
    assert "notes of other" in shown  # another, unfinished task keeps its own


def test_the_page_continues_a_task_over_the_socket(llm, registry, project, tmp_path):
    registry.save()
    store = Store(tmp_path / "ui.db")
    try:
        with TestClient(create_app(TOKEN, store=store, static_dir=None)) as client:
            def run(message):
                with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
                    assert ws.receive_json()["type"] == "hello"
                    ws.send_json({"type": "run", "work_dir": str(project), "isolate": False, **message})
                    seen = []
                    for _ in range(300):
                        seen.append(ws.receive_json())
                        if seen[-1]["type"] in ("task_finished", "error"):
                            return seen
                raise AssertionError("the task did not end")

            out_of_steps(llm)
            first = run({"task": TASK, "max_steps": 2})
            assert first[-1]["reason"] == "max_steps"
            chat_id, task_id = first[-1]["chat_id"], first[-1]["task_id"]
            for _ in range(2):  # the plan it stopped with has an open step: refused once (H2e)
                llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
            second = run({"task": "", "chat_id": chat_id, "continues": task_id})
            assert second[-1]["type"] == "task_finished" and second[-1]["success"]
            assert next(e for e in second if e["type"] == "task_started")["task"] == TASK
            again = run({"task": "", "chat_id": chat_id, "continues": task_id})
            assert again[-1]["type"] == "error" and "only the chat's last task" in again[-1]["message"]
            tasks = client.get(f"/api/chats/{chat_id}", headers=AUTH).json()["tasks"]
            assert tasks[1]["task"] == TASK and tasks[1]["continues"] == task_id
    finally:
        store.close()
    assert "REMAINING: the waterfall falls through the terrain" in llm.requests[3]["messages"][1]["content"]


def test_fam_run_resume(isolated_home, tmp_path, capsys):
    work = tmp_path / "work"
    work.mkdir()
    with ScriptedLLM(lmstudio=True) as server:
        assert main(["init", "--base-url", server.base_url]) == 0
        assert main(["run", "-w", str(work), "--resume"]) == 1  # no chat here yet
        out_of_steps(server)
        assert main(["run", "-w", str(work), "--no-worktree", "--max-steps", "2", TASK]) == 1
        for _ in range(2):  # the plan it stopped with has an open step: refused once (H2e)
            server.add_tool_calls([("finish", {"success": True, "summary": "the waterfall stays on the terrain"})])
        assert main(["run", "-w", str(work), "--no-worktree", "--resume"]) == 0
        opening = server.requests[3]["messages"][1]["content"]
        assert f"# Task (work on it now)\n\n{TASK}" in opening and "REMAINING: the waterfall" in opening
        capsys.readouterr()
        assert main(["run", "-w", str(work), "--resume"]) == 1  # the last task finished
        assert "cannot resume" in capsys.readouterr().out
        assert main(["run", "-w", str(work)]) == 1  # neither a task nor --resume
