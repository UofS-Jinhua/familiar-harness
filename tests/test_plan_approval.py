"""Optional plan approval (docs/harness-plan.md H2h): the first plan is put to the user once, if someone can answer."""

from fastapi.testclient import TestClient

from familiar.agent import Agent
from familiar.agent.prompts import PLAN_APPROVAL_GO
from familiar.server import create_app
from familiar.server.runner import RunRequest
from familiar.store import Store

PLAN = ("Plan", {"steps": [{"step": "add the parser", "status": "in_progress"},
                           {"step": "add the tests", "status": "pending"}]})
UPDATE = ("Plan", {"update": [{"id": 1, "status": "completed"}, {"id": 2, "status": "completed"}]})
FINISH = ("finish", {"success": True, "summary": "done"})


def run(llm, registry, project, script, **kwargs):
    for call in script:
        llm.add_tool_calls([call])
    events = []
    agent = Agent(registry, project, on_event=events.append, **kwargs)
    result = agent.run("add a parser")
    agent.close()
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    return result, events, results, agent


def notices(events):
    return [e["detail"] for e in events if e["type"] == "rule" and e["rule"] == "plan-approval"]


def test_off_by_default_nothing_is_asked(llm, registry, project):
    asked = []
    _, events, results, _ = run(llm, registry, project, [PLAN, UPDATE, FINISH], asker=lambda q, o: asked.append(q) or "x")
    assert asked == [] and notices(events) == [] and "approved" not in results[0]


def test_go_ahead_is_asked_once_with_the_plan(llm, registry, project):
    asked = []

    def asker(question, options):
        asked.append((question, options))
        return PLAN_APPROVAL_GO

    result, events, results, agent = run(llm, registry, project, [PLAN, UPDATE, FINISH], asker=asker,
                                         plan_approval=True)
    assert result.success and len(asked) == 1
    question, options = asked[0]
    assert "1. [>] add the parser" in question and "2. [ ] add the tests" in question
    assert options == [PLAN_APPROVAL_GO]
    assert "[The user approved this plan.]" in results[0] and "approved" not in results[1]
    assert notices(events) == ["plan approved by the user"] and agent.steers == []


def test_a_change_reaches_the_model_as_the_users_message(llm, registry, project):
    _, events, results, agent = run(llm, registry, project, [PLAN, UPDATE, FINISH], plan_approval=True,
                                    asker=lambda q, o: "  also handle empty input  ")
    assert "asked to change this plan" in results[0]
    second = llm.requests[1]["messages"]
    assert any(m["role"] == "user" and "also handle empty input" in str(m["content"]) for m in second)
    assert [e["text"] for e in events if e["type"] == "steer"] == ["also handle empty input"]
    assert agent.steers == ["also handle empty input"] and notices(events) == ["plan changes asked by the user"]


def test_no_answer_carries_on(llm, registry, project):
    result, events, results, _ = run(llm, registry, project, [PLAN, UPDATE, FINISH], plan_approval=True,
                                     asker=lambda q, o: "")
    assert result.success and "did not answer" in results[0] and notices(events) == ["plan not confirmed: no answer"]


def test_unattended_or_switched_off_never_asks(llm, registry, project, monkeypatch):
    _, events, results, _ = run(llm, registry, project, [PLAN, UPDATE, FINISH], plan_approval=True)  # no asker
    assert notices(events) == [] and "The user" not in results[0]
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    asked = []
    _, events, _, _ = run(llm, registry, project, [PLAN, UPDATE, FINISH], plan_approval=True,
                          asker=lambda q, o: asked.append(q) or PLAN_APPROVAL_GO)
    assert asked == [] and notices(events) == []


def test_the_setting_travels_from_the_page(llm, registry, tmp_path, project):
    assert RunRequest(".", "t").plan_approval is False
    assert RunRequest(".", "t", plan_approval=None).plan_approval is False
    assert RunRequest(".", "t", plan_approval=True).plan_approval is True
    for call in (PLAN, UPDATE, FINISH):
        llm.add_tool_calls([call])
    registry.save()
    store = Store(tmp_path / "plan.db")
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        with client.websocket_connect("/ws?token=token") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(project), "task": "add a parser", "isolate": False,
                          "plan_approval": True})
            for _ in range(300):
                event = ws.receive_json()
                if event["type"] == "question_request":
                    break
            else:
                raise AssertionError("no question arrived")
            assert "add the parser" in event["question"] and event["options"] == [PLAN_APPROVAL_GO]
            ws.send_json({"type": "answer", "id": event["id"], "text": PLAN_APPROVAL_GO})
            for _ in range(300):
                if ws.receive_json()["type"] == "task_finished":
                    break
    store.close()
    assert "[The user approved this plan.]" in str(llm.requests[-1]["messages"])
