"""User memory across Chat turns, cloud boundaries and user edits, with real HTTP and files."""

import json
from contextlib import closing

import pytest
from scripted_server import ScriptedLLM
from starlette.testclient import TestClient
from test_memory import first_user_text, item

from familiar.agent import ChatSession
from familiar.attachments import AttachmentStore
from familiar.config import chat_dir
from familiar.memory import (
    add_memory, change_memory, memory_path, read_memory, read_user_memory, remember, user_memory_path,
)
from familiar.models.probe import solid_png
from familiar.models.registry import ModelSpec, Provider
from familiar.server import create_app
from familiar.server.runner import RunRequest
from familiar.store import Store

FINISH = ("finish", {"success": True, "summary": "done"})
NOTES = "## Next\nFinish inspecting.\n## Decisions\nPreserve files.\n## Do not retry\nNothing failed."


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "memory.db")) as store:
        yield store


@pytest.fixture
def cloud(registry):
    with ScriptedLLM() as server:
        registry.providers["scripted"].local = True
        registry.models["test"].switchable = True
        registry.providers["cloud"] = Provider("cloud", server.base_url, local=False)
        registry.models["cloud"] = ModelSpec("cloud", "cloud", "cloud-model", context_length=8192, switchable=True)
        yield server


def seed(project):
    remember(project, [item("Shared preference", "preference", "all"), item("Private profile", "user", "all"),
                       item("Project preference", "preference")])
    add_memory(project, [item("Private project fact")])
    assert change_memory(project, item("Private profile", "user", "all"), "Private profile", local_only=True)
    assert change_memory(project, item("Private project fact"), "Private project fact", local_only=True)


def test_chat_memory_prefix_is_identical_before_new_history(llm, registry, project, store):
    seed(project)
    # Even a memory file in the Chat directory is not project context.
    add_memory(chat_dir(), [item("Do not read Chat project memory")])
    llm.add_text("First answer")
    llm.add_text("Second answer")
    chat = ChatSession(registry, chat_dir(), store=store)
    chat.run("First question")
    chat.run("Second question")
    first, second = llm.requests
    a, b = first_user_text(first), first_user_text(second)
    prefix = a[:a.index("# Task (work on it now)")]
    assert prefix and b.startswith(prefix)
    assert prefix.encode("utf-8") == b[:len(prefix)].encode("utf-8")
    assert json.dumps(first["messages"][0], ensure_ascii=False).encode() == json.dumps(second["messages"][0], ensure_ascii=False).encode()
    assert json.dumps(first["tools"]).encode() == json.dumps(second["tools"]).encode()
    assert "Shared preference" in prefix and "Private profile" in prefix
    assert "Project memory" not in a + b and "Do not read" not in a + b
    assert "## Earlier tasks" in b and "First answer" in b and b.endswith("Second question")


def test_remember_types_events_three_limit_and_next_turn_snapshot(llm, registry, project, store):
    calls = [("Remember", item("Keep replies short", "preference")),
             ("Remember", item("Python developer", "user")),
             ("Remember", item("Temporary project fact")),
             ("Remember", item("Reply in Chinese", "preference")),
             ("Remember", item("Fourth valid memory", "user"))]
    llm.add_tool_calls(calls)
    llm.add_text("Remembered")
    llm.add_text("A short reply")
    chat = ChatSession(registry, chat_dir(), store=store)
    chat.run("Remember my preferences")
    events = store.events(chat.task_id)
    kept = [entry for event in events if event["type"] == "remembered" for entry in event["items"]]
    assert [entry["type"] for entry in kept] == ["preference", "user", "preference"]
    assert all(entry["scope"] == "all" for entry in kept)
    assert read_user_memory() == kept and not memory_path(chat_dir()).exists()
    errors = [event["output"] for event in events if event["type"] == "tool_result" and event["output"].startswith("Error:")]
    assert len(errors) == 2 and "no project" in errors[0] and "at most 3" in errors[1]
    assert "## User memory" not in first_user_text(llm.requests[1])
    chat.run("Why is the sky blue?")
    assert "Keep replies short" in first_user_text(llm.requests[-1])


@pytest.mark.parametrize("kind,text", [("pointer", "Path"), ("unknown", "Text"), ("preference", " "), ("user", "x" * 301)])
def test_invalid_remember_never_changes_the_file(llm, registry, project, store, kind, text):
    remember(project, [item("Existing profile", "user", "all")])
    before = user_memory_path().read_bytes()
    llm.add_tool_calls([("Remember", {"type": kind, "text": text})])
    llm.add_text("done")
    chat = ChatSession(registry, chat_dir(), store=store)
    chat.run("Remember")
    assert user_memory_path().read_bytes() == before
    assert any(e["type"] == "tool_result" and e["output"].startswith("Error:") for e in store.events(chat.task_id))


