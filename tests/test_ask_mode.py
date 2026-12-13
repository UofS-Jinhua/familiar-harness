"""Ask mode (agent/chat.py): a Code agent with read-only tools answers a question and changes nothing.

Follow-ups in Code mode (FOLLOW_UP_INTENT) still built a doubt or a wish in about one run in eight, and a discussion
question there could spend minutes on probe scripts and test pages. Ask takes the tools that change things away
instead of asking for restraint; a Code task after it reads its answer from the chat's history.
"""

import pytest

from familiar.agent import ChatSession
from familiar.agent.prompts import ASK_MODE, FOLLOW_UP_INTENT
from familiar.store import Store

CHANGERS = {"Write", "Edit", "Bash", "Plan", "RunTests"}  # tests can write caches


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "chat.db")
    yield s
    s.close()


def names(request):
    return {t["function"]["name"] for t in request["tools"]}


def finish(summary):
    return [("finish", {"success": True, "summary": summary})]


def test_an_ask_task_reads_is_told_why_and_changes_nothing(llm, registry, project, store):
    events = []
    chat = ChatSession(registry, project, store=store, mode="ask", isolate=False, subtasks=False, review=True,
                       on_event=events.append)
    llm.add_tool_calls([("Write", {"file_path": "notes.md", "content": "a change nobody asked for"})])
    llm.add_tool_calls(finish("the roof is built in roofs.js"))
    assert chat.run("how is the roof built?").success
    first = llm.requests[0]
    assert {"Read", "Grep", "Glob"} <= names(first) and not names(first) & CHANGERS
    assert ASK_MODE in first["messages"][1]["content"] and FOLLOW_UP_INTENT not in first["messages"][1]["content"]
    assert not (project / "notes.md").exists()
    assert [t.mode for t in store.tasks(chat.chat_id)] == ["ask"]
    start = next(e for e in events if e["type"] == "task_start")
    assert start["mode"] == "ask"
    assert not any(e["type"] == "review" for e in events)
    assert chat.snapshot is None  # nothing changes, so there is nothing to compare with


def test_an_ask_answer_written_as_text_ends_the_task_without_being_written_again(llm, registry, project, store):
    """Measured: 11 of 14 Ask tasks wrote the answer as text, were nudged to call finish and wrote it again."""
    chat = ChatSession(registry, project, store=store, mode="ask", isolate=False, subtasks=False)
    llm.add_text("The roof curves because roofs.js raises each eave row by a power of its distance.")
    result = chat.run("how is the roof built?")
    assert result.success and result.summary.startswith("The roof curves because roofs.js")
    assert len(llm.requests) == 1


def test_a_code_task_after_an_ask_task_reads_its_answer_and_can_change_files(llm, registry, project, store):
    ask = ChatSession(registry, project, store=store, mode="ask", isolate=False, subtasks=False)
    llm.add_tool_calls(finish("Yes: lowering the pagoda two tiers is two lines in config.js."))
    ask.run("is the pagoda too tall?")
    code = ChatSession(registry, project, store=store, chat_id=ask.chat_id, mode="code", isolate=False,
                       subtasks=False)
    llm.add_tool_calls([("Write", {"file_path": "config.js", "content": "export const TIERS = 7;\n"})])
    llm.add_tool_calls(finish("lowered the pagoda"))
    assert code.run("go ahead").success
    second = llm.requests[-2]
    text = second["messages"][1]["content"]
    assert "two lines in config.js" in text and FOLLOW_UP_INTENT in text and ASK_MODE not in text
    assert {"Write", "Edit", "Bash"} <= names(second)
    assert (project / "config.js").read_text(encoding="utf-8") == "export const TIERS = 7;\n"
    assert [t.mode for t in store.tasks(ask.chat_id)] == ["ask", "code"]


def test_an_ask_task_does_not_delegate_even_with_sub_agents_on(llm, registry, project, store):
    """Measured: 3 of the 4 Ask runs that delegated hit the step cap (one sub-agent re-read every file and ran the
    project's code in the browser 10 times); all 20 that did not delegate answered."""
    chat = ChatSession(registry, project, store=store, mode="ask", isolate=False, subtasks=True)
    llm.add_tool_calls([("Task", {"instructions": "look through the project", "read_only": True})])
    llm.add_tool_calls(finish("it has a README"))
    assert chat.run("what is in this project?").success
    assert "Task" not in names(llm.requests[0])
    assert len(llm.requests) == 2  # the Task call was refused, no sub-agent ran
