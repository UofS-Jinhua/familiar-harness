"""H32: a preference or user memory saved without a Keep must be found in what the user wrote in the task."""

from contextlib import closing

import pytest

from familiar.agent import Agent, ChatSession
from familiar.memory import read_memory, said_by_user
from familiar.store import Store

pytestmark = pytest.mark.usefixtures("facts_wait_for_keep")  # the Keep flow for facts and pointers

TASK = "Inspect the project"
# Measured: written as the user's preference after a run, though the user had never said it.
INVENTED = "用户偏好：避免 curl POST 触发审批，用 Python urllib 代替；taskkill 要按 PID 精确杀"


@pytest.fixture(autouse=True)
def rules(monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,memory-said,carry-steers")


def finish(*memories):
    return ("finish", {"success": True, "summary": "Completed", "remember": list(memories)})


def preference(text, kind="preference"):
    return {"type": kind, "text": text, "scope": "project" if kind == "preference" else "all"}


def run_chat(llm, registry, project, calls, steers=()):
    for call in calls:
        llm.add_tool_calls([call])
    events = []
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False, subtasks=False,
                           model_commit_messages=False)

        def observe(event):
            events.append(event)
            if event["type"] == "tool_call" and event["name"] == "Glob":
                for message in steers:
                    chat.steer(message)
        chat.on_event = observe
        result = chat.run(TASK)
    return result, events


def test_what_the_user_said_while_it_ran_is_saved_at_once(llm, registry, project):
    said = preference("不要用 print 调试")
    result, events = run_chat(llm, registry, project, [("Glob", {"pattern": "*"}), finish(said)],
                              steers=["别再加 print 了，不要用 print 调试"])
    assert result.success and [m["text"] for m in read_memory(project)] == [said["text"]]
    assert not [e for e in events if e["type"] == "rule" and e["rule"] == "memory-said"]


def test_a_lesson_the_model_drew_itself_becomes_a_fact_for_keep(llm, registry, project):
    result, events = run_chat(llm, registry, project, [("Glob", {"pattern": "*"}), finish(preference(INVENTED))])
    assert result.success and read_memory(project) == [] and result.memories == []
    end = next(e for e in events if e["type"] == "finish")
    assert end["remember"] == [{"type": "fact", "text": INVENTED, "scope": "project"}]
    demoted = [e for e in events if e["type"] == "rule" and e["rule"] == "memory-said"]
    assert [e["action"] for e in demoted] == ["demoted"]


def test_a_profile_is_held_to_the_same_words(llm, registry, project):
    profile = preference("Python developer who works on Windows", "user")
    result, _ = run_chat(llm, registry, project, [finish(profile)])
    assert result.remember == [{"type": "fact", "text": profile["text"], "scope": "project"}]


def test_a_reviewers_words_in_a_fix_pass_are_not_the_users(llm, registry, project):
    """A fix pass's task embeds the review findings; only the user's own task and messages count."""
    llm.add_tool_calls([finish(preference("Use logging instead of print"))])
    agent = Agent(registry, project)
    agent.user_task = TASK
    result = agent.run(f"{TASK}\n\nA reviewer found: use logging instead of print.")
    assert result.memories == [] and result.remember[0]["type"] == "fact"


def test_off_it_saves_as_before(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types")
    result, _ = run_chat(llm, registry, project, [finish(preference(INVENTED))])
    assert [m["text"] for m in read_memory(project)] == [INVENTED]


@pytest.mark.parametrize("text,said,traced", [
    ("不要用 print 调试", ["不要用 print 调试"], True),
    ('The user said "用 pytest 跑测试"', ["以后都用 pytest 跑测试"], True),  # a quoted phrase is enough
    ("Prefers small commits", ["please keep commits small"], True),  # a plural and its singular
    (INVENTED, ["做一个全栈餐厅网站：前端、后端、数据库。后端用 Python，写好 README。"], False),
    ("Reply in Chinese", ["用中文回复"], False),  # another language: offered for Keep
    ("Always use the project", ["anything"], False),  # nothing in it says something
])
def test_words_or_a_quote_must_be_the_users(text, said, traced):
    assert said_by_user(text, said) is traced
