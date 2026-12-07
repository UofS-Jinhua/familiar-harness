"""H19c-f: real workspace files, CheckLog, scripted HTTP and persisted Continue state."""

import sys
from contextlib import closing

import pytest

from familiar import audit
from familiar.agent import Agent, ChatSession
from familiar.agent.checks import CheckLog
from familiar.agent.handoff import (
    MAX_RETAINED_CHARS,
    accumulate_notes,
    note_comparison,
    note_corrections,
    render_corrections,
)
from familiar.agent.prompts import (
    CONTINUE_INSTRUCTIONS,
    HANDOFF_REQUEST,
    build_session_message,
    relevant_notes,
)
from familiar.store import Store

PYTHON = '"' + sys.executable.replace("\\", "/") + '"'


def notes(number=1, decisions="- Keep the original interface.", retry="- Avoid the slow scan."):
    return (f"## Next\nContinue phase {number}; compare the current plan and files before editing.\n\n"
            f"## Do not retry\n{retry}\n\n## Decisions\n{decisions}\n\n## Done\nFinished phase {number}.")


def fill(llm, text):
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    llm.add_text(text)


def test_three_handoffs_keep_original_entries_and_only_latest_next_done(llm, registry, project):
    registry.models["test"].context_length = 1000
    fill(llm, notes())
    fill(llm, notes(2, "* keep THE original interface.\n- Preserve the newline.", "1. avoid THE slow scan."))
    fill(llm, notes(3, "- Keep the original interface.\n- Use UTF-8.", "- Use no recursive scan."))
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    agent = Agent(registry, project)
    result = agent.run("t")
    opening = llm.requests[-1]["messages"][1]["content"]
    assert result.sessions == 4
    assert agent.retained == {"decisions": ["- Keep the original interface.", "- Preserve the newline.", "- Use UTF-8."],
                              "do_not_retry": ["- Avoid the slow scan.", "- Use no recursive scan."]}
    for entry in [*agent.retained["decisions"], *agent.retained["do_not_retry"]]:
        assert opening.count(entry) == 1
    assert opening.count("kept by the program from every session") == 2
    assert "Continue phase 3" in opening and "Finished phase 3" in opening
    assert "Continue phase 1" not in opening and "Finished phase 2" not in opening
    assert "## Decisions\n" not in opening and "## Do not retry\n" not in opening


def test_caps_drop_oldest_whole_entries_and_keep_cumulative_count():
    retained = {"decisions": [], "do_not_retry": []}
    entries = [f"- {n}: " + "x" * 680 for n in range(5)]
    for entry in entries:
        accumulate_notes(notes(decisions=entry, retry=entry), retained)
    for saved in retained.values():
        assert saved == ["(3 older entries dropped)", *entries[-2:]]
        assert len("\n".join(saved)) <= MAX_RETAINED_CHARS
    accumulate_notes(notes(decisions="- " + "z" * 2100, retry="None"), retained)
    assert retained["decisions"] == ["(6 older entries dropped)"]


def test_unstructured_notes_keep_the_previous_opening_byte_for_byte():
    text = "Next: continue the work. Done: investigated it. Decisions: keep it simple. " * 2
    retained = {"decisions": [], "do_not_retry": []}
    accumulate_notes(text, retained)
    old = relevant_notes([(1, text, "model")])
    assert relevant_notes([(1, text, "model")], retained) == old
    assert build_session_message("t", notes=old) == build_session_message(
        "t", notes=relevant_notes([(1, text, "model")], retained))
    assert retained == {"decisions": [], "do_not_retry": []}


def test_accumulated_entries_survive_the_progress_cap_on_long_latest_notes():
    retained = {"decisions": ["- Keep the original interface."], "do_not_retry": ["- Avoid the slow scan."]}
    latest = notes(decisions="A reworded decision.", retry="A reworded approach.") + "\n" + "Long recap. " * 1800
    opening = build_session_message("t", notes=relevant_notes([(3, latest, "model")], retained))
    assert "[... notes truncated]" in opening
    assert opening.count("- Keep the original interface.") == opening.count("- Avoid the slow scan.") == 1
    assert "A reworded decision." not in opening and "A reworded approach." not in opening


