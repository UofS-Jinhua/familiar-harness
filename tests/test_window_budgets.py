"""Budgets that grow with a window above 100K (models/window.py), checked on real requests."""

from familiar.agent import Agent
from familiar.agent.loop import HANDOFF_MAX_TOKENS
from familiar.models.window import scaled, window_scale


def test_the_registry_numbers_hold_up_to_100k_and_grow_in_proportion_above():
    assert window_scale(32_768) == window_scale(100_000) == 1.0
    assert scaled(16_384, 100_000) == 16_384
    assert scaled(16_384, 120_064) == 19_712  # 1.2 times, kept to whole 256-token blocks
    assert scaled(13_700, 200_000) == 27_392
    assert scaled(3_000, 1_000_000) == 12_032  # at most four times: a 1M window is not ten times the notes
    assert scaled(0, 1_000_000) == 0  # "no bound" stays no bound


def run(registry, project, task="look around"):
    events = []
    result = Agent(registry, project, on_event=events.append).run(task)
    return result, events


def test_a_local_model_loaded_with_120k_gets_larger_output_and_thinking_budgets(llm, registry, project):
    model = registry.models["test"]
    model.context_length, model.max_output_tokens, model.max_thinking_tokens = 120_064, 16_384, 13_700
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    result, events = run(registry, project)

    assert result.success
    assert llm.requests[0]["max_tokens"] == 19_712
    start = next(e for e in events if e["type"] == "task_start")
    assert start["window_scale"] == 1.2 and start["context_limit"] == 120_064
    assert (start["max_output"], start["max_thinking"]) == (19_712, 16_384)
    assert start["handoff_tokens"] == scaled(HANDOFF_MAX_TOKENS, 120_064) == 3_584


def test_the_handoff_notes_get_more_room_on_a_larger_window(llm, registry, project):
    registry.models["test"].context_length = 200_000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=1_000)
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=150_000)  # past 65% of 200K
    llm.add_text("Done: looked around. Next: nothing; the task is complete and verified. " * 2)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    result, _ = run(registry, project)

    assert result.success and result.sessions == 2
    assert llm.requests[2]["max_tokens"] == 5_888  # the notes request: about twice the 3,000


def test_a_cloud_models_output_cap_is_the_services_own_and_is_not_raised(llm, registry, project):
    registry.providers["scripted"].local = False
    model = registry.models["test"]
    model.context_length, model.max_output_tokens = 1_000_000, 131_072
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    result, events = run(registry, project)

    assert result.success and llm.requests[0]["max_tokens"] == 131_072
    assert next(e for e in events if e["type"] == "task_start")["max_output"] == 131_072


def test_a_window_of_100k_or_less_sends_the_registry_numbers_unchanged(llm, registry, project):
    registry.models["test"].context_length = 100_000
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    run(registry, project)
    assert llm.requests[0]["max_tokens"] == 16_384


def test_the_model_settings_show_the_same_numbers_the_agent_uses():
    """frontend/src/budgets.ts mirrors scaled(): the settings show what will be sent, not what was typed."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    import pytest

    from familiar.models.window import scaled
    from familiar.procutil import quiet

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    budgets = (Path(__file__).resolve().parents[1] / "frontend" / "src" / "budgets.ts").as_uri()
    cases = [(value, context) for value in (0, 1, 1000, 1700, 2048, 3400, 6800, 16384, 32768, 131072)
             for context in (8192, 100_000, 100_001, 120_064, 131_072, 262_144, 400_000, 1_000_000)]
    cases.append((640, 120_000))  # 640 x 1.2 / 256 = 3.0 exactly; and 3.5 below: a tie Python sends to even
    cases.append((1792, 125_000))  # 1792 x 1.25 / 256 = 8.75
    cases.append((896, 125_000))  # 896 x 1.25 / 256 = 4.375
    cases.append((1024, 112_000))  # 1024 x 1.12 / 256 = 4.48
    cases.append((448, 200_000))  # 448 x 2 / 256 = 3.5: a tie, Python rounds to 4 (even)
    cases.append((320, 200_000))  # 320 x 2 / 256 = 2.5: a tie, Python rounds to 2 (even)
    script = (f"const b = await import({json.dumps(budgets)});"
              f"console.log(JSON.stringify({json.dumps(cases)}.map(([v, c]) => b.scaledBudget(v, c))));")
    done = subprocess.run([node, "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script],
                          capture_output=True, text=True, timeout=60, **quiet())
    if done.returncode != 0 and "strip-types" in done.stderr:
        pytest.skip("this node cannot run TypeScript")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [scaled(value, context) for value, context in cases]
