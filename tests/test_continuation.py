import pytest

from familiar.agent import Agent
from familiar.agent.handoff import session_digest
from familiar.agent.loop import handoff_threshold
from familiar.agent.prompts import (
    HANDOFF_REQUEST,
    HANDOFF_REQUEST_SECTIONS,
    HANDOFF_WHY_CONTEXT,
    HANDOFF_WHY_STEPS,
    build_session_message,
    capped_progress,
    relevant_notes,
)

NOTES = "Done: read a.txt, which says hello. Next: change hello to bye in a.txt and verify. " * 2
SECTIONS_REQUEST = HANDOFF_REQUEST_SECTIONS.format(why=HANDOFF_WHY_CONTEXT)


def run(registry, project, **kwargs):
    events = []
    result = Agent(registry, project, on_event=events.append, **kwargs).run("change hello to bye in a.txt")
    return result, events


def fill_session(llm, notes=NOTES):
    """Script a session that starts small, then crosses the hard handoff threshold (750 of 1000 tokens)."""
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    llm.add_text(notes)


def test_handoff_starts_fresh_session_with_notes(llm, registry, project):
    registry.models["test"].context_length = 1000
    (project / "a.txt").write_text("hello\n", encoding="utf-8")
    llm.add_tool_calls([("Read", {"file_path": "a.txt"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=800)
    llm.add_text(NOTES)
    llm.add_tool_calls([("Edit", {"file_path": "a.txt", "old_string": "hello", "new_string": "bye"})])
    llm.add_tool_calls([("Read", {"file_path": "a.txt"})])
    llm.add_tool_calls([("Edit", {"file_path": "a.txt", "old_string": "hello", "new_string": "bye"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "a.txt now says bye"})])

    result, events = run(registry, project)

    assert result.success and result.sessions == 2
    assert (project / "a.txt").read_text(encoding="utf-8") == "bye\n"
    first, last_step, handoff, fresh = llm.requests[0], llm.requests[1], llm.requests[2], llm.requests[3]
    # The notes are requested inside the cached conversation, with identical tools and thinking off.
    assert handoff["messages"][-1] == {"role": "user", "content": SECTIONS_REQUEST}
    assert handoff["messages"][: len(last_step["messages"])] == last_step["messages"]
    assert handoff["tools"] == first["tools"] and handoff["reasoning_effort"] == "none"
    # The next session starts from scratch but with the same system prompt (reusable prefix).
    assert len(fresh["messages"]) == 2 and fresh["messages"][0] == first["messages"][0]
    opening = fresh["messages"][1]["content"]
    assert NOTES.strip()[:40] in opening and "# Continue" in opening and "# Task (work on it now)" in opening
    # Reads do not carry over: the first Edit of session 2 was refused.
    edits = [e for e in events if e["type"] == "tool_result" and e["name"] == "Edit"]
    assert edits[0]["is_error"] and "Read it before" in edits[0]["output"]
    assert [e["session"] for e in events if e["type"] == "continuation"] == [2]
    assert [e["source"] for e in events if e["type"] == "handoff"] == ["model"]


def test_the_handoff_request_is_accounted_like_a_step(llm, registry, project):
    """It is a request like any other: without a usage event its tokens and cost went missing (80K in one run)."""
    registry.models["test"].context_length = 1000
    registry.models["test"].price_input = 1.0
    fill_session(llm)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    result, events = run(registry, project)
    usage = [e for e in events if e["type"] == "usage"]
    handoffs = [e for e in usage if e.get("handoff")]
    assert len(handoffs) == 1 and handoffs[0]["cost"] > 0
    assert result.cost == pytest.approx(sum(e["cost"] for e in usage))
    assert result.total_tokens == usage[-1]["total_tokens"]


def test_session_that_starts_large_still_gets_room(llm, registry, project):
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=640)  # starts near the 650 mark
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=700)  # below 640 + 250
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})], prompt_tokens=800)
    result, _ = run(registry, project)
    assert result.success and result.sessions == 1