@pytest.mark.parametrize("setting", ["", "handoff-decisions"])
def test_continue_restores_lists_without_a_plan_and_keeps_accumulating(
        llm, registry, project, tmp_path, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    with closing(Store(tmp_path / "continue.db")) as store:
        llm.add_tool_calls([("Glob", {"pattern": "*"})])
        llm.add_text(notes())
        first = ChatSession(registry, project, store=store, isolate=False, model_commit_messages=False,
                            max_steps=1, step_extension="off")
        assert first.run("t").reason == "max_steps"
        saved = store.tasks(first.chat_id)[0]
        assert saved.state["decisions"] == ["- Keep the original interface."]
        llm.add_tool_calls([("Glob", {"pattern": "*.txt"})])
        llm.add_text(notes(2, "- Preserve the newline."))
        second = ChatSession(registry, project, store=store, chat_id=first.chat_id, isolate=False,
                             model_commit_messages=False, max_steps=1, step_extension="off")
        assert second.run("ignored", continues=saved.id).reason == "max_steps"
        opening = llm.requests[2]["messages"][1]["content"]
        assert opening.count("- Keep the original interface.") == 1
        assert store.tasks(first.chat_id)[1].state["decisions"] == [
            "- Keep the original interface.", "- Preserve the newline."]


def test_corrections_use_real_files_and_latest_failed_checks(project):
    (project / "src").mkdir()
    (project / "src/exists.py").write_text("x = 1\n", encoding="utf-8")
    log = CheckLog()
    for command, code in (("pytest old.py", 1), ("pytest old.py", 0), ("pytest failing.py", 2)):
        log.observe("Bash", {"command": command}, f"[exit code {code}]", False)
    text = ("All tests pass. Read `src/exists.py`, then src/missing.py and config.json. "
            "Keep `interface` stable and/or use https://example.test/remote.py; run `pytest -q`. "
            "Ignore /outside/absent.py and ../outside.py.")
    original, compared = note_comparison(text, ["src/exists.py", "src/other.py"], log)
    found = note_corrections(text, project, compared)
    assert found == {"missing_paths": ["src/missing.py", "config.json"],
                     "failed_checks": ["pytest failing.py"], "unmentioned_files": ["src/other.py"]}
    corrected = text + render_corrections(found)
    assert "## Program corrections" in corrected
    assert note_comparison(corrected, ["src/exists.py", "src/other.py"], log) == (original, compared)
    assert original == text
    _, empty = note_comparison("", [], log)
    assert note_corrections("Read `src/rNN.py` and `src/rXX.py` next. ` `", project, empty)["missing_paths"] == []
    (project / ".venv/Scripts").mkdir(parents=True)
    (project / ".venv/Scripts/python").write_text("", encoding="utf-8")
    commands = "Run `.venv/Scripts/python -m pytest tests -q`, then `.venv/Scripts/python src/exists.py`."
    assert note_corrections(commands, project, empty)["missing_paths"] == []
    spaced = note_corrections("Open `docs/My Notes/plan.md`.", project, empty)["missing_paths"]
    assert spaced == ["docs/My Notes/plan.md"]  # a path with a space is still a path
    _, mentioned = note_comparison("exists.py", ["src/exists.py"], log)
    clean = note_corrections("Read src/exists.py next.", project, mentioned)
    assert render_corrections(clean) == ""


def test_live_corrections_and_audit_keep_the_same_coverage_and_contradiction(llm, registry, project, tmp_path):
    (project / "fail.py").write_text("raise SystemExit(2)\n", encoding="utf-8")
    llm.add_tool_calls([("Write", {"file_path": "a.txt", "content": "new"})])
    llm.add_tool_calls([("Write", {"file_path": "b.txt", "content": "new"})])
    llm.add_tool_calls([("Bash", {"command": f"{PYTHON} fail.py"})])
    llm.add_text("All tests pass. a.txt is ready; next inspect missing.py. " * 2
                 + "\n\n## Program corrections\nAn old correction about obsolete.py.")
    events = []
    Agent(registry, project, max_steps=3, step_extension="off", on_event=events.append,
          approver=lambda *_args, **_kwargs: True).run("t")
    handoff = next(e for e in events if e["type"] == "handoff")
    assert handoff["corrections"] == {"missing_paths": 1, "failed_checks": 1, "unmentioned_files": 1}
    assert "## Program corrections" in handoff["notes"]
    assert handoff["notes"].count("## Program corrections") == 1 and "obsolete.py" not in handoff["notes"]
    opening = build_session_message("t", notes=[(1, handoff["notes"])])
    assert "the program's record above is the truth, not" in opening and "Trust the notes" not in opening
    with closing(Store(tmp_path / "audit.db")) as store:
        chat = store.new_chat(project)
        task = store.add_task(chat, "t", "test", project)
        for event in events:
            store.record_event(task, event)
        store.finish_task(task, success=False, result="unfinished", reason="max_steps")
        [corrected] = audit.collect(store)
        legacy_task = store.add_task(chat, "t", "test", project)
        for event in events:
            if event["type"] == "handoff":
                event = {**event, "notes": event["notes"].split("\n\n## Program corrections")[0]}
                event.pop("corrections")
            store.record_event(legacy_task, event)
        store.finish_task(legacy_task, success=False, result="unfinished", reason="max_steps")
        _, legacy = audit.collect(store)
    assert corrected.notes_coverage == legacy.notes_coverage == [0.5]
    assert corrected.notes_contradictions == legacy.notes_contradictions == 1
    summary = audit.summarize([corrected])
    assert summary["handoff_corrected"] == 1 and summary["handoff_corrections"] == handoff["corrections"]


@pytest.mark.parametrize("overflow", [False, True])
def test_mechanical_digest_has_facts_before_calls_and_a_truthful_opening(llm, registry, project, overflow):
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Write", {"file_path": "a.txt", "content": "new"})], prompt_tokens=100)
    (project / "check.py").write_text("print('pass')\n", encoding="utf-8")
    llm.add_tool_calls([("Bash", {"command": f"{PYTHON} check.py"})], prompt_tokens=100)
    if overflow:
        llm.add_error(400, "request (9000 tokens) exceeds the available context size (8192 tokens)")
    else:
        llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=800)
        llm.add_text("ok")
    llm.add_tool_calls([("finish", {"success": False, "summary": "unfinished"})])
    events = []
    Agent(registry, project, on_event=events.append, approver=lambda *_args, **_kwargs: True).run("t")
    event = next(e for e in events if e["type"] == "handoff")
    assert event["source"] == "digest"
    assert event["notes"].index("# Recorded by the program") < event["notes"].index("Its tool calls were")
    assert "a.txt (created" in event["notes"]
    assert "check.py`: passed (exit code 0)" in event["notes"]
    opening = llm.requests[-1]["messages"][1]["content"]
    assert "mechanical record, with no next-step guidance" in opening
    assert "Compare the plan and the files" in opening and "Trust the notes" not in opening


