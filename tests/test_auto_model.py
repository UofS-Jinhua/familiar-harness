"""The `auto` role target: follow whatever the local server has loaded."""

import pytest
from scripted_server import ScriptedLLM

from familiar.models.discovery import forget_loaded
from familiar.models.registry import ModelSpec, Provider, Registry, RegistryError, RoleSpec

BIG = {"id": "big-27b", "type": "vlm", "state": "loaded", "loaded_context_length": 122880,
       "max_context_length": 262144, "capabilities": ["tool_use"], "quantization": "IQ4_XS", "arch": "qwen"}
SMALL = {"id": "small-9b", "type": "llm", "state": "not-loaded", "max_context_length": 32768,
         "capabilities": ["tool_use"], "quantization": "Q4", "arch": "qwen"}


@pytest.fixture
def server():
    forget_loaded()
    with ScriptedLLM(lmstudio=True, models=[dict(BIG), dict(SMALL)]) as s:
        yield s
    forget_loaded()


def build(server, models=None, role_model="auto") -> Registry:
    provider = Provider(name="lmstudio", base_url=server.base_url, discovery="lmstudio")
    return Registry(providers={"lmstudio": provider}, models=models or {},
                    roles={"main": RoleSpec(model=role_model, thinking=True)})


def registered(server, **overrides) -> dict[str, ModelSpec]:
    spec = ModelSpec(name="big-27b", provider="lmstudio", model_id="big-27b", context_length=32768, **overrides)
    return {spec.name: spec}


def test_auto_picks_the_loaded_model(server):
    resolved = build(server, registered(server)).resolve()
    assert resolved.model.name == "big-27b"
    # The server knows the loaded context and vision better than the registry entry does.
    assert resolved.model.context_length == 122880 and resolved.model.vision


def test_auto_follows_the_server_when_it_changes(server):
    registry = build(server, registered(server))
    assert registry.resolve().model.name == "big-27b"
    forget_loaded()
    server.models = [{**BIG, "state": "not-loaded"}, {**SMALL, "state": "loaded", "loaded_context_length": 32768}]
    assert registry.resolve().model.name == "small-9b"  # not registered, but usable right away


def test_auto_says_what_is_wrong(server):
    forget_loaded()
    server.models = [{**BIG, "state": "not-loaded"}]
    with pytest.raises(RegistryError, match="no model loaded"):
        build(server, registered(server)).resolve()

    named = build(server, registered(server), role_model="auto:nope")
    assert named.problems() == ["role 'main': 'auto:nope' names an unknown provider"]
    with pytest.raises(RegistryError, match="not in the registry"):
        named.resolve()


def test_auto_survives_a_round_trip_and_validation(server, tmp_path):
    registry = build(server, registered(server))
    registry.save(tmp_path / "models.yaml")
    loaded = Registry.load(tmp_path / "models.yaml")
    assert loaded.roles["main"].model == "auto" and loaded.problems() == []
    assert loaded.resolve().model.name == "big-27b"


def test_an_unreachable_server_is_reported_clearly(server):
    registry = build(server, registered(server))
    server.__exit__()
    forget_loaded()
    with pytest.raises(RegistryError, match="could not list models"):
        registry.resolve()


def two_servers(lmstudio, plain) -> Registry:
    """LM Studio first, then a server with only the OpenAI model list (llama-server, Strata)."""
    providers = {"lmstudio": Provider(name="lmstudio", base_url=lmstudio.base_url, discovery="lmstudio"),
                 "plain": Provider(name="plain", base_url=plain.base_url)}
    models = {"moe": ModelSpec(name="moe", provider="plain", model_id="moe-35b", context_length=131072)}
    return Registry(providers=providers, models=models, roles={"main": RoleSpec(model="auto", thinking=True)})


def test_auto_takes_whichever_local_server_is_up(server):
    with ScriptedLLM(models=[{"id": "moe-35b"}]) as plain:
        registry = two_servers(server, plain)
        assert registry.resolve().model.name == "big-27b"  # both up: registry order, LM Studio first

        forget_loaded()
        server.models = [{**BIG, "state": "not-loaded"}]
        resolved = registry.resolve().model  # LM Studio up with nothing loaded
        assert resolved.name == "moe" and resolved.context_length == 131072

        server.__exit__()
        forget_loaded()
        assert registry.resolve().model.name == "moe"  # LM Studio off


def test_a_server_listing_several_models_says_nothing_about_load_state(server):
    with ScriptedLLM(models=[{"id": "a"}, {"id": "b"}]) as plain:
        server.__exit__()
        forget_loaded()
        with pytest.raises(RegistryError, match="plain has no model loaded"):
            two_servers(server, plain).resolve()


def test_auto_takes_context_and_vision_from_the_openai_list(server):
    entry = {"id": "moe-35b", "v1": {"context_length": 65536, "status": {"value": "loaded"},
                                    "architecture": {"input_modalities": ["text", "image"]}}}
    with ScriptedLLM(models=[entry]) as plain:
        server.__exit__()
        forget_loaded()
        resolved = two_servers(server, plain).resolve().model
        # The registry says 131072 and no vision; the server knows what it was started with.
        assert resolved.name == "moe" and resolved.context_length == 65536 and resolved.vision


def test_a_list_that_reports_load_state_is_believed(server):
    models = [{"id": "other", "v1": {"status": {"value": "unloaded"}}},
              {"id": "moe-35b", "v1": {"status": {"value": "loaded"}, "max_model_len": 32768}}]
    with ScriptedLLM(models=models) as plain:
        server.__exit__()
        forget_loaded()
        resolved = two_servers(server, plain).resolve().model
        assert resolved.name == "moe" and resolved.context_length == 32768


def test_what_the_openai_list_entries_say():
    from familiar.models.discovery import discover
    models = [{"id": "a", "v1": {"meta": {"n_ctx": 8192, "n_ctx_train": 262144}}},
              {"id": "b", "v1": {"meta": {"n_ctx_train": 262144}, "architecture": {"input_modalities": ["text"]}}},
              {"id": "c", "v1": {"status": "not-loaded", "context_length": True}}]
    forget_loaded()
    with ScriptedLLM(models=models) as plain:
        found = {m.id: m for m in discover(Provider(name="plain", base_url=plain.base_url))}
    assert (found["a"].context_length, found["a"].loaded, found["a"].vision) == (8192, None, None)
    assert (found["b"].context_length, found["b"].vision, found["b"].type) == (None, False, "llm")  # training length is not the loaded one
    assert (found["c"].context_length, found["c"].loaded) == (None, False)