@pytest.mark.parametrize("mode", ["code", "research", "write", "chat"])
@pytest.mark.parametrize("to_cloud", [False, True])
def test_cloud_start_filters_both_files(llm, cloud, registry, project, store, mode, to_cloud):
    seed(project)
    cloud.add_tool_calls([FINISH])
    chat = ChatSession(registry, project, store=store, mode=mode, model="cloud", isolate=False,
                       memory_to_cloud=to_cloud)
    assert chat.run("inspect").success
    opening = first_user_text(cloud.requests[0])
    assert ("Shared preference" in opening) is to_cloud
    assert "Private profile" not in opening and "Private project fact" not in opening
    assert ("Project preference" in opening) is (mode != "chat")
    assert llm.requests == []


@pytest.mark.parametrize("by", ["agent", "user", "handoff"])
@pytest.mark.parametrize("to_cloud", [False, True])
def test_switch_filters_outgoing_copy_and_switch_back_preserves_local_snapshot(
        llm, cloud, registry, project, store, by, to_cloud):
    seed(project)
    registry.models["test"].vision = registry.models["cloud"].vision = True
    if by == "agent":
        llm.add_tool_calls([("set_model", {"model": "cloud", "reason": "Use cloud"})])
    else:
        llm.add_tool_calls([("Glob", {"pattern": "*"})])
    if by == "handoff":
        llm.add_text(NOTES)
    cloud.add_tool_calls([("set_model", {"model": "test", "reason": "Return locally"})])
    llm.add_tool_calls([FINISH])
    sent = False

    def hook(event):
        nonlocal sent
        if not sent and by == "user" and event["type"] == "tool_result":
            chat.agent.request_model("cloud")
            sent = True
        if not sent and by == "handoff" and event["type"] == "tool_result":
            chat.agent.request_handoff()
            sent = True
        elif by == "handoff" and event["type"] == "handoff":
            chat.agent.request_model("cloud")
            # A file edit during the task must not change either rendered snapshot.
            user_memory_path().write_text("- [user] Later profile\n", encoding="utf-8")

    attachments = AttachmentStore()
    image = attachments.add(solid_png(2, 2, (255, 0, 0)), "picture.png")
    chat = ChatSession(registry, project, store=store, isolate=False, allow_cloud=True,
                       memory_to_cloud=to_cloud, on_event=hook, attachment_store=attachments)
    assert chat.run("inspect", attachments=[image]).success
    assert len(cloud.requests) == 1
    outgoing = first_user_text(cloud.requests[0])
    assert "Private profile" not in outgoing and "Private project fact" not in outgoing
    assert ("Shared preference" in outgoing) is to_cloud
    for request in (llm.requests[0], llm.requests[-1]):
        assert "Private profile" in first_user_text(request) and "Private project fact" in first_user_text(request)
        assert "Later profile" not in first_user_text(request)
    if by != "handoff":
        assert llm.requests[0]["messages"] == llm.requests[-1]["messages"][:2]


def test_disabled_chat_request_matches_original_schema_and_bytes(llm, registry, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,memory-staleness")
    llm.add_text("hello")
    ChatSession(registry, chat_dir(), store=store).run("hello")
    original = json.dumps(llm.requests[-1], ensure_ascii=False).encode("utf-8")
    seed(project)
    llm.add_text("hello")
    ChatSession(registry, chat_dir(), store=store, memory_to_cloud=False).run("hello")
    assert json.dumps(llm.requests[-1], ensure_ascii=False).encode("utf-8") == original
    assert "Remember" not in [tool["function"]["name"] for tool in llm.requests[-1]["tools"]]


def test_disabled_cloud_privacy_leaves_project_user_memory_as_before(cloud, registry, project, store, monkeypatch):
    seed(project)
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,memory-staleness")
    cloud.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False, model="cloud", memory_to_cloud=False).run("inspect")
    opening = first_user_text(cloud.requests[0])
    assert "Private profile" in opening and "Private project fact" in opening and "Shared preference" in opening


