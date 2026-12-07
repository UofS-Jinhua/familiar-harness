"""The Monitor's numbers: what servers report beside usage, the cache share LM Studio leaves out, DeepSeek's
off-peak price, and the per-model totals over a project's stored steps."""

import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from familiar.agent import Agent
from familiar.agent.chat import ChatSession
from familiar.models.presets import price_factor
from familiar.models.registry import Provider
from familiar.monitor import monitor, usage_stats
from familiar.server.app import create_app
from familiar.store import Store


def call(name, args, usage, **extra):
    """A streamed tool call whose last chunk carries *usage* and whatever else the server adds (*extra*)."""
    return [
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                                                              "function": {"name": name, "arguments": json.dumps(args)}}]},
                      "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": usage, **extra},
    ]


def usages(registry, project, store=None):
    events = []
    Agent(registry, project, on_event=events.append).run("look around")
    return [e for e in events if e["type"] == "usage"]


def test_lm_studio_draft_counts_and_an_estimated_cache_share(llm, registry, project):
    """LM Studio reports its MTP drafts in `stats` but not what it took from cache: that is the last prompt."""
    stats = {"total_draft_tokens_count": 40, "accepted_draft_tokens_count": 30, "rejected_draft_tokens_count": 10}
    llm.add_stream(call("Glob", {"pattern": "*"}, {"prompt_tokens": 5_000, "completion_tokens": 50}, stats=stats))
    llm.add_stream(call("finish", {"success": True, "summary": "done"},
                        {"prompt_tokens": 7_000, "completion_tokens": 20}, stats=stats))

    first, second = usages(registry, project)

    assert (first["draft_tokens"], first["draft_accepted"]) == (40, 30)
    assert first["cached_tokens"] == 0 and not first["cache_estimated"]
    assert first["prefill_tokens_per_second"] is None  # unknown share cached at a session's start: no rate
    assert second["cached_tokens"] == 5_000 and second["cache_estimated"]
    assert second["prefill_tokens_per_second"] is not None  # 2,000 new tokens over the time to first token
    assert second["local"] is True


def test_llama_cpp_timings_give_the_cache_share_and_the_prefill_speed(llm, registry, project):
    timings = {"cache_n": 4_000, "prompt_n": 2_000, "prompt_ms": 4_000.0, "draft_n": 10, "draft_n_accepted": 7}
    llm.add_stream(call("finish", {"success": True, "summary": "done"},
                        {"prompt_tokens": 6_000, "completion_tokens": 20}, timings=timings))

    (step,) = usages(registry, project)

    assert step["cached_tokens"] == 4_000 and not step["cache_estimated"]
    assert step["prefill_tokens_per_second"] == 500.0
    assert (step["draft_tokens"], step["draft_accepted"]) == (10, 7)


def test_a_cloud_servers_own_cache_count_is_used_and_never_estimated(llm, registry, project):
    registry.providers["scripted"].local = False
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=3_000, cached_tokens=0)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], prompt_tokens=4_000, cached_tokens=2_900)
    first, second = usages(registry, project)
    assert first["cached_tokens"] == 0 and second["cached_tokens"] == 2_900
    assert not first["cache_estimated"] and not second["cache_estimated"] and second["local"] is False


def test_deepseek_charges_half_outside_its_peak_hours():
    deepseek = Provider(name="deepseek", base_url="https://api.deepseek.com/v1")
    other = Provider(name="other", base_url="https://example.com/v1")
    at = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731
    assert price_factor(deepseek, at(2026, 10, 21, 2, 30)) == 1.0  # Wednesday 02:30 UTC: peak
    assert price_factor(deepseek, at(2026, 10, 21, 7, 0)) == 1.0
    assert price_factor(deepseek, at(2026, 10, 21, 5, 0)) == 0.5  # between the two peak blocks
    assert price_factor(deepseek, at(2026, 10, 21, 10, 0)) == 0.5
    assert price_factor(deepseek, at(2026, 10, 24, 2, 30)) == 0.5  # Saturday
    assert price_factor(other, at(2026, 10, 24, 2, 30)) == 1.0


def test_a_projects_steps_add_up_per_model_weighted_by_tokens(llm, registry, project, tmp_path):
    store = Store(tmp_path / "m.db")
    stats = {"total_draft_tokens_count": 100, "accepted_draft_tokens_count": 60}
    llm.add_stream(call("Glob", {"pattern": "*"}, {"prompt_tokens": 2_000, "completion_tokens": 100}, stats=stats))
    llm.add_stream(call("finish", {"success": True, "summary": "done"},
                        {"prompt_tokens": 4_000, "completion_tokens": 100}, stats=stats))
    assert ChatSession(registry, project, store=store, isolate=False).run("look around").success
    other = tmp_path / "elsewhere"
    other.mkdir()
    llm.add_stream(call("finish", {"success": True, "summary": "done"}, {"prompt_tokens": 1_000, "completion_tokens": 5}))
    assert ChatSession(registry, other, store=store, isolate=False).run("look around").success

    view = monitor(store, str(project))

    (model,) = view["models"]
    assert view["steps"] == 2 and model["steps"] == 2 and model["local"]
    assert model["draft_acceptance"] == 0.6
    # Step 1 is a session's start (its cache share unknown, so left out); step 2 took the 2,000 before it.
    assert model["cache_hit"] == 2_000 / 4_000 and model["cache_estimated"]
    assert model["prompt_tokens"] == 6_000 and model["completion_tokens"] == 200
    assert view["all_models"][0]["steps"] == 3
    assert view["spend"] == {"project": 0.0, "today": 0.0, "last_30_days": 0.0, "all": 0.0}
    store.close()


