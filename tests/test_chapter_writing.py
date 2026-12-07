"""File-based continuity and chapter boundaries through real scripted HTTP requests."""

import os
from contextlib import closing

import pytest

from familiar.agent import Agent
from familiar.agent.chat import ChatSession
from familiar.agent.writing import WRITE_SYSTEM, continuation_package, outline_parts
from familiar.store import Store

FINISH = ("finish", {"success": True, "summary": "Done"})


def manuscript(root, chapters=4):
    (root / "outline.md").write_text("# Work\nSetting: the station.\n" + "".join(
        f"## 第 {n} 章：Card {n}\nChange {n}.\n### Ending\nAt the station.\n" for n in range(1, chapters + 1)),
        encoding="utf-8")
    (root / "characters.md").write_text("Mara: keeper.", encoding="utf-8")


def summary(n):
    return (f"## 第 {n} 章\n发生了什么：Event {n}.\n结尾状态：Station {n}.\n"
            "新确立的设定：A key.\n没解决的线：Who owns it?\n")


def first_user(request):
    return request["messages"][1]["content"]


def test_package_blocks_order_exact_tail_and_style(project):
    manuscript(project)
    previous = "Opening never included." + "原文里的车票和钥匙。" * 300
    (project / "01-one.md").write_text(previous, encoding="utf-8")
    (project / "summary.md").write_text(summary(1), encoding="utf-8")
    (project / "style.md").write_text("Style." * 300, encoding="utf-8")
    package = continuation_package(project)
    labels = ["## Setting", "## Next chapter card", "## Following chapter card", "## Chapter summaries",
              "## Characters", "## Previous chapter ending", "## Style"]
    assert [package.index(label) for label in labels] == sorted(package.index(label) for label in labels)
    brief, cards = outline_parts(project)
    assert brief in package and cards[2] in package and cards[3] in package
    assert cards[1] not in package and cards[4] not in package
    assert summary(1) in package and "Mara: keeper." in package
    assert previous[-1500:] in package and "Opening never included" not in package
    style = package.split("## Style\n")[1]
    assert len(style) <= 1200 and "Rest: Read style.md" in style
    assert len(package) <= 8000


def test_summary_compression_keeps_only_old_headings_and_endings(project):
    manuscript(project)
    for n in (1, 2):
        (project / f"{n:02d}-chapter.md").write_text(f"Ending {n}", encoding="utf-8")
    old = summary(1).replace("Event 1.", "Old detail." * 1200)
    (project / "summary.md").write_text(old + summary(2), encoding="utf-8")
    package = continuation_package(project)
    assert "## 第 1 章\n结尾状态：Station 1." in package
    assert "Old detail." not in package and summary(2) in package
    assert "Older summaries compressed; rest: Read summary.md" in package
    assert len(package) <= 8000


def test_latest_summary_survives_when_other_blocks_exceed_budget(project):
    manuscript(project)
    (project / "01-one.md").write_text("Exact ending." * 150, encoding="utf-8")
    (project / "summary.md").write_text(summary(1), encoding="utf-8")
    (project / "characters.md").write_text("Character detail." * 1400, encoding="utf-8")
    package = continuation_package(project)
    assert summary(1) in package and "Rest: Read characters.md" in package
    assert len(package) <= 8000


def test_individually_oversized_latest_summary_still_obeys_hard_package_cap(project):
    manuscript(project)
    (project / "01-one.md").write_text("X" * 1600, encoding="utf-8")
    (project / "summary.md").write_text(summary(1) + "Detail." * 1500, encoding="utf-8")
    package = continuation_package(project)
    assert len(package) <= 8000 and package.endswith("X" * 1500)
    assert "Rest: Read summary.md" in package


@pytest.mark.parametrize("source,expected", [("summary.md", "Chapter summaries"),
                                            ("characters.md", "Characters"), ("outline.md", "Setting")])
def test_truncation_order_and_source_preserve_tail(project, source, expected):
    manuscript(project)
    (project / "01-chapter.md").write_text("X" * 1600, encoding="utf-8")
    if source == "outline.md":
        text = (project / source).read_text(encoding="utf-8")
        (project / source).write_text("Setting detail." * 1000 + "\n" + text, encoding="utf-8")
    else:
        (project / source).write_text("Detail." * 2000, encoding="utf-8")
    package = continuation_package(project)
    assert len(package) == 8000 and f"Rest: Read {source}" in package
    assert package.endswith("X" * 1500)
    assert "## Next chapter card\n## 第 2 章" in package
    assert expected in package


