"""The user's step_driver setting (docs/harness-plan-appendix.md H48): off by default, FAMILIAR_RULES has the last word.

Real agents against the scripted model; the setting's way from the page is a real run over the WebSocket.
"""

import pytest
from fastapi.testclient import TestClient
from test_plan_rules import rules, run
from test_program_checks import BAD, WRITE_CHECKER, venv  # noqa: F401
from test_step_driver import CLI, GIVE_UP, globs

from familiar.agent.rules import step_driver_on
from familiar.server import create_app
from familiar.server.runner import RunRequest
from familiar.store import Store

# No check the program could run: only the model can say whether the step is done, so the driver asks.
PLAN = ("Plan", {"steps": [{"step": "the report", "status": "in_progress"}, {"step": "the CLI"}]})
SCRIPT = [PLAN, WRITE_CHECKER, BAD, *globs(2), CLI, *globs(1), GIVE_UP]


@pytest.fixture(autouse=True)
def unset_rules(monkeypatch):
    monkeypatch.delenv("FAMILIAR_RULES", raising=False)
    monkeypatch.delenv("LOCALAGENT_RULES", raising=False)


def started(events) -> dict:
    return next(e for e in events if e["type"] == "task_start")


def test_the_setting_turns_the_driver_on_and_the_record_says_so(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, SCRIPT, step_driver=True)
    assert results[5].startswith("Error: not written yet. The plan moves one step at a time")
    assert ("step-driver", "refused") in rules(events)
    assert not any(name == "plan-stale" for name, _ in rules(events))  # one voice, not two
    assert started(events)["step_driver"] is True


def test_without_the_setting_the_record_does_not_mention_it(llm, registry, project):
    _, events, results, _ = run(llm, registry, project, SCRIPT)
    assert not results[5].startswith("Error") and ("plan-stale", "reminded") in rules(events)
    assert "step_driver" not in started(events)


@pytest.mark.parametrize("setting", ["all,-step-driver", "off", "plan-stale,plan-checks,program-checks"])
def test_familiar_rules_keeps_a_comparison_clean_whatever_the_setting(llm, registry, project, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    _, events, results, _ = run(llm, registry, project, SCRIPT, step_driver=True)
    assert not results[5].startswith("Error") and not any(name == "step-driver" for name, _ in rules(events))
    assert ("plan-stale", "reminded") in rules(events) or setting == "off"  # nothing is left without a voice
    assert "step-driver" not in started(events)["harness"].get("rules_enabled", [])


def test_which_settings_turn_it_on():
    assert step_driver_on(True) and not step_driver_on(False)


def test_the_setting_travels_from_the_page(llm, registry, tmp_path, project):
    assert RunRequest(".", "t").step_driver is False
    assert RunRequest(".", "t", step_driver=None).step_driver is False
    for call in SCRIPT:
        llm.add_tool_calls([call])
    registry.save()
    store = Store(tmp_path / "driver.db")
    seen = []
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        assert client.put("/api/settings", json={"step_driver": True}, headers={"Authorization": "Bearer token"}
                          ).json()["step_driver"] is True
        with client.websocket_connect("/ws?token=token") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(project), "task": "t", "isolate": False, "step_driver": True})
            for _ in range(600):
                seen.append(ws.receive_json())
                if seen[-1]["type"] == "task_finished":
                    break
    store.close()
    assert started(seen)["step_driver"] is True
    assert ("step-driver", "refused") in rules(seen)
