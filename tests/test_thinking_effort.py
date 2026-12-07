"""Effort selection across real HTTP requests, persistence and model switches."""

import copy
from dataclasses import replace

import pytest
import yaml
from fastapi.testclient import TestClient

from familiar.agent import Agent, ChatSession
from familiar.agent.automode import choose_mode
from familiar.cli.main import main
from familiar.models.openai_compat import OpenAICompatClient
from familiar.models.presets import configure_effort
from familiar.models.registry import (
    ModelSpec, Provider, Registry, RegistryError, closest_effort, effort_levels, select_effort,
)
from familiar.server import create_app
from familiar.server.runner import RunRequest, TaskRunner
from familiar.store import Store


LEVELS = {"off": {"thinking": {"type": "disabled"}}, **{
    name: {"thinking": {"type": "enabled"}, "reasoning_effort": name} for name in ("low", "high", "max")}}


def configured(registry):
    registry.models["test"] = replace(registry.models["test"], effort_levels=copy.deepcopy(LEVELS),
                                      default_effort="high")
    return registry


def test_registry_round_trip_and_yaml_boolean_level_names(registry, tmp_path):
    data = registry.to_dict()
    data["models"]["test"].update(effort_levels={False: {"reasoning_effort": "none"}, True: {}},
                                 default_effort=True)
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    loaded = Registry.load(path)
    assert list(loaded.models["test"].effort_levels) == ["off", "on"]
    assert select_effort(loaded.models["test"]) == "on"
    assert Registry.load(loaded.save()).to_dict() == loaded.to_dict()


def test_legacy_switch_and_known_service_upgrade(registry):
    model = registry.models["test"]
    assert effort_levels(model) == {"off": {"reasoning_effort": "none"}, "on": {}}
    assert select_effort(model, thinking=False) == "off"
    data = registry.to_dict()
    data["providers"]["scripted"]["base_url"] = "https://api.deepseek.com/v1"
    data["models"]["test"]["model_id"] = "deepseek-flash"
    loaded = Registry.from_dict(data).models["test"]
    assert loaded.effort_levels == LEVELS
    assert loaded.default_effort == "high"


@pytest.mark.parametrize("changes", [
    {"effort_levels": []}, {"effort_levels": {"max": []}},
    {"effort_levels": None}, {"default_effort": 12},
    {"effort_levels": {"max": {"messages": []}}},
    {"effort_levels": {"low": {}}, "default_effort": "max"},
])
def test_invalid_registry_efforts(registry, changes):
    data = registry.to_dict()
    data["models"]["test"].update(changes)
    with pytest.raises(RegistryError, match="effort"):
        Registry.from_dict(data)


def test_each_effort_sent_over_http_without_changing_messages(llm, registry):
    model = configured(registry).models["test"]
    model.extra_params = {"temperature": 0.7}
    messages = [{"role": "system", "content": "Stable prefix"}, {"role": "user", "content": "Hello"}]
    original = copy.deepcopy(messages)
    client = OpenAICompatClient(registry.providers[model.provider], model)
    try:
        for name in LEVELS:
            llm.add_text("Hello")
            client.chat(messages, effort=name, thinking=name != "off")
            request = llm.requests[-1]
            assert request["messages"] == original
            assert request["thinking"] == LEVELS[name]["thinking"]
            assert request["temperature"] == 0.7
            if name == "off":
                assert request["reasoning_effort"] == "none"  # legacy off sampling still applies
            else:
                assert request["reasoning_effort"] == name
        assert messages == original
        llm.add_text("Hello")
        client.chat(messages, effort="low", thinking=False)
        assert llm.requests[-1]["thinking"] == {"type": "enabled"}
        assert llm.requests[-1]["reasoning_effort"] == "low"
        before = len(llm.requests)
        with pytest.raises(RegistryError, match="unsupported effort"):
            client.chat(messages, effort="bogus")
        assert len(llm.requests) == before
    finally:
        client.close()


def test_task_effort_persists_and_prefix_does_not_depend_on_it(llm, registry, project, tmp_path):
    registry = configured(registry)
    store = Store(tmp_path / "effort.db")
    try:
        for name in LEVELS:
            llm.add_tool_calls([("finish", {"summary": "Done", "success": True})])
            session = ChatSession(registry, project, store=store, isolate=False, subtasks=False, effort=name)
            assert session.run("Say hello").success
            task = store.tasks(session.chat_id)[0]
            assert task.effort == name
            assert next(e for e in store.events(task.id) if e["type"] == "task_start")["effort"] == name
        assert len({req["messages"][0]["content"] for req in llm.requests}) == 1
    finally:
        store.close()


