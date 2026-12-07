"""Writing handoffs through real manuscripts, HTTP conversations and persisted task events."""

import os
import subprocess
from contextlib import closing

import pytest

from familiar.agent import Agent, ChatSession
from familiar.agent.prompts import HANDOFF_REQUEST, WRITE_HANDOFF_REQUEST, WRITE_HANDOFF_TEXT_ONLY
from familiar.agent.writing import chapter_handoff
from familiar.procutil import quiet
from familiar.store import Store
from test_chapter_writing import FINISH, first_user, manuscript, summary

NOTES = ("## Chapter card progress\nThe key has been found, but its owner has not been asked.\n\n"
         "## Still to write\nContinue the exchange at the counter, then record the chapter summary.\n\n"
         "## Unrecorded canon\nThe keeper calls the key Blue; the visitor has just learned that name.")
PARTIAL = "# Chapter 1\n" + "风从站台吹进来，钥匙还压在柜台的票根下。\n" * 70


@pytest.mark.parametrize("forced", [False, True])
def test_writing_request_tail_fresh_package_and_append(llm, registry, project, monkeypatch, forced):
    monkeypatch.setenv("FAMILIAR_RULES", "write-handoff,chapter-pack,handoff-corrections")
    manuscript(project)
    registry.models["test"].context_length = 1000 if not forced else 8192
    llm.add_tool_calls([("Read", {"file_path": "characters.md"})], prompt_tokens=100)
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": PARTIAL}),
                        ("Write", {"file_path": "characters.md", "content": "Mara: keeper, wearing a red coat."})],
                       prompt_tokens=800)
    llm.add_text(NOTES)
    llm.add_tool_calls([("Read", {"file_path": "01-one.md"})])
    llm.add_tool_calls([("Edit", {"file_path": "01-one.md", "old_string": PARTIAL,
                                "new_string": PARTIAL + "The keeper returned the key.\n"}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)})])
    llm.add_tool_calls([FINISH])
    events = []

    def on_event(event):
        events.append(event)
        if forced and event["type"] == "step_start" and event["step"] == 2:
            agent.request_handoff()

    with closing(Agent(registry, project, mode="write", chapter_sessions=False, on_event=on_event)) as agent:
        result = agent.run("Finish the first chapter")
    assert result.success and result.sessions == 2
    request, fresh = llm.requests[2:4]
    assert request["messages"][-1]["content"] == WRITE_HANDOFF_REQUEST
    assert request["tools"] == llm.requests[0]["tools"]
    assert "commands" not in WRITE_HANDOFF_REQUEST and "tests" not in WRITE_HANDOFF_REQUEST
    handoff, = [e for e in events if e["type"] == "handoff"]
    assert handoff["facts"] is None
    record = chapter_handoff(project)  # final tail differs from the one saved at handoff
    assert record.endswith("The keeper returned the key.\n")
    assert handoff["notes"] == NOTES + "\n\n## Current chapter (from disk)\nFile: 01-one.md\n\n" + PARTIAL[-800:]
    assert "Program corrections" not in handoff["notes"] and "Commands" not in handoff["notes"]
    opening = first_user(fresh)
    assert "wearing a red coat" in opening and "# Continuation package" in opening
    assert PARTIAL[-800:] in opening and NOTES in opening
    assert "wearing a red coat" not in first_user(llm.requests[0])
    assert fresh["messages"][0] == llm.requests[0]["messages"][0]
    assert (project / "01-one.md").read_text(encoding="utf-8") == PARTIAL + "The keeper returned the key.\n"


@pytest.mark.parametrize("mode,outline,rule", [("write", False, "write-handoff"),
                                              ("write", True, "chapter-pack"),
                                              ("chat", True, "write-handoff")])
def test_legacy_request_without_work_or_rule_or_in_chat(llm, registry, project, monkeypatch, mode, outline, rule):
    monkeypatch.setenv("FAMILIAR_RULES", rule)
    if outline:
        manuscript(project)
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.md"})], prompt_tokens=800)
    llm.add_text(NOTES)
    llm.add_tool_calls([FINISH])
    with closing(Agent(registry, project, mode=mode)) as agent:
        assert agent.run("Continue").success
    assert llm.requests[2]["messages"][-1]["content"] == HANDOFF_REQUEST
    assert "Current chapter (from disk)" not in first_user(llm.requests[3])


def test_tail_uses_most_recent_modified_chapter_and_relative_path(project):
    work = project / "novel"
    work.mkdir()
    manuscript(work)
    first, second = work / "01-one.md", work / "02-two.md"
    first.write_text(PARTIAL, encoding="utf-8-sig")
    second.write_text("Later chapter number, older modification.", encoding="utf-8")
    os.utime(second, ns=(1_000_000_000, 1_000_000_000))
    assert chapter_handoff(project) == (
        "## Current chapter (from disk)\nFile: novel/01-one.md\n\n" + PARTIAL[-800:])


def test_no_work_and_no_chapter_are_distinct(project):
    assert chapter_handoff(project) == ""
    manuscript(project)
    assert chapter_handoff(project) == "## Current chapter (from disk)\nNo chapter file yet."


@pytest.mark.parametrize("retry", [False, True])
def test_short_notes_fallback_and_tool_retry_keep_disk_tail(llm, registry, project, monkeypatch, retry):
    monkeypatch.setenv("FAMILIAR_RULES", "write-handoff,handoff-retry")
    manuscript(project)
    (project / "01-one.md").write_text(PARTIAL, encoding="utf-8")
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.md"})], prompt_tokens=800)
    if retry:
        llm.add_tool_calls([("Read", {"file_path": "01-one.md"})])
        llm.add_text(NOTES)
    else:
        llm.add_text("ok")
    llm.add_tool_calls([FINISH])
    events = []
    with closing(Agent(registry, project, mode="write", on_event=events.append)) as agent:
        assert agent.run("Continue").success
    handoff, = [e for e in events if e["type"] == "handoff"]
    assert handoff["notes"].endswith(PARTIAL[-800:])
    assert handoff["notes"].count("## Current chapter (from disk)") == 1
    assert handoff["source"] == ("model" if retry else "digest")
    if retry:
        assert llm.requests[3]["messages"][-1]["content"] == WRITE_HANDOFF_TEXT_ONLY
        assert [e["name"] for e in events if e["type"] == "tool_call"] == ["Glob", "Glob"]


def test_git_task_persists_writing_handoff_in_store(llm, registry, project, tmp_path, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "write-handoff,chapter-pack")
    manuscript(project)
    for command in (["git", "init", "-q"], ["git", "add", "."],
                    ["git", "-c", "user.name=writer", "-c", "user.email=writer@example.com",
                     "commit", "-qm", "Add manuscript"]):
        subprocess.run(command, cwd=project, check=True, **quiet())
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": PARTIAL})])
    llm.add_text(NOTES)
    llm.add_tool_calls([FINISH])
    session = None

    def on_event(event):
        if event["type"] == "step_start" and event["step"] == 1:
            session.agent.request_handoff()

    with closing(Store(tmp_path / "write.db")) as store:
        session = ChatSession(registry, project, store=store, mode="write", isolate=False,
                              model_commit_messages=False, on_event=on_event)
        assert session.run("Continue the chapter").success
        stored, = [e for e in store.events(session.task_id) if e["type"] == "handoff"]
        assert stored["notes"].endswith(PARTIAL[-800:])
        assert "## Chapter card progress" in stored["notes"]