def test_card_truncation_follows_setting_and_following_card_first(project):
    manuscript(project)
    (project / "outline.md").write_text(
        "Setting.\n## Chapter 1\n" + "Next." * 2000 + "\n## Chapter 2\n" + "Following." * 1000,
        encoding="utf-8")
    package = continuation_package(project)
    assert len(package) == 8000
    assert "## Following chapter card\n\n[Rest: Read outline.md]" in package
    assert "Next." in package and "Following." not in package


def test_work_selection_root_precedence_and_latest_child(project):
    for name, stamp in (("older", 1_000_000), ("newer", 2_000_000)):
        work = project / name
        work.mkdir()
        manuscript(work)
        for path in work.iterdir():
            os.utime(path, (stamp, stamp))
    package = continuation_package(project)
    assert package.endswith("Other works: older")
    assert "Previous chapter ending" in package
    nested = project / "older" / "notes"
    nested.mkdir()
    (nested / "note.md").write_text("Newest change", encoding="utf-8")
    assert continuation_package(project).endswith("Other works: newer")
    manuscript(project)
    assert "Other works:" not in continuation_package(project)


def test_completed_work_no_outline_and_unrecognized_cards(project):
    assert continuation_package(project) == ""
    manuscript(project, 2)
    (project / "02-chapter.md").write_text("Last chapter.", encoding="utf-8")
    package = continuation_package(project)
    assert "All 2 chapters already have files." in package and "chapter card" not in package
    (project / "outline.md").write_text("# Work\n1. A list, not a card\nSome setting.", encoding="utf-8")
    assert "chapter card" not in continuation_package(project)


def test_passive_handoff_refreshes_package_keeps_system_stable(llm, registry, project):
    manuscript(project)
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": "New ending."})], prompt_tokens=800)
    llm.add_text("Next: continue from the new chapter ending. " * 5)
    llm.add_tool_calls([("Write", {"file_path": "summary.md", "content": summary(1)})])
    llm.add_tool_calls([FINISH])
    agent = Agent(registry, project, mode="write", chapter_sessions=False)
    result = agent.run("Continue")
    assert result.success and result.sessions == 2
    assert "New ending." not in first_user(llm.requests[0])
    assert "New ending." in first_user(llm.requests[-1])
    assert "## 第 2 章" in first_user(llm.requests[-1])
    assert llm.requests[0]["messages"][0] == llm.requests[-1]["messages"][0]


@pytest.mark.parametrize("enabled", [False, True])
def test_package_switch_first_request_and_system_stability(llm, registry, project, tmp_path, monkeypatch, enabled):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-pack" if enabled else "off")
    store = Store(tmp_path / "pack.db")
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, mode="write", isolate=False, store=store).run("Continue")
    original = llm.requests[-1]
    manuscript(project)
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, mode="write", isolate=False, store=store).run("Continue")
    actual = llm.requests[-1]
    assert original["messages"][0] == actual["messages"][0]
    assert ("# Continuation package" in first_user(actual)) == enabled
    if not enabled:
        assert actual == original
        assert WRITE_SYSTEM.split("<project_writing>")[1] in actual["messages"][0]["content"]
    store.close()


def test_summary_before_new_chapter_refuses_each_chapter_once(llm, registry, project):
    manuscript(project)
    (project / "01-one.md").write_text("Old chapter", encoding="utf-8")
    for path in ("02-first-name.md", "02-other-name.md", "03-three.md", "03-three.md"):
        llm.add_tool_calls([("Write", {"file_path": path, "content": "New chapter"})])
    llm.add_tool_calls([FINISH])
    llm.add_tool_calls([FINISH])
    events = []
    result = Agent(registry, project, mode="write", on_event=events.append).run("Write two chapters")
    assert result.success
    assert not (project / "02-first-name.md").exists()
    assert (project / "02-other-name.md").exists() and (project / "03-three.md").exists()
    refusals = [e for e in events if e["type"] == "rule" and e["rule"] == "chapter-summary"]
    assert len(refusals) == 3
    assert "1" in refusals[0]["detail"] and "1, 2" in refusals[1]["detail"]
    assert "2, 3" in refusals[2]["detail"]  # finish only considers chapters changed in this task
    assert "four-line section" in str(llm.requests[2]["messages"])


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_finish_summary_gate_tracks_new_and_revised_chapters(llm, registry, project, tool):
    manuscript(project)
    (project / "01-one.md").write_text("Old chapter", encoding="utf-8")
    if tool == "Edit":
        llm.add_tool_calls([("Read", {"file_path": "01-one.md"})])
        args = {"file_path": "01-one.md", "old_string": "Old", "new_string": "Revised"}
    else:
        args = {"file_path": "01-one.md", "content": "New chapter"}
        llm.add_tool_calls([("Read", {"file_path": "01-one.md"})])
    llm.add_tool_calls([(tool, args)])
    llm.add_tool_calls([FINISH])
    llm.add_tool_calls([("Write", {"file_path": "summary.md", "content": summary(1)})])
    llm.add_tool_calls([FINISH])
    events = []
    result = Agent(registry, project, mode="write", on_event=events.append).run("Revise chapter one")
    assert result.success and result.sessions == 1
    assert len([e for e in events if e["type"] == "rule" and e["rule"] == "chapter-summary"]) == 1
    assert "finish rejected" in str(llm.requests[-2]["messages"])


