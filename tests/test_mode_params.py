"""Per-mode request params (H20b): what the scripted server actually receives, and the registry boundary."""

import json
from dataclasses import replace

import pytest
import yaml
from fastapi.testclient import TestClient

from familiar.agent import ChatSession
from familiar.models.openai_compat import OpenAICompatClient
from familiar.models.registry import Registry, RegistryError
from familiar.server import create_app
from familiar.store import Store

WRITE = {"temperature": 1.0, "top_k": 20, "dry_multiplier": 0.8}
CHAT = {"temperature": 0.9, "min_p": 0.05}


def test_merge_order_extra_then_mode_then_effort(llm, registry):
    model = replace(registry.models["test"], extra_params={"temperature": 0.7, "top_k": 40, "min_p": 0.1},
                    mode_params={"write": WRITE, "chat": CHAT},
                    effort_levels={"off": {"reasoning_effort": "none", "temperature": 0.3}, "on": {}})
    client = OpenAICompatClient(registry.providers["scripted"], model)
    messages = [{"role": "system", "content": "Stable prefix"}, {"role": "user", "content": "Hello"}]
    try:
        for mode, effort in (("write", "on"), ("write", "off"), ("chat", "on"), ("code", "on"), (None, "on")):
            llm.add_text("Hello")
            client.chat(messages, effort=effort, mode=mode)
    finally:
        client.close()
    write, write_off, chat, code, plain = llm.requests
    assert (write["temperature"], write["top_k"], write["min_p"], write["dry_multiplier"]) == (1.0, 20, 0.1, 0.8)
    assert write_off["temperature"] == 0.3 and write_off["top_k"] == 20  # the effort level has the last word
    assert (chat["temperature"], chat["top_k"], chat["min_p"]) == (0.9, 40, 0.05) and "dry_multiplier" not in chat
    assert code == plain and code["temperature"] == 0.7 and "dry_multiplier" not in code
    assert all(r["messages"] == messages for r in llm.requests)


@pytest.mark.parametrize("mode", ["write", "chat", "code"])
def test_a_task_sends_only_its_own_modes_params(mode, llm, registry, project, tmp_path):
    registry.models["test"].mode_params = {"write": WRITE, "chat": CHAT}
    llm.add_tool_calls([("Write", {"file_path": "note.md", "content": "hello\n"})])
    llm.add_tool_calls([("finish", {"summary": "Wrote note.md", "success": True})])
    store = Store(tmp_path / "modes.db")
    assert ChatSession(registry, project, store=store, mode=mode, isolate=False, subtasks=False).run("Write a note").success
    store.close()
    expected = {"write": WRITE, "chat": CHAT}.get(mode, {})
    assert len(llm.requests) >= 2
    for request in llm.requests:
        assert {k: request.get(k) for k in WRITE | CHAT} == {k: expected.get(k) for k in WRITE | CHAT}


def test_without_mode_params_the_request_is_unchanged(llm, registry, project, tmp_path):
    """Unset, or set only for another mode, a write task's requests are byte for byte what they were."""
    bodies = []
    for params in ({}, {"chat": CHAT}):
        registry.models["test"].mode_params = params
        llm.requests.clear()
        llm.add_tool_calls([("Write", {"file_path": "note.md", "content": "hello\n"})])
        llm.add_tool_calls([("finish", {"summary": "Wrote note.md", "success": True})])
        store = Store(tmp_path / f"same-{len(bodies)}.db")
        assert ChatSession(registry, project, store=store, mode="write", isolate=False, subtasks=False).run("Write").success
        store.close()
        bodies.append(json.dumps([{k: v for k, v in r.items() if k != "messages"} for r in llm.requests]))
    assert bodies[0] == bodies[1]
    client = OpenAICompatClient(registry.providers["scripted"], registry.models["test"])
    messages = [{"role": "user", "content": "x"}]
    assert client.build_payload(messages, None, True, None, mode="write") == client.build_payload(messages, None, True, None)
    client.close()


def test_registry_round_trip(registry, tmp_path):
    data = registry.to_dict()
    data["models"]["test"]["mode_params"] = {"write": WRITE, "chat": CHAT}
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    loaded = Registry.load(path)
    assert loaded.models["test"].mode_params == {"write": WRITE, "chat": CHAT}
    again = Registry.load(loaded.save())
    assert again.to_dict() == loaded.to_dict()
    assert "mode_params" in again.to_dict()["models"]["test"]


@pytest.mark.parametrize("mode_params", [
    {"code": {"temperature": 1.0}}, {"write": [1]}, [], {"chat": {"messages": []}}, {"write": {"stream": False}},
])
def test_invalid_mode_params_fail_at_load(registry, tmp_path, mode_params):
    data = registry.to_dict()
    data["models"]["test"]["mode_params"] = mode_params
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(RegistryError, match="mode params|mode_params"):
        Registry.load(path)


def test_settings_page_edits_mode_params(llm, registry, isolated_home, tmp_path):
    registry.save(isolated_home / "models.yaml")
    store = Store(tmp_path / "ui.db")
    with TestClient(create_app("t", store=store, static_dir=None)) as client:
        auth = {"Authorization": "Bearer t"}
        view = client.put("/api/models/test", json={"mode_params": {"write": WRITE}}, headers=auth).json()
        assert next(m for m in view["models"] if m["name"] == "test")["mode_params"] == {"write": WRITE}
        assert client.put("/api/models/test", json={"mode_params": {"code": {}}}, headers=auth).status_code == 400
    store.close()
    assert Registry.load(isolated_home / "models.yaml").models["test"].mode_params == {"write": WRITE}