def test_context_overflow_falls_back_to_digest(llm, registry, project):
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})])
    llm.add_error(400, "request (9000 tokens) exceeds the available context size (8192 tokens)")
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    result, events = run(registry, project)
    assert result.success and result.sessions == 2
    opening = llm.requests[2]["messages"][1]["content"]
    assert "Glob(pattern=*.txt)" in opening and "ran out of context" in opening
    assert [e["source"] for e in events if e["type"] == "handoff"] == ["digest"]


def test_short_notes_are_replaced_by_digest(llm, registry, project):
    registry.models["test"].context_length = 1000
    fill_session(llm, notes="ok")
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    _, events = run(registry, project)
    assert "Glob(pattern=*.py)" in llm.requests[3]["messages"][1]["content"]
    assert [e["source"] for e in events if e["type"] == "handoff"] == ["digest"]


def test_only_the_newest_model_notes_are_carried(llm, registry, project):
    registry.models["test"].context_length = 1000
    fill_session(llm, notes="FIRST NOTES " * 10)
    fill_session(llm, notes="SECOND NOTES, which recap the first session too. " * 3)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    result, _ = run(registry, project)
    assert result.sessions == 3
    opening = llm.requests[6]["messages"][1]["content"]
    assert "SECOND NOTES" in opening and "FIRST NOTES" not in opening
    assert "# Progress so far (continuation 2)" in opening and "### Notes from session 2" in opening


def test_sessions_are_bounded(llm, registry, project):
    registry.models["test"].context_length = 1000
    fill_session(llm)
    fill_session(llm)
    result, _ = run(registry, project, max_sessions=2)
    assert result.reason == "sessions_exhausted" and not result.success and result.sessions == 2
    assert NOTES.strip()[:40] in result.summary


def test_handoff_threshold():
    assert handoff_threshold(1000, 0.65, 100) == 650
    assert handoff_threshold(1000, 0.65, 600) == 850
    assert handoff_threshold(1000, 0.65, 800) == 900
    assert handoff_threshold(122880, 0.65, 3000) == int(0.65 * 122880)


def test_relevant_notes():
    notes = [(1, "a", "model"), (2, "b", "model"), (3, "c", "digest")]
    assert relevant_notes(notes) == [(2, "b"), (3, "c")]
    assert relevant_notes([(1, "x", "digest"), (2, "y", "digest")]) == [(1, "x"), (2, "y")]
    assert relevant_notes([]) == []


def test_digest_lists_calls_and_outcomes():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "pytest -q"}'}}]},
        {"role": "tool", "tool_call_id": "c1",
         "content": "F.\n1 failed, 1 passed\n[exit code 1]\n\n[step 1/100 · context 900/8,192 tokens]"},
        {"role": "assistant", "content": "The test fails because of an off-by-one."},
    ]
    digest = session_digest(messages)
    assert "- Bash(command=pytest -q) -> F. … [exit code 1]" in digest
    assert "off-by-one" in digest and "[step" not in digest


def test_progress_keeps_newest_notes():
    text = capped_progress([(1, "a" * 100), (2, "b" * 100), (3, "c" * 100)], limit=250)
    assert "(1 earlier session notes omitted.)" in text and "b" * 100 in text and "c" * 100 in text


def test_session_message_is_plain_task_without_context():
    assert build_session_message("fix it") == "fix it"
    assert build_session_message("fix it", chat_context="## Earlier").startswith("## Earlier\n\n# Task")


def test_a_requested_handoff_happens_after_the_step_whatever_the_context(llm, registry, project):
    (project / "a.txt").write_text("hello\n", encoding="utf-8")
    llm.add_tool_calls([("Read", {"file_path": "a.txt"})], prompt_tokens=100)
    llm.add_text(NOTES)  # the handoff notes
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    agent = Agent(registry, project)
    agent.on_event = lambda e: (events.append(e), e["type"] == "tool_call" and agent.request_handoff())
    result = agent.run("change hello to bye in a.txt")

    assert result.success and result.sessions == 2
    assert any(e["type"] == "notice" and "handoff was requested" in e["text"] for e in events)
    assert NOTES.strip()[:40] in llm.requests[2]["messages"][1]["content"]  # the new session opens with them