def test_summary_rule_off_restores_prompt_and_does_not_hold_calls(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-pack")
    manuscript(project)
    (project / "01-one.md").write_text("Old chapter", encoding="utf-8")
    llm.add_tool_calls([("Write", {"file_path": "02-two.md", "content": "Second chapter"})])
    llm.add_tool_calls([FINISH])
    events = []
    assert Agent(registry, project, mode="write", on_event=events.append).run("Continue").success
    assert len(llm.requests) == 2
    assert "four-line section" not in str(llm.requests[-1]["messages"])
    assert "After drafting, update the summary" in llm.requests[0]["messages"][0]["content"]
    assert not [e for e in events if e["type"] == "rule" and e["rule"] == "chapter-summary"]


@pytest.mark.parametrize("existing", [False, True])
def test_long_summary_notices_once_and_next_package_contains_advice(llm, registry, project, existing):
    manuscript(project)
    text = summary(1) + "Detail." * 1400
    if existing:
        (project / "summary.md").write_text(text, encoding="utf-8")
    else:
        llm.add_tool_calls([("Write", {"file_path": "summary.md", "content": text})])
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_tool_calls([FINISH])
    events = []
    assert Agent(registry, project, mode="write", on_event=events.append).run("Keep writing").success
    notices = [e for e in events if e["type"] == "notice" and "summary.md exceeds" in e["text"]]
    assert len(notices) == 1
    assert "Condense early chapters" in continuation_package(project)
    assert (project / "summary.md").read_text(encoding="utf-8") == text


def test_english_summary_sections_and_nonchapter_writes(llm, registry, project):
    manuscript(project)
    (project / "01-one.md").write_text("Old chapter", encoding="utf-8")
    (project / "summary.md").write_text("## Chapter 1\nEnding state: the station.\n", encoding="utf-8")
    llm.add_tool_calls([("Read", {"file_path": "summary.md"})])
    llm.add_tool_calls([("Write", {"file_path": "02-two.md", "content": "Second chapter"}),
                        ("Write", {"file_path": "summary.md", "content": "## Chapter 1\nOld\n## Chapter 2\nNew\n"}),
                        ("Write", {"file_path": "notes.md", "content": "Notes"})])
    llm.add_tool_calls([FINISH])
    events = []
    assert Agent(registry, project, mode="write", on_event=events.append).run("Continue").success
    assert not [e for e in events if e["type"] == "rule" and e["rule"] == "chapter-summary"]


@pytest.mark.parametrize("mode", ["chat", "code", "research"])
def test_nonwriting_modes_do_not_receive_a_package(llm, registry, project, mode):
    manuscript(project)
    llm.add_tool_calls([FINISH])
    Agent(registry, project, mode=mode).run("Continue")
    assert "# Continuation package" not in first_user(llm.requests[0])


def two_chapters(llm):
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": "First ending."}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)}),
                        ("Write", {"file_path": "after-summary.md", "content": "Whole tool round ran."})])
    llm.add_tool_calls([("Read", {"file_path": "summary.md"})])
    llm.add_tool_calls([("Write", {"file_path": "02-two.md", "content": "Second ending."}),
                        ("Edit", {"file_path": "summary.md", "old_string": summary(1),
                                  "new_string": summary(1) + summary(2)})])
    llm.add_tool_calls([FINISH])


@pytest.mark.parametrize("setting,rules,expected", [(True, "all", 3), (False, "all", 1),
                                                   (True, "chapter-pack,chapter-summary", 1),
                                                   (True, "chapter-pack,chapter-summary,chapter-sessions", 3)])
