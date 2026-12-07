"""Post-write feedback through real files, git, and scripted model HTTP calls."""

import io
import json
from contextlib import closing

import pytest
from rich.console import Console
from test_chapter_writing import FINISH, manuscript, summary

from familiar.agent import Agent
from familiar.agent.chat import ChatSession
from familiar.agent.prose_check import KINDS, MAX_FINDINGS, SENTENCE_CHARS
from familiar.cli.render import TerminalRenderer
from familiar.store import Store
from familiar.worktree import git


def write(path, content):
    return "Write", {"file_path": path, "content": content}


def edit(path, old, new):
    return "Edit", {"file_path": path, "old_string": old, "new_string": new}


def check_events(events):
    return [e for e in events if e["type"] == "prose"]


def outputs(llm):
    results = {}
    for request in llm.requests:
        for message in request["messages"]:
            if message["role"] == "tool":
                results[message["tool_call_id"]] = message["content"].split("\n\n[step ")[0]
    return list(results.values())


@pytest.fixture(autouse=True)
def prose_only(monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "prose-check")


def test_order_lines_excerpts_cross_chapters_and_event_fields(llm, registry, project):
    manuscript(project)
    long = "不禁" + "远" * 90 + "。"
    cross = "破旧站台上的铜钟停在凌晨三点。"
    for n in (2, 3):
        (project / f"0{n}-other.md").write_text(cross, encoding="utf-8")
    body = "\n".join(["# Chapter 1", long, "站务员把车票压在铜锁下面。", "站务员把车票压在铜锁下面。",
                      "他没说话。" * 4, "走。走。走。", cross, "（此处省略）"])
    llm.add_tool_calls([write("01-one.md", body)])
    llm.add_tool_calls([FINISH])
    events = []
    assert Agent(registry, project, mode="write", on_event=events.append).run("Write").success
    text = outputs(llm)[0].split("Prose check:\n")[1]
    lines = text.split("\nUse Edit only")[0].splitlines()
    assert [line.split()[0] for line in lines] == ["stock", "duplicate", "phrase-limit", "short", "cross-chapter", "placeholder"]
    assert lines[0] == f"stock L2: {long[:SENTENCE_CHARS]}…"
    assert lines[1].startswith("duplicate L4:")
    assert lines[2].startswith("phrase-limit L5:") and "4 occurrences, limit 3" in lines[2]
    assert lines[3].startswith("short L6:") and "3 occurrences" in lines[3]
    assert lines[4].startswith("cross-chapter L7:") and "also in chapters 2, 3" in lines[4]
    assert lines[5].startswith("placeholder L8:")
    assert "Use Edit only" in text and "no explanation is needed" in text
    e, = check_events(events)
    assert {k: e[k] for k in ("work", "chapter", "round", "reported")} == {
        "work": ".", "chapter": 1, "round": "check", "reported": 6}
    assert e["counts"] == dict(zip(KINDS, (1, 1, 1, 1, 1, 1, 0)))


def test_at_most_eight_findings_but_event_counts_all(llm, registry, project):
    manuscript(project)
    llm.add_tool_calls([write("01-one.md", "\n".join(f"他不禁看向第{n}扇门。" for n in range(12)))])
    llm.add_tool_calls([FINISH])
    events = []
    Agent(registry, project, mode="write", on_event=events.append).run("Write")
    text = outputs(llm)[0]
    assert text.count("stock L") == MAX_FINDINGS
    e, = check_events(events)
    assert e["reported"] == MAX_FINDINGS and e["counts"]["stock"] == 12


@pytest.mark.parametrize("mode", ["write", "chat"])
@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_triggers_in_work_folder_for_write_and_chat(llm, registry, project, mode, tool):
    work = project / "book"
    work.mkdir()
    manuscript(work)
    if tool == "Edit":
        (work / "01-one.md").write_text("Old", encoding="utf-8")
        llm.add_tool_calls([("Read", {"file_path": "book/01-one.md"})])
        call = edit("book/01-one.md", "Old", "不禁。")
    else:
        call = write("book/01-one.md", "不禁。")
    llm.add_tool_calls([call])
    if mode == "write":
        llm.add_tool_calls([FINISH])
    else:
        llm.add_text("Done")
    events = []
    Agent(registry, project, mode=mode, on_event=events.append).run("Write")
    e, = check_events(events)
    assert e["work"] == "book" and e["counts"]["stock"] == 1


