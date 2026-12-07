"""H9e: scoped retrieval through real SQLite and scripted HTTP model requests."""

from contextlib import closing
from datetime import datetime
import json

from fastapi.testclient import TestClient
import pytest

from familiar.agent import ChatSession
from familiar.agent.other_sessions import BOUNDARY, SEARCH_BOUNDARY, other_sessions
from familiar.config import chat_dir
from familiar.server.app import create_app
from familiar.server.runner import RunRequest
from familiar.store import Store

FINISH = ("finish", {"success": True, "summary": "done"})


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "history.db")) as db:
        yield db


def seed(store, root, title, *, result="earlier result", reason="finished", verdict=""):
    chat = store.new_chat(root, title)
    task = store.add_task(chat, "parser decision\nprivate second line", "test", root,
                          mode="chat" if root == chat_dir() else "code")
    store.finish_task(task, success=True, result=result, reason=reason, verdict=verdict)
    return chat, task


def names(request):
    return {tool["function"]["name"] for tool in request["tools"]}


def tool_result(request):
    return next(message["content"] for message in request["messages"] if message["role"] == "tool").partition("\n\n[step ")[0]


@pytest.mark.parametrize("mode", ["code", "research", "write"])
def test_project_search_spans_sessions_in_the_original_folder(llm, registry, project, store, tmp_path, mode):
    first, first_id = seed(store, project, "First session")
    _, second_id = seed(store, project, "Second session")
    _, outsider = seed(store, tmp_path, "Other project")
    _, private = seed(store, chat_dir(), "Private Chat")
    child = store.add_task(first, "parser child", "test", project, parent_id=first_id)
    llm.add_tool_calls([("SearchHistory", {"query": "parser"})])
    llm.add_tool_calls([FINISH])
    chat = ChatSession(registry, project, store=store, isolate=False, mode=mode)
    assert chat.run("parser current task").success
    text = tool_result(llm.requests[1])
    assert first_id in text and second_id in text
    assert "First session" in text and "Second session" in text
    assert all(task not in text for task in (outsider, private, child, chat.task_id))
    assert SEARCH_BOUNDARY in llm.requests[0]["messages"][1]["content"]


def test_search_uses_chat_folder_even_when_tasks_ran_in_worktrees(llm, registry, project, store, tmp_path):
    _, task = seed(store, project, "Original folder")
    store._db.execute("UPDATE tasks SET work_dir = ? WHERE id = ?", (str(tmp_path / "worktree"), task))
    llm.add_tool_calls([("SearchHistory", {"query": "parser"})])
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False).run("look back")
    assert task in tool_result(llm.requests[1])


@pytest.mark.parametrize("reason,verdict,outcome", [
    ("finished", "verified", "completed"), ("implicit_finish", "", "completed"),
    ("max_steps", "unverified", "unfinished"), ("finished", "failing", "failed checks"),
])
def test_result_format_and_six_hundred_character_excerpt(llm, registry, project, store, reason, verdict, outcome):
    chat, task = seed(store, project, "Date parser", result="结" * 600 + "omitted", reason=reason, verdict=verdict)
    record = store.tasks(chat)[0]
    llm.add_tool_calls([("SearchHistory", {"query": "parser"})])
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False).run("look back")
    assert tool_result(llm.requests[1]) == (
        f"{datetime.fromtimestamp(record.created):%Y-%m-%d %H:%M} | Date parser | parser decision | {outcome} | {task}\n"
        + "结" * 600 + "...")


def test_a_keyword_past_the_opening_shows_the_part_around_it(llm, registry, project, store):
    reason = "dateutil was not used: the release targets offline machines"
    _, task = seed(store, project, "Date parser", result="x" * 1000 + reason + "y" * 1000)
    llm.add_tool_calls([("SearchHistory", {"query": "没用dateutil"})])  # CJK and Latin are separate terms
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False).run("look back")
    excerpt = tool_result(llm.requests[1]).partition("\n")[2]
    assert excerpt == "..." + "x" * 150 + reason + "y" * (600 - 150 - len(reason)) + "..."


@pytest.mark.parametrize("query,expected", [("missing", "No earlier task matched."), (" \n\t", "Error:")])
def test_no_matches_and_empty_query(llm, registry, project, store, query, expected):
    llm.add_tool_calls([("SearchHistory", {"query": query})])
    llm.add_tool_calls([FINISH])
    assert ChatSession(registry, project, store=store, isolate=False).run("look back").success
    assert tool_result(llm.requests[1]).startswith(expected)