def test_cloud_spending_is_totalled_for_the_project_today_and_overall(llm, registry, project, tmp_path):
    store = Store(tmp_path / "m.db")
    model = registry.models["test"]
    registry.providers["scripted"].local = False
    model.price_input, model.price_output = 1.0, 2.0
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], prompt_tokens=1_000_000)
    assert ChatSession(registry, project, store=store, isolate=False).run("look around").success

    registry.save()
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        view = client.get("/api/monitor", params={"work_dir": str(project)},
                          headers={"Authorization": "Bearer t0ken"}).json()

    cost = 1.0 + 20 * 2.0 / 1_000_000  # a million prompt tokens, 20 out, none cached
    assert abs(view["spend"]["project"] - cost) < 1e-9 and abs(view["spend"]["today"] - cost) < 1e-9
    assert view["models"][0]["local"] is False and view["models"][0]["cache_hit"] == 0.0
    store.close()


def test_each_step_says_what_its_prompt_is_made_of_and_the_parts_add_up(llm, registry, project):
    """The parts are estimates scaled to the server's count: they sum to the prompt, and the tool's output shows up
    as tool results only from the step after it ran."""
    (project / "AGENTS.md").write_text("Always answer in haiku.\n" * 40, encoding="utf-8")
    (project / "big.txt").write_text("a line of text in a file\n" * 400, encoding="utf-8")
    llm.add_tool_calls([("Read", {"file_path": "big.txt"})], prompt_tokens=9_000)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], prompt_tokens=12_000)

    first, second = usages(registry, project)

    assert sum(first["context_parts"].values()) == 9_000 and sum(second["context_parts"].values()) == 12_000
    assert {"system", "rules", "tools", "task"} <= first["context_parts"].keys()
    assert "tool" not in first["context_parts"] and "assistant" not in first["context_parts"]
    assert second["context_parts"]["tool"] > second["context_parts"]["rules"] > 0
    assert second["context_parts"]["assistant"] > 0


def test_usage_over_a_range_splits_input_and_buckets_it_by_hour_or_day():
    """Totals, a series with one bucket per local day or hour (empty ones included), only the range's steps."""
    now = datetime(2026, 11, 27, 15, 0).timestamp()
    rows = [(now - 3 * 86400, {"prompt_tokens": 2_000, "cached_tokens": 1_500, "completion_tokens": 20, "cost": 0.1}),
            (now - 3600, {"prompt_tokens": 4_000, "cached_tokens": 3_000, "completion_tokens": 40, "cost": 0.2}),
            (now - 60, {"prompt_tokens": 1_000, "cached_tokens": 900, "cache_estimated": True, "completion_tokens": 5})]
    week_start = datetime(2026, 11, 21).timestamp()

    week = usage_stats(rows, week_start, now, False, lambda e: False)
    today = usage_stats(rows[1:], datetime(2026, 11, 27).timestamp(), now, True, lambda e: False)

    # An estimated cache share (LM Studio) is not counted as read from cache.
    assert week["totals"]["steps"] == 3 and week["totals"]["fresh"] == 2_500 and week["totals"]["cached"] == 4_500
    assert week["totals"]["tokens"] == 7_065 and abs(week["totals"]["cost"] - 0.3) < 1e-9
    assert week["bucket"] == "day" and len(week["series"]) == 7
    assert [b["steps"] for b in week["series"]] == [0, 0, 0, 1, 0, 0, 2]
    assert today["bucket"] == "hour" and len(today["series"]) == 16 and today["series"][14]["cached"] == 3_000


def test_the_monitor_endpoint_takes_a_range_and_a_scope(llm, registry, project, tmp_path):
    store = Store(tmp_path / "m.db")
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], prompt_tokens=3_000)
    assert ChatSession(registry, project, store=store, isolate=False).run("look around").success
    registry.save()
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        get = lambda **q: client.get("/api/monitor", params={"work_dir": str(tmp_path / "other"), **q},
                                     headers={"Authorization": "Bearer t0ken"}).json()["usage"]
        assert get(period="today")["totals"]["steps"] == 0
        everything = get(period="today", scope="all")
    assert everything["totals"]["steps"] == 1 and everything["totals"]["fresh"] == 3_000
    assert everything["models"][0]["steps"] == 1 and everything["bucket"] == "hour"
    store.close()