def test_switch_maps_effort_and_restores_original_preference(llm, registry, project):
    registry = configured(registry)
    registry.models["local"] = replace(registry.models["test"], name="local", model_id="local",
                                        effort_levels={"off": {"reasoning_effort": "none"}, "on": {}},
                                        default_effort="on")
    registry.models["limited"] = replace(registry.models["test"], name="limited", model_id="limited",
                                          effort_levels={"low": {"reasoning_effort": "low"},
                                                         "medium": {"reasoning_effort": "medium"}},
                                          default_effort="medium")
    agent = Agent(registry, project, effort="max")
    try:
        agent._switch_model("local", by="user")
        assert agent.effort == "on"
        agent._switch_model("limited", by="user")
        assert agent.effort == "medium"
        agent._switch_model("test", by="user")
        assert agent.effort == "max"
        llm.add_tool_calls([("finish", {"summary": "Done", "success": True})])
        assert agent.run("Hello").success
        assert llm.requests[-1]["reasoning_effort"] == "max"
    finally:
        agent.close()
    assert closest_effort(registry.models["limited"], "off") == "low"


def test_chat_remembers_effort_for_next_task_but_new_chat_uses_default(llm, registry, project, tmp_path):
    registry = configured(registry)
    store = Store(tmp_path / "chat.db")
    try:
        for _ in range(3):
            llm.add_tool_calls([("finish", {"summary": "Done", "success": True})])
        first = ChatSession(registry, project, store=store, isolate=False, effort="low")
        assert first.run("Hello").success
        resumed = ChatSession(registry, project, store=store, isolate=False, chat_id=first.chat_id)
        assert resumed.run("Hello again").success
        assert store.tasks(first.chat_id)[-1].effort == "low"
        new = ChatSession(registry, project, store=store, isolate=False)
        assert new.run("New task").success
        assert store.tasks(new.chat_id)[0].effort == "high"
        store.delete_chat(first.chat_id)
        assert f"effort:{first.chat_id}" not in store.settings()
    finally:
        store.close()


def test_run_request_validation_before_creating_chat(registry, project, tmp_path):
    registry = configured(registry)
    store = Store(tmp_path / "request.db")
    runner = TaskRunner(store, lambda event: None, registry_loader=lambda: registry)
    try:
        with pytest.raises(RegistryError, match="unsupported effort"):
            runner.start(RunRequest(str(project), "Hello", effort="invalid"))
        assert store.list_chats() == []
    finally:
        store.close()


def test_cli_effort_reaches_request_and_record(llm, registry, project):
    configured(registry).save()
    llm.add_tool_calls([("finish", {"summary": "Done", "success": True})])
    assert main(["run", "-w", str(project), "--effort", "max", "--no-subtasks", "--no-worktree", "Hello"]) == 0
    assert llm.requests[-1]["reasoning_effort"] == "max"
    store = Store()
    try:
        chat = store.list_chats()[0]
        assert store.tasks(chat.id)[0].effort == "max"
    finally:
        store.close()


@pytest.mark.parametrize("url,model,levels", [
    ("https://api.openai.com/v1", "gpt-5.1", ["off", "low", "medium", "high"]),
    ("https://api.openai.com/v1", "o3", ["low", "medium", "high"]),
    ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-pro", ["low", "medium", "high"]),
    ("https://api.anthropic.com/v1", "claude-sonnet-4-6", ["off", "on"]),
    ("https://api.anthropic.com/v1", "claude-opus-5-5", ["on"]),
])
def test_provider_specific_levels(url, model, levels):
    spec = ModelSpec("example", "cloud", model)
    configure_effort(spec, Provider("cloud", url))
    assert list(effort_levels(spec)) == levels


def test_lowest_level_is_not_dictionary_order_and_default_off_is_honored(llm, registry):
    model = configured(registry).models["test"]
    model.effort_levels = {"high": {"reasoning_effort": "high"}, "low": {"reasoning_effort": "low"}}
    assert select_effort(model, thinking=False) == "low"
    model.effort_levels = copy.deepcopy(LEVELS)
    model.default_effort = "off"
    client = OpenAICompatClient(registry.providers[model.provider], model)
    try:
        llm.add_text("Hello")
        client.chat([{"role": "user", "content": "Hello"}])
        assert llm.requests[-1]["thinking"] == {"type": "disabled"}
    finally:
        client.close()


def test_auto_classifier_uses_lowest_level_when_off_is_unavailable(llm, registry, project):
    model = configured(registry).models["test"]
    model.effort_levels.pop("off")
    llm.add_text("code")
    choose_mode(registry, project, "Fix the bug")
    assert llm.requests[-1]["reasoning_effort"] == "low"
    assert llm.requests[-1]["max_tokens"] == 2048  # leave room for unavoidable thinking


def test_model_editor_round_trip_and_homepage_capabilities(registry, tmp_path):
    configured(registry).save()
    store = Store(tmp_path / "ui.db")
    auth = {"Authorization": "Bearer test-token"}
    try:
        with TestClient(create_app("test-token", store=store, static_dir=None)) as client:
            result = client.put("/api/models/test", headers=auth,
                                json={"effort_levels": LEVELS, "default_effort": "low"})
            assert result.status_code == 200, result.text
            loaded = Registry.load().models["test"]
            assert loaded.default_effort == "low"
            assert loaded.effort_levels == LEVELS
            result = client.get("/api/models", headers=auth)
            model = next(m for m in result.json()["models"] if m["name"] == "test")
            assert model["default_effort"] == "low"
            assert list(model["effort_levels"]) == list(LEVELS)
    finally:
        store.close()
