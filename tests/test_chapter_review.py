"""Editorial review through real files, HTTP, settings and the task budget."""

import io
import json
from contextlib import closing

import pytest
from rich.console import Console
from test_chapter_writing import FINISH, manuscript, summary

from familiar.agent import Agent
from familiar.agent.budget import Budget
from familiar.agent.chapter_review import FACTS_SYSTEM, PROSE_SYSTEM, parse_findings
from familiar.agent.chat import ChatSession
from familiar.cli.render import TerminalRenderer
from familiar.models.registry import RoleSpec
from familiar.server.runner import RunRequest
from familiar.store import Store

TEXT = "# Chapter 1\nMara is ten.\nShe understood the meaning of everything.\n"
FACT = {"line": 2, "quote": "Mara is ten.", "conflict": "Mara is twenty.", "source": "characters.md"}
PROSE = {"line": 3, "quote": "She understood the meaning of everything.", "reason": "Explains the meaning for the reader."}


def draft(llm):
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": TEXT}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)})])


def reviews(llm, facts=None, prose=None):
    llm.add_text(json.dumps([FACT] if facts is None else facts))
    llm.add_text(json.dumps([PROSE] if prose is None else prose))


def test_review_materials_feedback_once_and_budget(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review")
    manuscript(project)
    registry.models["test"].price_input = 1
    registry.models["test"].price_output = 2
    registry.models["test"].max_output_tokens = 6000
    registry.roles["reviewer"] = RoleSpec(model="test", thinking=False)
    draft(llm)
    reviews(llm)
    llm.add_tool_calls([("Edit", {"file_path": "01-one.md", "old_string": "Mara is ten.",
                                  "new_string": "Mara is twenty."})])
    llm.add_tool_calls([FINISH])
    events = []
    budget = Budget(1)
    with closing(Agent(registry, project, mode="write", chapter_review="on", task_budget=budget,
                       on_event=events.append)) as agent:
        result = agent.run("Write one chapter")
    assert result.success and len(llm.requests) == 5
    for request, system in zip(llm.requests[1:3], (FACTS_SYSTEM, PROSE_SYSTEM)):
        assert request["messages"][0]["content"] == system
        assert "tools" not in request
        assert request["max_tokens"] == 6000
        material = request["messages"][1]["content"]
        assert "L1: # Chapter 1\nL2: Mara is ten.\nL3: She understood" in material
        assert "Mara: keeper." in material and summary(1) in material
        assert "Setting: the station." in material and "Card 1" in material and "Card 2" not in material
    messages = llm.requests[3]["messages"]
    feedback = messages[-1]["content"]
    assert feedback.startswith("Chapter editorial review")
    assert feedback.index("Facts:") < feedback.index("Prose:")
    assert "L2: Mara is ten. — Mara is twenty." in feedback
    assert "Use only Edit" in feedback and "without explaining" in feedback
    assert messages[:-1] == llm.requests[0]["messages"] + [
        llm.requests[3]["messages"][-4], llm.requests[3]["messages"][-3], llm.requests[3]["messages"][-2]]
    event, = [e for e in events if e["type"] == "chapter_review"]
    assert event["chapter"] == 1 and event["work"] == "." and event["model"] == "test"
    assert event["facts"]["findings"] == [FACT] and event["prose"]["findings"] == [PROSE]
    assert event["cost"] == pytest.approx(0.00024)
    assert budget.spent == pytest.approx(0.00066)
    assert result.total_tokens == 580
    output = io.StringIO()
    TerminalRenderer(Console(file=output, width=120))(event)
    assert output.getvalue().strip() == "review ch1: 1 fact, 1 prose"


@pytest.mark.parametrize("setting,cloud,expected", [("auto", False, False), ("auto", True, True),
                                                   ("on", False, True), ("off", True, False)])
def test_settings_cloud_and_empty_findings_preserve_conversation(llm, registry, project, monkeypatch,
                                                               setting, cloud, expected):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review")
    manuscript(project)
    registry.providers["scripted"].local = not cloud
    draft(llm)
    if expected:
        reviews(llm, [], [])
    llm.add_tool_calls([FINISH])
    events = []
    with closing(Agent(registry, project, mode="write", chapter_review=setting, on_event=events.append)) as agent:
        assert agent.run("Write").success
    assert len(llm.requests) == (4 if expected else 2)
    assert not any("Chapter editorial review" in str(m) for m in llm.requests[-1]["messages"])
    assert len([e for e in events if e["type"] == "chapter_review"]) == int(expected)


def test_bad_json_records_error_without_retry(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review")
    manuscript(project)
    draft(llm)
    llm.add_text("not JSON")
    llm.add_text('[{"line": "2", "quote": "x", "reason": "y"}]')
    llm.add_tool_calls([FINISH])
    events = []
    with closing(Agent(registry, project, mode="write", chapter_review="on", on_event=events.append)) as agent:
        assert agent.run("Write").success
    assert len(llm.requests) == 4
    event, = [e for e in events if e["type"] == "chapter_review"]
    assert event["facts"]["error"] and event["prose"]["error"]
    assert event["facts"]["count"] == event["prose"]["count"] == 0


def test_waits_for_prose_revision_then_delays_chapter_session(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review,prose-check,chapter-sessions")
    manuscript(project)
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": TEXT + "不禁。"}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)})])
    llm.add_tool_calls([("Read", {"file_path": "01-one.md"})])
    reviews(llm)
    llm.add_tool_calls([("Read", {"file_path": "summary.md"})])
    llm.add_tool_calls([FINISH])
    events = []
    with closing(Agent(registry, project, mode="write", chapter_sessions=True, chapter_review="on",
                       on_event=events.append)) as agent:
        result = agent.run("Write")
    assert result.success and result.sessions == 2
    review_index = next(i for i, e in enumerate(events) if e["type"] == "chapter_review")
    switch_index = next(i for i, e in enumerate(events) if e["type"] == "chapter_session")
    assert len([e for e in events[:review_index] if e["type"] == "step_start"]) == 2
    assert len([e for e in events[:switch_index] if e["type"] == "step_start"]) == 3


def test_finish_in_draft_batch_keeps_prose_and_editorial_revision_opportunities(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review,prose-check")
    manuscript(project)
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": TEXT + "不禁。"}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)}), FINISH])
    llm.add_tool_calls([FINISH])
    reviews(llm)
    llm.add_tool_calls([FINISH])
    with closing(Agent(registry, project, mode="write", chapter_review="on")) as agent:
        assert agent.run("Write").success
    assert len(llm.requests) == 5
    assert llm.requests[2]["messages"][0]["content"] == FACTS_SYSTEM
    assert llm.requests[-1]["messages"][-1]["content"].startswith("Chapter editorial review")


def test_incomplete_and_existing_chapters_are_not_reviewed(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review")
    manuscript(project)
    (project / "01-one.md").write_text(TEXT, encoding="utf-8")
    llm.add_tool_calls([("Write", {"file_path": "02-two.md", "content": "A new chapter without summary."}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)})])
    llm.add_tool_calls([FINISH])
    with closing(Agent(registry, project, mode="write", chapter_review="on")) as agent:
        assert agent.run("Write").success
    assert len(llm.requests) == 2


@pytest.mark.parametrize("value,expected", [(None, "auto"), ("bad", "auto"), ("on", "on"), ("off", "off")])
def test_normalized_request(value, expected):
    assert RunRequest(".", "task", chapter_review=value).chapter_review == expected


@pytest.mark.parametrize("bad", ['{}', '[1]', '[{"line":true}]', 'null', '[{"line":0}]'])
def test_json_boundary(bad):
    assert parse_findings(bad, "facts", 3)["error"]


def test_chat_never_reviews(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review")
    manuscript(project)
    draft(llm)
    llm.add_tool_calls([FINISH])
    with closing(Agent(registry, project, mode="chat", chapter_review="on")) as agent:
        assert agent.run("Write").success
    assert len(llm.requests) == 2


def test_cli_setting_and_stored_events(llm, registry, project, monkeypatch):
    from familiar.cli.main import main

    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review")
    manuscript(project)
    registry.save()
    with closing(Store()) as store:
        store.save_settings({"chapter_review": "on"})
    draft(llm)
    reviews(llm, [], [])
    llm.add_tool_calls([FINISH])
    assert main(["run", "-w", str(project), "--mode", "write", "--yes", "Write"]) == 0
    with closing(Store()) as store:
        task = store.finished_tasks(work_dir=project)[-1]
        assert len([e for e in store.events(task.id) if e["type"] == "chapter_review"]) == 1


@pytest.mark.parametrize("boundary", ["web", "peer"])
def test_web_and_peer_carry_setting(world, llm, registry, project, tmp_path, monkeypatch, boundary):
    from fastapi.testclient import TestClient
    from familiar.server import create_app
    from test_peer import DESKTOP, H, acting_app, wait_idle
    from test_server import wait_for

    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review")
    registry.save()
    manuscript(project)
    draft(llm)
    reviews(llm, [], [])
    llm.add_tool_calls([FINISH])
    with closing(Store(tmp_path / "web.db")) as store:
        if boundary == "peer":
            llm.add_text("Chapter writing")
            store.save_settings({"chapter_review": "on", "agent_mode": "write"})
            app, runner = acting_app(store, registry, project)
            with TestClient(app, client=(DESKTOP, 50000)) as client:
                assert client.post("/peer/run", headers=H,
                                   json={"folder": str(project), "task": "Write"}).status_code == 200
                wait_idle(runner)
        else:
            with TestClient(create_app("token", store=store, static_dir=None)) as client:
                with client.websocket_connect("/ws?token=token") as ws:
                    ws.receive_json()
                    ws.send_json({"type": "run", "work_dir": str(project), "task": "Write", "mode": "write",
                                  "chapter_review": "on"})
                    ended, _ = wait_for(ws, "task_finished")
                    assert ended["success"]
        task = store.finished_tasks(work_dir=project)[-1]
        assert len([e for e in store.events(task.id) if e["type"] == "chapter_review"]) == 1


def test_budget_limit_stops_second_review_and_author(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-review")
    manuscript(project)
    registry.models["test"].price_input = 1
    registry.models["test"].price_output = 2
    draft(llm)
    llm.add_text("[]")
    llm.add_text("The task stops here with its chapter saved and its continuity summary on disk for the next run.")
    events = []
    with closing(Agent(registry, project, mode="write", chapter_review="on", task_budget=Budget(.0002),
                       on_event=events.append)) as agent:
        result = agent.run("Write")
    assert result.reason == "budget"
    event, = [e for e in events if e["type"] == "chapter_review"]
    assert "budget" in event["prose"]["error"]
    assert len(llm.requests) == 3  # author, facts, handoff; no prose or further author request
