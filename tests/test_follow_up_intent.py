"""A follow-up in a code chat with earlier tasks says to answer a question or an idea, not build it (prompts.py).

Measured on 14 follow-ups to a finished voxel palace: all three ideas or doubts were built at once. The note goes in
the follow-up's first message, not the system prompt, so a first task, the cache prefix and the paper's runs keep
what they had.
56 runs later, discussion answers took 25 steps on average (one built a benchmark page for 8 minutes) and a made-up
error was searched for until the step cap in 5 of 5, so the note also bounds the checking and says when to stop.
"""

import pytest

from familiar.agent import ChatSession
from familiar.agent.prompts import FOLLOW_UP_INTENT
from familiar.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "chat.db")
    yield s
    s.close()


DONE = [("finish", {"success": True, "summary": "made notes.md"})]


def two_tasks(llm, registry, project, store, **options):
    chat = ChatSession(registry, project, store=store, **options)
    llm.add_tool_calls(DONE)
    chat.run("make notes.md")
    llm.add_tool_calls([("finish", {"success": True, "summary": "the title is set in notes.md"})])
    chat.run("would a title look good?")
    return [r["messages"][1]["content"] for r in llm.requests], [r["messages"][0]["content"] for r in llm.requests]


def test_a_follow_up_in_a_code_chat_is_told_to_answer_ideas(llm, registry, project, store):
    (first, second), (system_one, system_two) = two_tasks(llm, registry, project, store)
    assert FOLLOW_UP_INTENT not in first
    assert FOLLOW_UP_INTENT in second
    assert second.index("Earlier tasks in this chat") < second.index(FOLLOW_UP_INTENT) < second.index("# Task (work on it now)")
    assert "made notes.md" in second and system_one == system_two  # the system prompt stays byte for byte


def test_the_note_bounds_checking_and_says_when_to_stop_searching():
    assert "one or two light checks" in FOLLOW_UP_INTENT and "library sources" in FOLLOW_UP_INTENT
    assert "stop searching and change no project files" in FOLLOW_UP_INTENT and "the full error" in FOLLOW_UP_INTENT


def test_a_research_chat_is_not_told(llm, registry, project, store):
    (_, second), _ = two_tasks(llm, registry, project, store, mode="research")
    assert "Earlier tasks in this chat" in second and FOLLOW_UP_INTENT not in second


def test_it_can_be_switched_off(llm, registry, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "all,-follow-up-intent")
    (_, second), _ = two_tasks(llm, registry, project, store)
    assert "Earlier tasks in this chat" in second and FOLLOW_UP_INTENT not in second