def test_chapter_sessions_clean_round_new_packages_no_notes_and_session_allowance(
        llm, registry, project, tmp_path, monkeypatch, setting, rules, expected):
    monkeypatch.setenv("FAMILIAR_RULES", rules)
    manuscript(project)
    two_chapters(llm)
    with closing(Store(tmp_path / "chapters.db")) as store:
        events = []
        chat = ChatSession(registry, project, mode="write", store=store, isolate=False,
                           max_sessions=1, chapter_sessions=setting, on_event=events.append)
        result = chat.run("Write chapters 1 and 2 only")
        assert result.success and result.sessions == expected and result.steps == 4
        assert (project / "after-summary.md").read_text(encoding="utf-8") == "Whole tool round ran."
        transitions = [e for e in store.events(chat.task_id) if e["type"] == "chapter_session"]
        if expected == 3:
            assert [(e["chapter"], e["total"], e["session"]) for e in transitions] == [(1, 4, 2), (2, 4, 3)]
            fresh = llm.requests[1]
            assert len(fresh["messages"]) == 2
            assert "First ending." in first_user(fresh) and summary(1) in first_user(fresh)
            assert "Chapter 1 is complete and has a summary" in first_user(fresh)
            assert "## 第 2 章" in first_user(fresh) and "## 第 3 章" in first_user(fresh)
            assert "Write chapters 1 and 2 only" in first_user(fresh)
            assert "Second ending." in first_user(llm.requests[-1])
            tool_index = next(i for i, e in enumerate(events) if e["type"] == "tool_result" and e["name"] == "Write"
                              and "after-summary.md" in e["output"])
            session_index = next(i for i, e in enumerate(events) if e["type"] == "chapter_session")
            assert tool_index < session_index
        else:
            assert not transitions
        assert not [e for e in events if e["type"] in ("handoff", "handoff_start")]
        assert all(r["messages"][0] == llm.requests[0]["messages"][0] for r in llm.requests)
        if expected == 1:
            assert "chapters 2/4" in str(llm.requests[-1]["messages"])
        assert [e["chapters"] for e in events if e["type"] == "usage"][-1] == {"written": 2, "total": 4}


def test_existing_chapters_and_new_outline_do_not_trigger_a_session(llm, registry, project):
    (project / "01-one.md").write_text("Old", encoding="utf-8")
    llm.add_tool_calls([("Write", {"file_path": "outline.md", "content": "## Chapter 1\nCard"}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)})])
    llm.add_tool_calls([FINISH])
    assert Agent(registry, project, mode="write").run("Organize existing text").sessions == 1


def test_an_accepted_finish_in_the_chapter_round_ends_the_task(llm, registry, project):
    manuscript(project)
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": "Ending"}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)}), FINISH])
    result = Agent(registry, project, mode="write", max_sessions=1).run("Write one chapter")
    assert result.success and result.sessions == 1 and len(llm.requests) == 1


def test_duplicate_chapter_numbers_do_not_stop_a_writing_task(llm, registry, project):
    manuscript(project)
    (project / "01-one.md").write_text("Ending", encoding="utf-8")
    (project / "summary.md").write_text(summary(1), encoding="utf-8")
    llm.add_tool_calls([("Write", {"file_path": "01-other.md", "content": "Another first chapter"})])
    llm.add_tool_calls([FINISH])
    result = Agent(registry, project, mode="write").run("Write a variant of chapter 1")
    assert result.success and result.sessions == 1


def test_steering_survives_chapter_boundary(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-pack,chapter-summary,chapter-sessions,carry-steers")
    manuscript(project)
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": "First ending"})])
    llm.add_tool_calls([("Write", {"file_path": "summary.md", "content": summary(1)})])
    llm.add_tool_calls([FINISH])
    agent = Agent(registry, project, mode="write", chapter_sessions=True)

    def steer(event):
        if event["type"] == "tool_result" and event["name"] == "Write" and "01-one.md" in event["output"]:
            agent.steer("Keep the station closed.")

    agent.on_event = steer
    assert agent.run("Write one chapter").success
    assert "Keep the station closed." in first_user(llm.requests[-1])


def test_chapter_progress_terminal_replay(llm, registry, project):
    from io import StringIO

    from rich.console import Console

    from familiar.cli.render import TerminalRenderer

    manuscript(project)
    two_chapters(llm)
    output = StringIO()
    renderer = TerminalRenderer(Console(file=output, width=180, color_system=None))
    result = Agent(registry, project, mode="write", chapter_sessions=True, on_event=renderer).run("Write two chapters")
    assert result.success
    assert "chapters 2/4" in output.getvalue() and "chapter 1/4 complete" in output.getvalue()


def test_chapter_boundary_does_not_extend_the_step_limit(llm, registry, project):
    manuscript(project)
    llm.add_tool_calls([("Write", {"file_path": "01-one.md", "content": "First ending."}),
                        ("Write", {"file_path": "summary.md", "content": summary(1)})])
    llm.add_text("Continue by checking the requested chapter count. " * 3)
    events = []
    result = Agent(registry, project, mode="write", max_steps=1, step_extension="off", on_event=events.append).run("Write two chapters")
    assert result.reason == "max_steps" and result.steps == 1 and result.sessions == 1
    assert not [e for e in events if e["type"] == "chapter_session"]
