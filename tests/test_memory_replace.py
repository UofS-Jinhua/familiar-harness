"""Memory corrections through real files, git, scripted HTTP, store and the web API."""

import subprocess
import sys

import pytest
from starlette.testclient import TestClient
from test_memory import commit_file, finish_schema, first_user_text, item
from test_memory import memory_repo as memory_repo, said_unchecked as said_unchecked, store as store

from familiar.agent import ChatSession
from familiar.agent.prompts import FINISH_TOOL_REMEMBER, REPLACES_DESCRIPTION
from familiar.config import chat_dir
from familiar.memory import (
    FACT_WARNING, PREFERENCE_REPLACE, REPLACE_WARNING, STALE_WARNING, add_memory, change_memory,
    clean_proposals, memory_block, memory_path, needs_keep, read_memory, read_user_memory,
    remember, undo_replacement, user_memory_path,
)
from familiar.procutil import quiet
from familiar.server import create_app
from familiar.tools.remember import make_remember_tool
from familiar.worktree.git import head

AUTH = {"Authorization": "Bearer token"}


@pytest.mark.parametrize("kind", ["preference", "user", "fact", "pointer"])
@pytest.mark.parametrize("action,text", [("replace", "Use logging"), ("remove", ""), ("confirm", "Use print")])
def test_actions_preserve_surrounding_markdown_and_undo_exact_line(project, kind, action, text):
    scope = "all" if kind == "user" else "project"
    path = user_memory_path() if scope == "all" else memory_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = f"# Handwritten\r\nKeep this prose.\r\n- [{kind}] Use print <!-- familiar: 2001-01-01 01:01, local only -->\r\nFooter\r\n"
    path.write_bytes(original.encode())
    proposals = clean_proposals([{"replaces": " USE   PRINT " + STALE_WARNING, "text": text}], project)
    proposal = proposals[0]
    assert proposal["type"] == kind and proposal["action"] == action
    assert needs_keep(proposal) == (kind in ("fact", "pointer"))
    assert path.read_bytes() == original.encode()  # cleaning and proposing never writes
    applied = (add_memory if needs_keep(proposal) else remember)(project, proposals)
    actual = path.read_bytes().decode()
    assert actual.startswith("# Handwritten\r\nKeep this prose.\r\n") and actual.endswith("Footer\r\n")
    assert "2001-01-01" not in actual
    if action == "remove":
        assert read_user_memory() == [] if scope == "all" else read_memory(project) == []
    else:
        assert f"- [{kind}] {text}" in actual and "local only" in actual
    assert undo_replacement(project, applied[0], applied[0])
    assert path.read_bytes() == original.encode()


def test_confirm_refreshes_current_commit_time_and_files_and_clears_staleness(memory_repo):
    fact = item("Tests run with Makefile")
    add_memory(memory_repo, [fact])
    commit_file(memory_repo, "Makefile")
    assert STALE_WARNING in memory_block(memory_repo)
    proposal = clean_proposals([{"replaces": fact["text"] + STALE_WARNING, "text": "tests RUN with  Makefile"}], memory_repo)[0]
    assert proposal["action"] == "confirm" and proposal["text"] == fact["text"]
    saved = add_memory(memory_repo, [proposal])[0]
    line = memory_path(memory_repo).read_text(encoding="utf-8")
    assert f"commit {head(memory_repo)[:12]}, files: Makefile" in line
    assert STALE_WARNING not in memory_block(memory_repo)
    assert saved["original"]["line"].strip() not in line


@pytest.mark.parametrize("old,new", [("preference", "fact"), ("fact", "preference"), ("user", "pointer"), ("pointer", "user")])
def test_type_changes_use_the_stricter_side(project, old, new):
    remember(project, [item("Old", old, "all" if old == "user" else "project")])
    proposal = clean_proposals([{"type": new, "replaces": "Old", "text": "New"}], project)[0]
    assert needs_keep(proposal) and proposal["type"] == new
    assert any(entry["text"] == "Old" for entry in read_memory(project) + read_user_memory())
    assert add_memory(project, [proposal])
    entries = read_memory(project) + read_user_memory()
    assert [entry["text"] for entry in entries] == ["New"]
    assert entries[0]["scope"] == ("all" if new == "user" else "project")


def test_missing_targets_fall_back_to_add_or_drop_with_an_explanation(project):
    notices = []
    proposals = clean_proposals([
        {"type": "preference", "text": "Use logging", "replaces": "missing preference"},
        {"text": "A fact", "replaces": "missing fact"}, {"text": "", "replaces": "missing removal"},
    ], project, report=notices.append)
    assert proposals == [item("Use logging", "preference"), item("A fact")]
    assert all("not found" in notice for notice in notices) and len(notices) == 3