@pytest.mark.parametrize("enabled", [False, True])
def test_chat_setting_and_scope(llm, registry, project, store, enabled):
    _, first = seed(store, chat_dir(), "Earlier Chat")
    _, second = seed(store, chat_dir(), "Another Chat")
    _, private_project = seed(store, project, "Project work")
    if enabled:
        llm.add_tool_calls([("SearchHistory", {"query": "parser"})])
    llm.add_text("Here is the answer.")
    chat = ChatSession(registry, project, store=store, mode="chat", chat_history_search=enabled)
    assert chat.run("parser question").success
    assert ("SearchHistory" in names(llm.requests[0])) is enabled
    assert SEARCH_BOUNDARY not in json.dumps(llm.requests[0])
    if enabled:
        text = tool_result(llm.requests[1])
        assert first in text and second in text
        assert private_project not in text and chat.task_id not in text


@pytest.mark.parametrize("mode,tool,args", [
    ("code", "Task", {"instructions": "Inspect", "read_only": False}),
    ("research", "ReadPaper", {"file_path": "paper.txt", "question": "Explain"}),
])
def test_helpers_never_receive_search(llm, registry, project, store, mode, tool, args):
    registry.models["test"].context_length = 120_000
    (project / "paper.txt").write_text("--- page 1 ---\nThe parser uses ISO dates.\n", encoding="utf-8")
    llm.add_tool_calls([(tool, args)])
    llm.add_tool_calls([FINISH])
    llm.add_tool_calls([FINISH])
    assert ChatSession(registry, project, store=store, isolate=False, mode=mode).run("inspect").success
    assert "SearchHistory" in names(llm.requests[0])
    assert "SearchHistory" not in names(llm.requests[1])


def test_reviewer_never_receives_search(llm, registry, project, store):
    registry.roles["reviewer"] = registry.roles["main"]
    llm.add_tool_calls([("Write", {"file_path": "parser.txt", "content": "ISO dates"})])
    llm.add_tool_calls([FINISH])
    llm.add_tool_calls([FINISH])
    chat = ChatSession(registry, project, store=store, isolate=False, review=True, model_commit_messages=False)
    assert chat.run("Document parser").success
    assert "SearchHistory" in names(llm.requests[0])
    assert "SearchHistory" not in names(llm.requests[-1])


def test_boundary_changes_only_with_search_feature(store, project, monkeypatch):
    current, _ = seed(store, project, "Current")
    seed(store, project, "Peer")
    monkeypatch.setenv("FAMILIAR_RULES", "other-sessions")
    original = other_sessions(store, project, current)
    monkeypatch.setenv("FAMILIAR_RULES", "other-sessions,search-history")
    enabled = other_sessions(store, project, current)
    assert original.endswith(BOUNDARY) and enabled.endswith(SEARCH_BOUNDARY)
    assert enabled.replace(SEARCH_BOUNDARY, BOUNDARY) == original


@pytest.mark.parametrize("mode", ["code", "chat"])
def test_disabled_requests_and_tools_match_original_byte_for_byte(llm, registry, project, store, monkeypatch, mode):
    seed(store, project, "Peer")
    monkeypatch.setenv("FAMILIAR_RULES", "other-sessions,user-memory")
    for enabled in (False, True):
        llm.add_tool_calls([FINISH])
        chat = ChatSession(registry, project, store=store, isolate=False, mode=mode, chat_history_search=enabled)
        chat.run("same task")
        store.delete_chat(chat.chat_id)
    original, disabled = llm.requests
    assert json.dumps(disabled, ensure_ascii=False).encode() == json.dumps(original, ensure_ascii=False).encode()
    assert "SearchHistory" not in names(disabled)
    assert SEARCH_BOUNDARY not in json.dumps(disabled)


def test_old_settings_default_off():
    assert RunRequest(".", "task").chat_history_search is False
    assert RunRequest(".", "task", chat_history_search=None).chat_history_search is False
    assert RunRequest(".", "task", chat_history_search=True).chat_history_search is True


def test_web_run_carries_chat_search_setting(llm, registry, project, store):
    from tests.test_server import wait_for

    registry.save()
    llm.add_text("hello")
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        with client.websocket_connect("/ws?token=token") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": "", "task": "hello", "mode": "chat",
                          "chat_history_search": True})
            wait_for(ws, "task_finished")
    assert "SearchHistory" in names(llm.requests[0])


def test_cli_reads_chat_search_setting(llm, registry):
    from familiar.cli.main import main

    registry.save()
    with closing(Store()) as store:
        store.save_settings({"chat_history_search": True})
    llm.add_text("hello")
    assert main(["run", "--mode", "chat", "--yes", "hello"]) == 0
    assert "SearchHistory" in names(llm.requests[0])