@pytest.mark.parametrize("field", ["local only", "local only true", "local-only", "local only: true"])
def test_local_only_metadata_requires_exact_field(project, field):
    path = user_memory_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"- [user] Profile <!-- familiar: 2026-11-16 10:20, {field} -->\n", encoding="utf-8")
    assert read_user_memory()[0].get("local_only", False) is (field == "local only")


def test_api_moves_scope_preserves_source_and_replays_edits(project, store):
    seed(project)
    preference = item("Project preference", "preference")
    assert change_memory(project, preference, preference["text"], local_only=True)
    source_line = next(line for line in memory_path(project).read_text(encoding="utf-8").splitlines()
                       if preference["text"] in line)
    chat = store.new_chat(project, "Memory")
    task = store.add_task(chat, "task", "test", project)
    original = {"type": "remembered", "items": [preference]}
    store.record_event(task, original)
    body = {"chat_id": chat, "task_id": task, "item": preference, "text": preference["text"]}
    auth = {"Authorization": "Bearer token"}
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        moved = client.put("/api/memory", headers=auth, json={**body, "scope": "all"})
        assert moved.status_code == 200 and moved.json()["changed"]
        assert source_line in user_memory_path().read_text(encoding="utf-8")
        assert preference["text"] not in memory_path(project).read_text(encoding="utf-8")
        updated = moved.json()["item"]
        assert updated["scope"] == "all" and updated["local_only"]
        view = client.get("/api/memory", params={"chat_id": chat}, headers=auth).json()
        assert updated in view["user_items"] and updated not in view["items"]
        edited = client.put("/api/memory", headers=auth, json={**body, "item": updated, "text": "Updated preference"})
        assert edited.json()["item"]["local_only"]  # editing text retains privacy
        off = client.put("/api/memory", headers=auth, json={**body, "item": edited.json()["item"],
                                                        "text": "Updated preference", "local_only": False})
        assert not off.json()["item"].get("local_only", False)
        assert store.events(task)[0] == original and store.events(task)[1]["scope"] == "all"
        assert store.events(task)[-1]["local_only"] is False


@pytest.mark.parametrize("chat_mode,kind,changes", [
    (True, "preference", {"scope": "project"}), (False, "user", {"scope": "project"}),
    (False, "preference", {"scope": "bad"}), (False, "preference", {"local_only": "true"}),
])
def test_edit_boundary_rejects_invalid_scope_or_privacy(project, store, chat_mode, kind, changes):
    root = chat_dir() if chat_mode else project
    root.mkdir(parents=True, exist_ok=True)
    chat = store.new_chat(root, "Memory")
    task = store.add_task(chat, "task", "test", root)
    entry = item("Keep this", kind, "all")
    remember(root, [entry])
    before = user_memory_path().read_bytes()
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        response = client.put("/api/memory", headers={"Authorization": "Bearer token"},
                              json={"chat_id": chat, "task_id": task, "item": entry, "text": entry["text"], **changes})
    assert response.status_code == 400 and user_memory_path().read_bytes() == before


def test_missing_setting_defaults_on():
    assert RunRequest(".", "task").memory_to_cloud is True
    assert RunRequest(".", "task", memory_to_cloud=None).memory_to_cloud is True
    assert RunRequest(".", "task", memory_to_cloud=False).memory_to_cloud is False


def test_notes_after_cloud_switch_are_filtered(llm, cloud, registry, project, store):
    seed(project)
    llm.add_tool_calls([("set_model", {"model": "cloud", "reason": "Use cloud"})])
    cloud.add_text(NOTES)
    chat = ChatSession(registry, project, store=store, isolate=False, allow_cloud=True, memory_to_cloud=False,
                       max_steps=1, step_extension="off")
    assert chat.run("inspect").reason == "max_steps"
    assert len(cloud.requests) == 1
    opening = first_user_text(cloud.requests[0])
    assert "Shared preference" not in opening and "Private profile" not in opening
    assert "Private project fact" not in opening and "Project preference" in opening


def test_failed_cloud_request_returns_to_unchanged_local_memory(llm, cloud, registry, project, store):
    seed(project)
    llm.add_tool_calls([("set_model", {"model": "cloud", "reason": "Use cloud"})])
    cloud.add_error(401, "unauthorized")
    llm.add_tool_calls([FINISH])
    chat = ChatSession(registry, project, store=store, isolate=False, allow_cloud=True, memory_to_cloud=False)
    assert chat.run("inspect").success
    assert "Private profile" not in first_user_text(cloud.requests[0])
    assert llm.requests[0]["messages"] == llm.requests[-1]["messages"][:2]