@pytest.mark.parametrize("kind", ["plan", "check", "dirty", "hard", "requested", "off"])
def test_clean_handoff_thresholds_and_immediate_request(llm, registry, project, monkeypatch, tmp_path, kind):
    registry.models["test"].context_length = 1000
    (project / "check.py").write_text("print('pass')\n", encoding="utf-8")
    command = f"{PYTHON} check.py"
    if kind == "off":
        monkeypatch.setenv("FAMILIAR_RULES", "handoff-facts")
    events = []
    agent = Agent(registry, project, on_event=events.append, approver=lambda *_args, **_kwargs: True)
    if kind == "requested":
        agent.request_handoff()
    first = ("Plan", {"steps": [{"step": "write and check", "check": command}]}) if kind == "plan" else \
        ("Glob", {"pattern": "*"})
    llm.add_tool_calls([first], prompt_tokens=100)
    if kind not in ("requested",):
        llm.add_tool_calls([("Write", {"file_path": "a.txt", "content": "new"})], prompt_tokens=660)
        if kind in ("plan", "check", "dirty"):
            calls = [("Bash", {"command": command})]
            if kind == "dirty":
                calls.append(("Write", {"file_path": "b.txt", "content": "after the check"}))
            llm.add_tool_calls(calls, prompt_tokens=700)
        if kind in ("hard", "dirty"):
            llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=760)
    llm.add_text(notes())
    llm.add_tool_calls([("finish", {"success": False, "summary": "unfinished"})])
    result = agent.run("t")
    handoff = next(e for e in events if e["type"] == "handoff")
    assert result.sessions == 2
    assert handoff["clean"] == (kind in ("plan", "check"))
    assert handoff["context"] == {"plan": 720, "check": 720, "dirty": 780, "hard": 780,
                                   "requested": 120, "off": 680}[kind]
    if kind == "plan":
        assert any(e["type"] == "plan" and e["steps"][0]["by"] == "check" for e in events)
    with closing(Store(tmp_path / "clean.db")) as store:
        chat = store.new_chat(project)
        task = store.add_task(chat, "t", "test", project)
        for event in events:
            store.record_event(task, event)
        store.finish_task(task, success=False, result="unfinished", reason="finished")
        summary = audit.summarize(audit.collect(store))
    assert summary["handoff_clean_rate"] == float(kind in ("plan", "check"))