@pytest.mark.parametrize("path,outline,mode", [("summary.md", True, "write"), ("outline.md", True, "write"),
                                             ("01-one.md", False, "write"), ("01-one.md", False, "chat"),
                                             ("01-one.md", True, "code")])
def test_unrelated_files_modes_and_no_outline_do_not_trigger(llm, registry, project, path, outline, mode):
    if outline:
        manuscript(project)
    llm.add_tool_calls([write(path, "不禁。")])
    if mode == "chat":
        llm.add_text("Done")
    else:
        llm.add_tool_calls([FINISH])
    events = []
    Agent(registry, project, mode=mode, on_event=events.append).run("Write")
    assert not check_events(events)


def test_failed_edit_does_not_check(llm, registry, project):
    manuscript(project)
    (project / "01-one.md").write_text("不禁。", encoding="utf-8")
    llm.add_tool_calls([edit("01-one.md", "Missing", "Different")])
    llm.add_tool_calls([FINISH])
    events = []
    Agent(registry, project, mode="write", on_event=events.append).run("Edit")
    assert not check_events(events)


def test_same_number_in_another_work_has_its_own_revision(llm, registry, project):
    for name in ("first", "second"):
        work = project / name
        work.mkdir()
        manuscript(work)
        llm.add_tool_calls([write(f"{name}/01-one.md", "不禁。")])
    llm.add_tool_calls([FINISH])
    events = []
    Agent(registry, project, mode="write", on_event=events.append).run("Write two works")
    assert [(e["work"], e["round"]) for e in check_events(events)] == [("first", "check"), ("second", "check")]
    assert sum("Use Edit only" in text for text in outputs(llm)) == 2


def test_clean_check_does_not_use_revision_allowance(llm, registry, project):
    manuscript(project)
    llm.add_tool_calls([write("01-one.md", "铜门关了。")])
    llm.add_tool_calls([edit("01-one.md", "铜门关了。", "不禁。")])
    llm.add_tool_calls([edit("01-one.md", "不禁。", "仍不禁。")])
    llm.add_tool_calls([FINISH])
    events = []
    Agent(registry, project, mode="write", on_event=events.append).run("Write")
    assert [(e["round"], e["reported"]) for e in check_events(events)] == [("check", 0), ("check", 1), ("revision", 0)]


def test_one_revision_per_work_and_number_and_no_finish_gate(llm, registry, project):
    manuscript(project)
    llm.add_tool_calls([write("01-one.md", "不禁。")])
    llm.add_tool_calls([edit("01-one.md", "不禁。", "他不禁。")])
    llm.add_tool_calls([write("01-renamed.md", "不禁。"), write("02-two.md", "不禁。")])
    llm.add_tool_calls([edit("02-two.md", "不禁。", "铜门关了。")])
    llm.add_tool_calls([FINISH])
    events = []
    result = Agent(registry, project, mode="write", on_event=events.append).run("Write")
    assert result.success and result.steps == 5
    assert [e["round"] for e in check_events(events)] == ["check", "revision", "revision", "check", "revision"]
    assert sum("Use Edit only" in text for text in outputs(llm)) == 2
    revisions = [text for text in outputs(llm) if "after revision:" in text]
    assert len(revisions) == 3 and revisions[-1].endswith("after revision: 0 issues")
    assert all("Use Edit" not in text and "Prose check" not in text for text in revisions)
    assert all(e["reported"] == 0 for e in check_events(events) if e["round"] == "revision")


