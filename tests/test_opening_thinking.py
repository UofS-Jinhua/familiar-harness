"""Opening thought bounds as observed on actual agent requests."""

from dataclasses import replace

import pytest

from familiar.agent import Agent
from familiar.agent.loop import MIN_RETRY_THINKING, Resume
from familiar.models.registry import Registry
from familiar.models.window import scaled
from test_eval_e2e import eval_e2e

WINDOW = 120_064
NORMAL = 8_192
OPENING = 4_096


@pytest.fixture
def agent_run(registry, project):
    model = registry.models["test"]
    model.context_length = WINDOW
    model.max_thinking_tokens = NORMAL
    model.opening_thinking_tokens = OPENING
    events = []
    agent = Agent(registry, project, on_event=events.append)
    try:
        yield agent, events
    finally:
        agent.close()


def bounds(events):
    return [event["thinking_bound"] for event in events if event["type"] == "usage"]


def finish(llm):
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])


@pytest.mark.parametrize("opening", [OPENING, 0])
def test_opening_ends_at_the_first_tool_dispatch(llm, agent_run, opening):
    agent, events = agent_run
    agent.resolved.model.opening_thinking_tokens = opening
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    finish(llm)
    assert agent.run("Look around").success
    assert bounds(events) == [scaled(opening or NORMAL, WINDOW), scaled(NORMAL, WINDOW)]


def test_cut_off_before_the_first_tool_halves_the_opening_bound(llm, agent_run):
    agent, events = agent_run
    llm.add_cut_off("Reviewing the task" * 20)
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    finish(llm)
    assert agent.run("Look around").success
    opening = scaled(OPENING, WINDOW)
    assert bounds(events) == [opening, max(MIN_RETRY_THINKING, opening // 2), scaled(NORMAL, WINDOW)]


def test_continue_uses_the_normal_bound_from_the_first_request(llm, agent_run):
    agent, events = agent_run
    finish(llm)
    assert agent.run("Look around", resume=Resume(notes="Finish the task.")).success
    assert bounds(events) == [scaled(NORMAL, WINDOW)]


def test_second_run_on_the_agent_uses_the_normal_bound(llm, agent_run):
    agent, events = agent_run
    finish(llm)
    finish(llm)
    assert agent.run("Look around").success
    assert agent.run("Address the review").success
    assert bounds(events) == [scaled(OPENING, WINDOW), scaled(NORMAL, WINDOW)]


@pytest.mark.parametrize("override,expected", [(None, 2048), (0, 0), (OPENING, OPENING)])
def test_eval_home_records_the_main_models_opening_setting(tmp_path, registry, override, expected):
    model = registry.models["test"]
    model.opening_thinking_tokens = 2048
    registry.models["review"] = replace(model, name="review", opening_thinking_tokens=1024)
    registry.save()

    home = tmp_path / "run-home"
    assert eval_e2e.make_home(home, "test", "review", "off", override) == ("test", "review", expected)
    copied = Registry.load(home / "models.yaml")
    assert copied.models["test"].opening_thinking_tokens == expected
    assert copied.models["review"].opening_thinking_tokens == 1024
    assert Registry.load().models["test"].opening_thinking_tokens == 2048