@pytest.mark.parametrize("kind,scope,first", [("user", "project", "all"), ("preference", "all", "all"),
                                                ("preference", "project", "project"), ("fact", "all", "project")])
def test_search_order_and_fallback_between_both_files(project, kind, scope, first):
    remember(project, [item("Same text", "preference", "project"), item("Same text", "user", "all")])
    raw = {"type": kind, "scope": scope, "text": "New", "replaces": "Same text"}
    proposal = clean_proposals([raw], project)[0]
    assert proposal["original"]["scope"] == first
    change_memory(project, item("Same text", "user" if first == "all" else "preference", first), None)
    assert clean_proposals([raw], project)[0]["original"]["scope"] != first


def test_actions_share_the_three_item_limit_and_duplicate_target_is_only_changed_once(project):
    remember(project, [item(str(n), "preference") for n in range(4)])
    raw = [{"replaces": "0", "text": "new"}, {"replaces": " 0 ", "text": "again"},
           {"replaces": "1", "text": ""}, {"replaces": "2", "text": "2"}, item("fourth")]
    assert [entry["action"] for entry in clean_proposals(raw, project)] == ["replace", "remove", "confirm"]


@pytest.mark.parametrize("isolate", [False, True])
def test_finish_saves_preferences_leaves_facts_for_keep_and_undo_uses_store(llm, registry, memory_repo, store, isolate):
    remember(memory_repo, [item("Use print", "preference")])
    add_memory(memory_repo, [item("Tests run with Makefile")])
    before = memory_path(memory_repo).read_bytes()
    llm.add_tool_calls([("finish", {"success": True, "summary": "done", "remember": [
        {"replaces": "Use print", "text": "Use logging"},
        {"replaces": "Tests run with Makefile", "text": "Tests run with pytest"},
    ]})])
    chat = ChatSession(registry, memory_repo, store=store, isolate=isolate)
    result = chat.run("Inspect without asking questions")
    assert read_memory(memory_repo) == [item("Use logging", "preference"), item("Tests run with Makefile")]
    events = store.events(chat.task_id)
    saved = next(event for event in events if event["type"] == "remembered")["items"][0]
    assert saved["action"] == "replace" and saved["replaces"] == "Use print"
    assert next(event for event in events if event["type"] == "finish")["remember"] == result.remember
    assert len(result.remember) == 1 and result.remember[0]["type"] == "fact"
    assert memory_block(memory_repo).endswith(FACT_WARNING + "\n" + REPLACE_WARNING)
    assert PREFERENCE_REPLACE in first_user_text(llm.requests[0])
    assert REPLACES_DESCRIPTION in finish_schema(llm.requests[0])["parameters"]["properties"]["remember"]["description"]
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        body = {"chat_id": chat.chat_id, "task_id": chat.task_id, "memory_index": 0, "item": saved}
        assert client.request("DELETE", "/api/memory", headers=AUTH, json=body).json()["changed"]
        assert memory_path(memory_repo).read_bytes() == before
        assert not client.request("DELETE", "/api/memory", headers=AUTH, json=body).json()["changed"]
        kept = client.post("/api/memory", headers=AUTH, json={"chat_id": chat.chat_id, "task_id": chat.task_id, "facts": result.remember})
        assert kept.status_code == 200
        assert read_memory(memory_repo)[1] == item("Tests run with pytest")
        assert store.events(chat.task_id)[-1]["type"] == "memory_kept"


def test_missing_finish_target_is_reported_in_tool_result(llm, registry, project, store):
    llm.add_tool_calls([("finish", {"success": True, "summary": "done", "remember": [
        {"type": "preference", "text": "New preference", "replaces": "Missing"}, {"text": "", "replaces": "Gone"},
    ]})])
    chat = ChatSession(registry, project, store=store, isolate=False)
    chat.run("Inspect")
    output = next(event["text"] for event in store.events(chat.task_id) if event["type"] == "notice" and "not found" in event["text"])
    assert "not found" in output and "nothing removed" in output
    assert read_memory(project) == [item("New preference", "preference")]


def test_chat_replaces_only_user_memory_and_reports_missing_project_target(llm, registry, project, store):
    root = chat_dir()
    remember(root, [item("Use print", "preference", "all")])
    add_memory(root, [item("Project only", "preference")])
    llm.add_tool_calls([("Remember", {"replaces": "Use print", "text": "Use logging"}),
                        ("Remember", {"type": "preference", "replaces": "Project only", "text": "User copy"}),
                        ("Remember", {"replaces": "Project only", "text": ""})])
    llm.add_text("done")
    chat = ChatSession(registry, root, store=store)
    chat.run("Update my preferences")
    assert read_memory(root) == [item("Project only", "preference")]
    assert read_user_memory() == [item("Use logging", "preference", "all"), item("User copy", "preference", "all")]
    output = [event["output"] for event in store.events(chat.task_id) if event["type"] == "tool_result"]
    assert "not found" in output[1] and "nothing removed" in output[2]