@pytest.mark.parametrize("words,issue", [(69, True), (70, False), (100, False), (130, False), (131, True)])
def test_length_boundary(llm, registry, project, words, issue):
    (project / "outline.md").write_text("## Chapter 1\nTarget 100 words", encoding="utf-8")
    llm.add_tool_calls([write("01-one.md", "石" * words + "。")])
    llm.add_tool_calls([FINISH])
    events = []
    Agent(registry, project, mode="write", on_event=events.append).run("Write")
    assert bool(check_events(events)[0]["counts"]["length"]) == issue
    if issue:
        assert f"length: {words} words, target 100" in outputs(llm)[0]
    else:
        assert "Prose check" not in outputs(llm)[0]


@pytest.mark.parametrize("bad,revise", [(False, False), (True, False), (True, True)])
def test_session_delay_one_step_and_budget_survives_boundary(llm, registry, project, monkeypatch, bad, revise):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-sessions,prose-check")
    manuscript(project)
    llm.add_tool_calls([write("01-one.md", "不禁。" if bad else "铜门关了。"), write("summary.md", summary(1))])
    llm.add_tool_calls([edit("01-one.md", "不禁。", "仍不禁。") if revise else ("Read", {"file_path": "summary.md"})])
    llm.add_tool_calls([("Read", {"file_path": "01-one.md"})])
    llm.add_tool_calls([edit("01-one.md", "仍不禁。" if revise else "不禁。", "又不禁。")
                        if bad else ("Read", {"file_path": "01-one.md"})])
    llm.add_tool_calls([FINISH])
    events = []
    result = Agent(registry, project, mode="write", chapter_sessions=True, on_event=events.append).run("Write one chapter")
    assert result.success and result.sessions == 2
    transition = next(i for i, e in enumerate(events) if e["type"] == "chapter_session")
    assert len([e for e in events[:transition] if e["type"] == "step_start"]) == (2 if bad else 1)
    if bad:
        assert check_events(events)[-1]["round"] == "revision"
        assert any(text.endswith("after revision: 1 stock") for text in outputs(llm))


def test_clean_output_and_full_requests_identical_to_disabled_rule(llm, registry, project, monkeypatch):
    manuscript(project)
    requests, results, measured = [], [], []
    for setting in ("off", "prose-check"):
        if (project / "01-one.md").exists():
            (project / "01-one.md").unlink()
        monkeypatch.setenv("FAMILIAR_RULES", setting)
        llm.add_tool_calls([write("01-one.md", "铜门关了。")])
        llm.add_tool_calls([FINISH])
        events = []
        Agent(registry, project, mode="write", on_event=events.append).run("Write")
        requests.append(llm.requests[-2:])
        results.append(llm.requests[-1]["messages"][-1]["content"])
        measured.append(check_events(events))
    assert results[0] == results[1]
    assert json.dumps(requests[0], ensure_ascii=False, sort_keys=True).encode() == json.dumps(
        requests[1], ensure_ascii=False, sort_keys=True).encode()
    assert not measured[0] and measured[1][0]["reported"] == 0


def test_events_persist_with_real_git_and_cli_line(llm, registry, project, tmp_path):
    manuscript(project)
    git.git("init", cwd=project)
    llm.add_tool_calls([write("01-one.md", "不禁。")])
    llm.add_tool_calls([FINISH])
    with closing(Store(tmp_path / "prose.db")) as store:
        chat = ChatSession(registry, project, mode="write", isolate=False, store=store)
        assert chat.run("Write").success
        e, = check_events(store.events(chat.task_id))
        assert (project / ".git").exists()
    output = io.StringIO()
    renderer = TerminalRenderer(Console(file=output, width=120, color_system=None))
    renderer.on_prose(e)
    assert output.getvalue().strip() == "prose ch1: 1 stock"
    e["round"] = "revision"
    renderer.on_prose(e)
    assert "prose ch1 after revision: 1 stock" in output.getvalue()
    output.seek(0)
    output.truncate()
    e["counts"] = dict.fromkeys(KINDS, 0)
    renderer.on_prose(e)
    assert output.getvalue() == ""