def test_cli_reads_memory_cloud_setting(llm, registry, project):
    from familiar.cli.main import main

    seed(project)
    registry.providers["scripted"].local = False
    registry.save()
    with closing(Store()) as store:
        store.save_settings({"memory_to_cloud": False})
    llm.add_tool_calls([FINISH])
    assert main(["run", "-w", str(project), "--no-subtasks", "--plain-commits", "--yes", "inspect"]) == 0
    assert "Shared preference" not in first_user_text(llm.requests[0])
    assert "Project preference" in first_user_text(llm.requests[0])


def test_web_request_carries_memory_cloud_setting(llm, registry, project, store):
    from tests.test_server import wait_for

    seed(project)
    registry.providers["scripted"].local = False
    registry.save()
    llm.add_tool_calls([FINISH])
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        with client.websocket_connect("/ws?token=token") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(project), "task": "inspect", "memory_to_cloud": False,
                          "subtasks": False, "plain_commits": True})
            wait_for(ws, "task_finished")
    assert "Shared preference" not in first_user_text(llm.requests[0])
    assert "Project preference" in first_user_text(llm.requests[0])


def test_peer_reads_its_own_memory_setting(llm, registry, project, store, world):
    from tests.test_peer import DESKTOP, H, acting_app, wait_idle

    seed(project)
    registry.providers["scripted"].local = False
    store.save_settings({"memory_to_cloud": False})
    app, runner = acting_app(store, registry, project)
    llm.add_tool_calls([FINISH])
    with TestClient(app, client=(DESKTOP, 50000)) as client:
        response = client.post("/peer/run", headers=H, json={"task": "inspect", "folder": str(project)})
        assert response.status_code == 200
        wait_idle(runner)
    assert "Shared preference" not in first_user_text(llm.requests[0])
    assert "Project preference" in first_user_text(llm.requests[0])


def test_scope_move_back_and_conflict_leave_files_consistent(project, store):
    entry = item("Keep my preference", "preference", "all")
    remember(project, [entry])
    original_line = next(line for line in user_memory_path().read_text(encoding="utf-8").splitlines() if entry["text"] in line)
    chat = store.new_chat(project, "Memory")
    task = store.add_task(chat, "task", "test", project)
    body = {"chat_id": chat, "task_id": task, "item": entry, "text": entry["text"], "scope": "project"}
    auth = {"Authorization": "Bearer token"}
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        assert client.put("/api/memory", headers=auth, json=body).json()["changed"]
        assert original_line in memory_path(project).read_text(encoding="utf-8")
        assert not read_user_memory()
        remember(project, [entry])
        before = (user_memory_path().read_bytes(), memory_path(project).read_bytes())
        assert client.put("/api/memory", headers=auth, json=body).status_code == 409
        assert (user_memory_path().read_bytes(), memory_path(project).read_bytes()) == before


def test_disabled_edit_controls_do_not_change_scope_or_local_metadata(project, store, monkeypatch):
    entry = item("Preference", "preference")
    remember(project, [entry])
    before = memory_path(project).read_bytes()
    chat = store.new_chat(project, "Memory")
    task = store.add_task(chat, "task", "test", project)
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,memory-staleness")
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        response = client.put("/api/memory", headers={"Authorization": "Bearer token"}, json={
            "chat_id": chat, "task_id": task, "item": entry, "text": entry["text"], "scope": "all", "local_only": True})
        assert response.status_code == 200
    assert memory_path(project).read_bytes() == before and not user_memory_path().exists()


def test_user_memory_is_independent_of_project_memory_types(llm, cloud, registry, project, store, monkeypatch):
    seed(project)
    monkeypatch.setenv("FAMILIAR_RULES", "user-memory")
    cloud.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False, model="cloud").run("inspect")
    opening = first_user_text(cloud.requests[0])
    assert "Shared preference" not in opening and "Private project fact" not in opening
    assert "Project preference" in opening
    llm.add_tool_calls([("Remember", item("New Chat preference", "preference"))])
    llm.add_text("Remembered")
    chat = ChatSession(registry, chat_dir(), store=store)
    chat.run("Remember")
    assert "Shared preference" in first_user_text(llm.requests[0])
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        memory = client.get("/api/memory", params={"chat_id": chat.chat_id},
                            headers={"Authorization": "Bearer token"}).json()
        assert memory["items"] == [] and memory["user_memory_enabled"] and memory["chat"]
        assert item("New Chat preference", "preference", "all") in memory["user_items"]