@pytest.mark.parametrize("action,text", [("remove", ""), ("confirm", "Old")])
def test_keep_actions_remain_proposals_and_are_recorded_for_refresh(project, store, action, text):
    add_memory(project, [item("Old")])
    proposals = clean_proposals([{"text": text, "replaces": "Old"}], project)
    chat = store.new_chat(project, "memory")
    task = store.add_task(chat, "inspect", "test", project)
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        result = client.post("/api/memory", headers=AUTH, json={"chat_id": chat, "task_id": task, "facts": proposals})
        assert result.status_code == 200
        assert store.events(task)[-1]["items"][0]["action"] == action
        assert bool(read_memory(project)) == (action == "confirm")


def test_keep_rejects_a_target_deleted_since_finish_and_does_not_add_instead(project, store):
    add_memory(project, [item("Old")])
    proposal = clean_proposals([{"text": "New", "replaces": "Old"}], project)
    change_memory(project, item("Old"), None)
    chat = store.new_chat(project, "memory")
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        assert client.post("/api/memory", headers=AUTH, json={"chat_id": chat, "facts": proposal}).status_code == 409
    assert read_memory(project) == []


def test_disabled_first_request_uses_original_schema_and_opening(llm, registry, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,user-memory,memory-staleness")
    remember(project, [item("Use print", "preference")])
    add_memory(project, [item("Old fact")])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    ChatSession(registry, project, store=store, isolate=False).run("Inspect")
    request = llm.requests[0]
    assert finish_schema(request) == FINISH_TOOL_REMEMBER["function"]
    assert first_user_text(request).startswith("## Project memory\n### Preferences\n- Use print\n### Facts\n- Old fact\n" + FACT_WARNING + "\n\n")
    schema = make_remember_tool(project, lambda *args, **kw: None).schema()
    assert "replaces" not in schema["function"]["parameters"]["properties"]
    assert REPLACES_DESCRIPTION not in schema["function"]["description"]
    assert clean_proposals([{"text": "New", "type": "preference", "replaces": "Use print"}], project) == [item("New", "preference")]
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,user-memory,memory-staleness,memory-replace")
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    ChatSession(registry, project, store=store, isolate=False).run("Inspect")
    enabled = llm.requests[-1]
    assert enabled["messages"][0] == request["messages"][0]
    assert first_user_text(enabled).replace(PREFERENCE_REPLACE + "\n", "").replace("\n" + REPLACE_WARNING, "") == first_user_text(request)


@pytest.mark.parametrize("enabled", [False, True])
def test_correction_reminder_explains_replaces_only_when_enabled(llm, registry, project, store, monkeypatch, enabled):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,memory-from-corrections,carry-steers" + (",memory-replace" if enabled else ""))
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    for _ in range(2):
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    chat = ChatSession(registry, project, store=store, isolate=False)
    chat.on_event = lambda event: chat.steer("Use logging for future debugging") \
        if event["type"] == "tool_call" and event["name"] == "Glob" else None
    assert chat.run("Inspect").success
    reminder = next(message["content"] for message in llm.requests[-1]["messages"]
                    if message["role"] == "tool" and "This reminder is given only once" in message["content"])
    assert ("use replaces to update it" in reminder) == enabled


@pytest.mark.parametrize("text,word", [("New", "replace"), ("", "remove"), ("Old", "confirm")])
def test_cli_questions_name_the_action(registry, project, text, word):
    registry.save()
    add_memory(project, [item("Old")])
    script = "from familiar.cli.main import _offer_memory, console; from familiar.cli.console_input import ConsoleInput; from familiar.memory import clean_proposals; "
    script += "reader = ConsoleInput(console, lambda text: None); reader.start(); "
    script += f"_offer_memory({str(project)!r}, clean_proposals([{{'text': {text!r}, 'replaces': 'Old'}}], {str(project)!r}), reader)"
    process = subprocess.Popen([sys.executable, "-X", "utf8", "-u", "-c", script], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", **quiet())
    try:
        output = ""
        while "Allow remembering" not in output:
            char = process.stdout.read(1)
            assert char, output
            output += char
        remaining, _ = process.communicate("n\n", timeout=15)
        assert process.returncode == 0, output + remaining
        assert f"remembering {word} (fact)" in output + remaining and "Old" in output + remaining
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
    assert read_memory(project) == [item("Old")]