# ----- H19a: the program writes the facts, the model what only it knows ---------------------------------

SECTIONED = ("## Next\nChange hello to bye in a.txt, then run check.py.\n\n## Do not retry\nNone\n\n"
             "## Decisions\nKeep the trailing newline.\n\n## Done\nRead a.txt and wrote b.txt.")


def allow(*_args, **_kwargs) -> bool:
    return True


def test_a_fresh_session_gets_the_programs_record_of_files_and_checks(llm, registry, project):
    import shlex
    import sys
    from pathlib import Path

    python = shlex.quote(Path(sys.executable).as_posix())
    registry.models["test"].context_length = 1000
    (project / "a.txt").write_text("hello\n", encoding="utf-8")
    (project / "check.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    llm.add_tool_calls([("Write", {"file_path": "b.txt", "content": "new\n"})], prompt_tokens=100)
    llm.add_tool_calls([("Bash", {"command": f"{python} check.py"})], prompt_tokens=150)
    llm.add_tool_calls([("Read", {"file_path": "a.txt"})], prompt_tokens=200)
    llm.add_tool_calls([("Edit", {"file_path": "a.txt", "old_string": "hello", "new_string": "hullo"})],
                       prompt_tokens=800)
    llm.add_text(SECTIONED)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    result = Agent(registry, project, on_event=events.append, approver=allow).run("change hello to bye in a.txt")

    assert result.sessions == 2
    request = llm.requests[4]["messages"][-1]["content"]
    assert request == SECTIONS_REQUEST and "## Next" in request and "Do not list the files you changed" in request
    opening = llm.requests[5]["messages"][1]["content"]
    assert "# Recorded by the program" in opening
    assert "- b.txt (created, last changed in step 1)" in opening
    assert "- a.txt (modified, last changed in step 4)" in opening
    # The check ran before a.txt was edited: the record says so instead of the notes vouching for it.
    assert f"- `{python} check.py`: passed (exit code 0), but files were changed after it ran" in opening
    assert opening.index("## Next") < opening.index("# Recorded by the program") < opening.index("# Continue")
    assert "the program's record above is the truth, not the notes" in opening and "Trust the notes" not in opening
    handoff = next(e for e in events if e["type"] == "handoff")
    assert handoff["facts"]["files"] == [{"path": "b.txt", "created": True, "step": 1},
                                         {"path": "a.txt", "created": False, "step": 4}]
    assert handoff["facts"]["checks"][0]["stale"] and handoff["facts"]["checks"][0]["passed"]
    assert (handoff["truncated"], handoff["retried"], handoff["tokens"], handoff["context"]) == (False, False, 10, 820)


def test_the_step_limit_asks_for_the_same_sections_and_stores_the_record(llm, registry, project):
    llm.add_tool_calls([("Write", {"file_path": "b.txt", "content": "new\n"})])
    llm.add_text(SECTIONED)
    result = Agent(registry, project, max_steps=1, step_extension="off").run("t")
    assert llm.requests[1]["messages"][-1]["content"] == HANDOFF_REQUEST_SECTIONS.format(why=HANDOFF_WHY_STEPS)
    assert result.notes == SECTIONED + (
        "\n\n## Program corrections\n\nWorkspace paths that do not exist:\n- `a.txt`\n- `check.py`")
    assert result.facts["files"] == [{"path": "b.txt", "created": True, "step": 1}]


def test_a_continued_task_opens_with_the_record_of_the_run_before(llm, registry, project):
    from familiar.agent.loop import Resume

    registry.models["test"].context_length = 1000
    facts = {"files": [{"path": "b.txt", "created": True, "step": 7}],
             "checks": [{"command": "pytest -q", "exit_code": 0, "passed": True, "stale": False},
                        {"command": "npm run build", "exit_code": 1, "passed": False, "stale": False}]}
    llm.add_tool_calls([("Write", {"file_path": "c.txt", "content": "c\n"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=800)
    llm.add_text(SECTIONED)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    Agent(registry, project).run("t", resume=Resume(notes=SECTIONED, facts=facts))
    first, second = llm.requests[0]["messages"][1]["content"], llm.requests[3]["messages"][1]["content"]
    assert "- b.txt (created, last changed in step 7)" in first
    assert "- `pytest -q`: passed (exit code 0), but in the earlier run: run it again" in first
    assert "- `npm run build`: FAILED (exit code 1)" in first
    # After a handoff of its own, the files of both runs are listed; the earlier run's checks are not this run's.
    assert "- b.txt (created, changed in the earlier run)" in second
    assert "- c.txt (created, last changed in step 1)" in second and "pytest -q" not in second


def test_other_modes_and_the_switch_keep_the_old_request(llm, registry, project, monkeypatch):
    registry.models["test"].context_length = 1000
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    llm.add_tool_calls([("Write", {"file_path": "b.txt", "content": "new\n"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=800)
    llm.add_text(NOTES)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    run(registry, project)
    assert llm.requests[2]["messages"][-1]["content"] == HANDOFF_REQUEST
    opening = llm.requests[3]["messages"][1]["content"]
    assert "# Recorded by the program" not in opening and "Trust the notes" in opening


# ----- H19b: a notes reply that was cut off, or that called a tool ---------------------------------------

def cut_off_text(llm, content):
    from scripted_server import _chunk

    llm.add_stream([_chunk({"content": content}), _chunk({}, "length"),
                    {"choices": [], "usage": {"prompt_tokens": 800, "completion_tokens": 3000}}])


def test_notes_cut_off_by_the_output_limit_are_continued_once(llm, registry, project):
    registry.models["test"].context_length = 1000
    first = "## Next\nChange hello to bye in a.txt.\n\n## Do not retry\nNone\n\n## Decisions\nKeep the newline, and the"
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    cut_off_text(llm, first)
    llm.add_text("encoding as it is.\n\n## Done\nLooked at the files.")
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    result, events = run(registry, project)

    go_on = llm.requests[3]["messages"]
    assert go_on[-2] == {"role": "assistant", "content": first} and "cut off by the output limit" in go_on[-1]["content"]
    handoff = next(e for e in events if e["type"] == "handoff")
    assert handoff["truncated"] and not handoff["retried"] and handoff["source"] == "model"
    assert handoff["tokens"] == 3010
    assert "Keep the newline, and the encoding as it is.\n\n## Done\nLooked at the files." in handoff["notes"]
    assert "## Done\nLooked at the files." in llm.requests[4]["messages"][1]["content"]
    assert any(e["type"] == "notice" and "cut off by the output limit" in e["text"] for e in events)
    assert result.success


def test_a_notes_reply_that_called_a_tool_is_asked_again_for_text(llm, registry, project):
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    llm.add_tool_calls([("finish", {"success": True, "summary": "all done"})])  # obeys "every reply calls a tool"
    llm.add_text(SECTIONED)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    result, events = run(registry, project)

    again = llm.requests[3]["messages"]
    assert again[-2] == {"role": "assistant", "content": "(a tool call, which was not run)"}
    assert "reply with the handoff notes as plain text only" in again[-1]["content"]
    handoff = next(e for e in events if e["type"] == "handoff")
    assert handoff["retried"] and handoff["source"] == "model"
    assert handoff["notes"] == SECTIONED + (
        "\n\n## Program corrections\n\nWorkspace paths that do not exist:\n- `a.txt`\n- `check.py`\n- `b.txt`")
    assert result.sessions == 2 and result.summary == "done"  # the finish in the notes reply ended nothing


def test_a_second_tool_call_falls_back_to_the_record_and_without_the_switch_nothing_is_retried(
        llm, registry, project, monkeypatch):
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    _, events = run(registry, project)
    handoff = next(e for e in events if e["type"] == "handoff")
    assert handoff["retried"] and handoff["source"] == "digest" and len(llm.requests) == 5

    monkeypatch.setenv("FAMILIAR_RULES", "off")
    before = len(llm.requests)
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    cut_off_text(llm, NOTES)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    _, events = run(registry, project)
    handoff = next(e for e in events if e["type"] == "handoff")
    assert handoff["truncated"] and len(llm.requests) == before + 4  # counted, not mended
