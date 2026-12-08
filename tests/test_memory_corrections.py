"""H9d: one task-level memory reminder, through real model HTTP and persisted task state."""

from contextlib import closing

import pytest

from familiar.agent import Agent, ChatSession
from familiar.agent.rules import default_rules
from familiar.memory import read_memory
from familiar.store import Store

pytestmark = pytest.mark.usefixtures("facts_wait_for_keep")  # the Keep flow for facts and pointers

FINISH = ("finish", {"success": True, "summary": "Completed"})
PREFERENCE = {"type": "preference", "text": "Use logging instead of print for debugging", "scope": "project"}
FACT = {"type": "fact", "text": "The project contains notes.txt", "scope": "project"}
NOTES = "Done: inspected files. Next: complete the task and verify the result. " * 3


@pytest.fixture(autouse=True)
def rules(monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-from-corrections,memory-types,carry-steers")


def queue(llm, *calls):
    for call in calls:
        llm.add_tool_calls([call])


def reminders(events):
    return [event for event in events if event["type"] == "rule" and event["rule"] == "memory-from-corrections"]


def session(registry, project, store, events, *, messages=(), **options):
    chat = ChatSession(registry, project, store=store, isolate=False, subtasks=False,
                       model_commit_messages=False, **options)

    def observe(event):
        events.append(event)
        if event["type"] == "tool_call" and event["name"] == "Glob":
            for message in messages:
                chat.steer(message)

    chat.on_event = observe
    return chat


def test_steer_reminds_once_and_an_unchanged_second_finish_is_accepted(llm, registry, project):
    queue(llm, ("Glob", {"pattern": "*"}), FINISH, FINISH)
    events = []
    with closing(Store()) as store:
        chat = session(registry, project, store, events, messages=[PREFERENCE["text"]])
        result = chat.run("Inspect the project")
        saved = store.events(chat.task_id)
    assert result.success and result.steps == 3
    prompt = llm.requests[2]["messages"][-1]["content"]
    assert PREFERENCE["text"] in prompt and "call finish again unchanged" in prompt
    assert [event["action"] for event in reminders(saved)] == ["reminded"]
    assert read_memory(project) == []


@pytest.mark.parametrize("steer,success,remember,expected", [
    (True, True, [PREFERENCE], False),
    (False, True, [], False),
    (True, False, [], False),
    (True, True, [{"type": "user", "text": "Python developer"}], True),
])
def test_trigger_conditions(llm, registry, project, steer, success, remember, expected):
    ending = ("finish", {"success": success, "summary": "Completed", "remember": remember})
    queue(llm, ("Glob", {"pattern": "*"}), ending)
    if expected:
        queue(llm, ending)
    events = []
    with closing(Store()) as store:
        chat = session(registry, project, store, events, messages=["Use logging"] if steer else [])
        assert chat.run("Inspect").success == success
    assert len(reminders(events)) == int(expected)


@pytest.mark.parametrize("guidance,mode", [("light", "code"), ("standard", "research"), ("strict", "write")])
def test_all_project_modes_and_light_guidance(llm, registry, project, guidance, mode):
    registry.models["test"].guidance = guidance
    queue(llm, FINISH, FINISH)
    events = []
    agent = Agent(registry, project, mode=mode, on_event=events.append)
    agent.steer("Use logging")
    assert agent.run("Inspect").success
    assert len(reminders(events)) == 1


@pytest.mark.parametrize("role,mode", [("subagent", "code"), ("reviewer", "code"), ("main", "reader"), ("main", "chat")])
def test_helpers_readers_and_chat_have_no_reminder(llm, registry, project, role, mode):
    queue(llm, FINISH)
    events = []
    agent = Agent(registry, project, role=role, mode=mode, on_event=events.append)
    agent.steer("Use logging")
    assert agent.run("Inspect").success
    assert not reminders(events)
    finish = next(tool for tool in llm.requests[0]["tools"] if tool["function"]["name"] == "finish")
    assert "remember" not in finish["function"]["parameters"]["properties"]


@pytest.mark.parametrize("kind", ["final", "step"])
def test_review_findings_remind_with_only_the_count(llm, registry, project, monkeypatch, kind):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-from-corrections,memory-types,step-review,checkpoints")
    finding = "1. notes.txt contains a private defect.\n2. notes.txt misses another private case."
    write = ("Write", {"file_path": "notes.txt", "content": "new notes\n"})
    bad_review = ("finish", {"success": False, "summary": finding})
    if kind == "step":
        queue(llm, ("Plan", {"steps": [{"step": "Write notes"}]}), write,
              ("Plan", {"update": [{"id": 1, "status": "completed"}]}), bad_review)
    else:
        queue(llm, write, FINISH, bad_review)
    queue(llm, FINISH, FINISH)
    if kind == "final":
        queue(llm, FINISH)  # second review
    events = []
    with closing(Store()) as store:
        chat = session(registry, project, store, events, review=kind == "final",
                       step_review="on" if kind == "step" else "off")
        assert chat.run("Write notes").success
        assert len(reminders(store.events(chat.task_id))) == 1
    refusals = [message["content"] for request in llm.requests for message in request["messages"]
                if message["role"] == "tool" and message["content"].startswith("Error: finish rejected. This task")]
    assert refusals and all("Review found 2 issue(s)." in text for text in refusals)
    assert all("private defect" not in text and "private case" not in text for text in refusals)


@pytest.mark.parametrize("reminded", [False, True])
def test_handoff_keeps_both_reminded_and_not_yet_reminded_states(llm, registry, project, reminded):
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([FINISH if reminded else ("Glob", {"pattern": "*.txt"})], prompt_tokens=800)
    llm.add_text(NOTES)
    queue(llm, FINISH)
    if not reminded:
        queue(llm, FINISH)
    events = []
    with closing(Store()) as store:
        chat = session(registry, project, store, events, messages=["Use logging"])
        result = chat.run("Inspect")
    assert result.success and result.sessions == 2
    assert len(reminders(events)) == 1
    request = llm.requests[2 if reminded else 4]
    assert any(message["content"].startswith("Error: finish rejected. This task")
               for message in request["messages"] if message["role"] == "tool")


@pytest.mark.parametrize("reminded", [False, True])
def test_continue_restores_reminder_state_from_the_store(llm, registry, project, reminded):
    queue(llm, ("Glob", {"pattern": "*"}), FINISH if reminded else ("Glob", {"pattern": "*.txt"}))
    llm.add_text(NOTES)
    events = []
    with closing(Store()) as store:
        first = session(registry, project, store, events, messages=["Use logging"], max_steps=2, step_extension="off")
        assert first.run("Inspect").reason == "max_steps"
        task = store.tasks(first.chat_id)[0]
        if reminded:
            assert task.state["memory_corrections"] == {"review_issues": 0, "reminded": True}
        queue(llm, FINISH)
        if not reminded:
            queue(llm, FINISH)
        second = session(registry, project, store, events, chat_id=first.chat_id)
        assert second.run("ignored", continues=task.id).success
    assert len(reminders(events)) == 1


def test_continue_keeps_review_findings_without_any_steer(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-from-corrections,memory-types,step-review,checkpoints")
    queue(llm, ("Plan", {"steps": [{"step": "Write notes"}]}),
          ("Write", {"file_path": "notes.txt", "content": "notes\n"}),
          ("Plan", {"update": [{"id": 1, "status": "completed"}]}),
          ("finish", {"success": False, "summary": "1. First defect.\n2. Second defect."}))
    llm.add_text(NOTES)
    events = []
    with closing(Store()) as store:
        first = session(registry, project, store, events, max_steps=3, step_review="on", step_extension="off")
        assert first.run("Write notes").reason == "max_steps"
        task = store.tasks(first.chat_id)[0]
        assert task.state["memory_corrections"] == {"review_issues": 2, "reminded": False}
        queue(llm, FINISH, FINISH)
        second = session(registry, project, store, events, chat_id=first.chat_id, step_review="off")
        assert second.run("ignored", continues=task.id).success
    assert len(reminders(events)) == 1
    assert "Review found 2 issue(s)." in llm.requests[-1]["messages"][-1]["content"]


def test_legacy_memory_schema_has_no_preference_reminder(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-from-corrections")
    queue(llm, ("finish", {"success": True, "summary": "Completed", "remember": ["A project fact"]}))
    events = []
    agent = Agent(registry, project, on_event=events.append)
    agent.steer("Use logging")
    result = agent.run("Inspect")
    assert result.success and result.remember == ["A project fact"]
    assert not reminders(events)


def test_interrupted_reminder_survives_continue_without_other_state_features(llm, registry, project):
    queue(llm, ("Glob", {"pattern": "*"}), FINISH)
    events = []
    with closing(Store()) as store:
        first = session(registry, project, store, events, messages=["Use logging"])
        observe = first.on_event

        def interrupt(event):
            observe(event)
            if event["type"] == "rule" and event["rule"] == "memory-from-corrections":
                raise KeyboardInterrupt

        first.on_event = interrupt
        with pytest.raises(KeyboardInterrupt):
            first.run("Inspect")
        task = store.tasks(first.chat_id)[0]
        assert task.reason == "interrupted" and task.state["memory_corrections"]["reminded"]
        queue(llm, FINISH)
        second = session(registry, project, store, events, chat_id=first.chat_id)
        assert second.run("ignored", continues=task.id).success
    assert len(reminders(events)) == 1 and len(llm.requests) == 3


def test_plan_open_refuses_first_without_consuming_the_memory_reminder(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-from-corrections,memory-types,plan-open")
    queue(llm, ("Plan", {"steps": [{"step": "Inspect"}]}), FINISH, FINISH, FINISH)
    events = []
    agent = Agent(registry, project, on_event=events.append)
    agent.steer("Use logging")
    assert agent.run("Inspect").success
    assert [(event["rule"], event["action"]) for event in events if event["type"] == "rule"] == [
        ("plan-open", "refused"), ("memory-from-corrections", "reminded")]
    names = [rule.name for rule in default_rules()]
    plan_open = names.index("plan-open")
    assert names[plan_open:plan_open + 3] == ["plan-open", "citations", "memory-from-corrections"]


def test_only_the_three_latest_steers_each_cut_to_200_characters(llm, registry, project):
    messages = [f"message {index}: " + "字" * 250 for index in range(5)]
    queue(llm, ("Glob", {"pattern": "*"}), FINISH, FINISH)
    with closing(Store()) as store:
        assert session(registry, project, store, [], messages=messages).run("Inspect").success
    prompt = llm.requests[2]["messages"][-1]["content"]
    assert "message 0" not in prompt and "message 1" not in prompt
    assert [line.removeprefix("User message: ") for line in prompt.splitlines() if line.startswith("User message:")] == [
        message[:200] for message in messages[-3:]]


def test_unattended_second_finish_saves_preference_but_keeps_fact_in_event(llm, registry, project):
    queue(llm, ("Glob", {"pattern": "*"}), FINISH,
          ("finish", {"success": True, "summary": "Completed", "remember": [PREFERENCE, FACT]}))
    with closing(Store()) as store:
        chat = session(registry, project, store, [], messages=[PREFERENCE["text"]])
        assert chat.run("Inspect").success
        assert read_memory(project) == [PREFERENCE]
        finish = next(event for event in store.events(chat.task_id) if event["type"] == "finish")
        assert finish["remember"] == [FACT]


def test_disabling_the_rule_preserves_requests_and_events(llm, registry, project, monkeypatch):
    results = []
    for baseline in (True, False):
        monkeypatch.setenv("FAMILIAR_RULES", "memory-types")
        queue(llm, ("Glob", {"pattern": "*"}), FINISH)
        events = []
        agent = Agent(registry, project, on_event=events.append)
        if baseline:
            # The original gates, with the new rule absent altogether.
            agent.rules.rules = [rule for rule in default_rules() if rule.builtin]
        agent.steer("Use logging")
        assert agent.run("Inspect").success
        assert not reminders(events)
        results.append(llm.requests[-2:])
        assert not any(event["type"] == "rule" for event in events)
    assert results[0] == results[1]