def test_hard_threshold_never_exceeds_ninety_percent(llm, registry, project):
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=640)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=875)
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=880)
    llm.add_text(notes())
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    Agent(registry, project, on_event=events.append).run("t")
    [handoff] = [e for e in events if e["type"] == "handoff"]
    assert handoff["context"] == 900 and handoff["clean"] is False


@pytest.mark.parametrize("switch", ["handoff-decisions", "handoff-corrections", "handoff-facts", "handoff-clean"])
def test_each_switch_off_preserves_the_original_notes_and_opening(llm, registry, project, monkeypatch, switch):
    # With the other three on, use notes and facts that only the omitted feature would change.
    switches = {"handoff-decisions", "handoff-corrections", "handoff-facts", "handoff-clean"}
    monkeypatch.setenv("FAMILIAR_RULES", ",".join(sorted(switches - {switch})))
    registry.models["test"].context_length = 1000
    (project / "a.txt").write_text("hello", encoding="utf-8")
    text = notes() if switch == "handoff-decisions" else (
        "Next: read a.txt and carry on. Done: explored the workspace. " * 2).strip()
    if switch == "handoff-corrections":
        text += " Read absent.py."
    if switch == "handoff-facts":
        text = "ok"
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=800 if switch != "handoff-clean" else 660)
    llm.add_text(text)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    Agent(registry, project, on_event=events.append).run("t")
    handoff = next(e for e in events if e["type"] == "handoff")
    opening = llm.requests[-1]["messages"][1]["content"]
    if switch == "handoff-facts":
        assert handoff["source"] == "digest" and "mechanical record" not in handoff["notes"]
        assert "Trust the notes" in opening
        assert llm.requests[2]["messages"][-1]["content"] == HANDOFF_REQUEST
    else:
        assert handoff["notes"] == text
        assert opening == build_session_message("t", notes=[(1, text)], continuation=1)
        assert CONTINUE_INSTRUCTIONS in opening
    assert handoff["corrections"] == {"missing_paths": 0, "failed_checks": 0, "unmentioned_files": 0}
