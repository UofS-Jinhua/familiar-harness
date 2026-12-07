"""fam audit: the numbers come from what a real run recorded, stored in a real database."""

import json

import pytest

from familiar import audit
from familiar.agent import Agent
from familiar.cli.main import main
from familiar.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "audit.db")
    yield s
    s.close()


def record_run(store, registry, project, task="add three modules", **kwargs):
    """Run a real Agent against the scripted model and store its events the way ChatSession does."""
    chat = store.new_chat(project)
    task_id = store.add_task(chat, task, "test", project, mode="code")
    agent = Agent(registry, project, on_event=lambda e: store.record_event(task_id, e), **kwargs)
    result = agent.run(task)
    store.finish_task(task_id, success=result.success, result=result.summary, reason=result.reason,
                      steps=result.steps, sessions=result.sessions, total_tokens=result.total_tokens,
                      elapsed=result.elapsed)
    return task_id


def test_a_real_run_is_counted_from_its_events(llm, registry, project, store):
    (project / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")
    for name in ("a", "b", "c"):
        llm.add_tool_calls([("Write", {"file_path": f"src/{name}.py", "content": f"{name} = 1\n"})])
    for _ in range(3):  # the file-tools rule refuses two views a task; the third runs
        llm.add_tool_calls([("Bash", {"command": "cat src/a.py"})])
    llm.add_tool_calls([("Bash", {"command": "git log | head -5"})])  # reads a command's output: not a file
    llm.add_tool_calls([("Bash", {"command": "exit 3 # ruff check ."})])  # a comment is not a lint run
    llm.add_tool_calls([("finish", {"success": True, "summary": "Added a, b and c."})])

    task_id = record_run(store, registry, project)
    [found] = audit.collect(store)

    assert found.task_id == task_id and found.success and not found.subagent
    assert found.files_written == ["src/a.py", "src/b.py", "src/c.py"] and found.code_written
    assert (found.plans, found.plan_done) == (0, None)
    assert (found.bash_view, found.bash_edit) == (1, 0)
    assert (found.bash_refused, found.bash_insisted) == (2, 2)
    assert found.lint_configured and not found.lint_ran
    summary = audit.summarize([found])
    assert summary["multi_file_tasks"] == 1 and summary["plan_rate_multi_file"] == 0
    assert summary["lint_tasks"] == 1 and summary["lint_rate"] == 0
    assert summary["bash_file_use_per_task"] == 1


def test_refusals_plans_lint_and_reviews(llm, registry, project, store):
    (project / "package.json").write_text(json.dumps({"scripts": {"lint": "eslint ."}}), encoding="utf-8")
    llm.add_tool_calls([("Plan", {"steps": [{"step": "write", "status": "in_progress"},
                                            {"step": "lint", "status": "pending", "check": "npm run lint"}]})])
    llm.add_tool_calls([("Write", {"file_path": "app.js", "content": "export const x = 1;\n"})])
    llm.add_tool_calls([("Bash", {"command": "npm run lint --silent; echo \"exit: $?\""})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])  # lint never passed: refused
    llm.add_tool_calls([("Plan", {"steps": [{"step": "write", "status": "completed"},
                                            {"step": "lint", "status": "completed"}]})])
    llm.add_tool_calls([("Plan", {"steps": [{"step": "write", "status": "completed"},
                                            {"step": "lint", "status": "completed"}]})])  # H3a: insist after refusal
    llm.add_tool_calls([("finish", {"success": True, "summary": "done; lint failure predates this task"})])

    task_id = record_run(store, registry, project)
    store.record_event(task_id, {"type": "review", "model": "r", "clean": False, "findings": "x", "round": 1})
    store.record_event(task_id, {"type": "review", "model": "r", "clean": False, "findings": "y", "round": 2,
                                 "fix_again": True})
    [found] = audit.collect(store)

    assert found.plans == 2 and found.plan_done
    # One of the two steps names a check; it never passed, so both were completed on the model's word.
    assert (found.plan_steps, found.plan_steps_checked, found.plan_by_check, found.plan_by_self) == (2, 1, 0, 2)
    assert audit.summarize([found])["plan_steps_with_check"] == 0.5
    assert found.lint_ran and found.lint_configured
    # The rule events, not the legacy notices; the first finish also had the plan's steps open (H2e).
    assert found.refusals == {"checks-before-finish": 1, "plan-open": 1, "step-evidence": 1}
    assert found.review == "regression"
    # The model insisted and was believed; the program's verdict (from the finish event) says what it found.
    assert found.success and found.verdict == "failing"
    summary = audit.summarize([found])
    assert summary["verdicts"] == {"failing": 1} and summary["false_completion_rate"] == 1


def test_rule_events_replace_the_refusal_texts(project, store):
    chat = store.new_chat(project)
    task_id = store.add_task(chat, "t", "m", project, mode="code")
    for event in ({"type": "task_start", "mode": "code", "guidance": "strict",
                   "harness": {"version": "1", "revision": "abc123", "rules": "all"}},
                  {"type": "notice", "text": "finish refused once: 1 check(s) still failing"},
                  {"type": "rule", "rule": "checks-before-finish", "action": "refused", "detail": "1 failing"},
                  {"type": "rule", "rule": "file-tools", "action": "reminded", "detail": ""},
                  {"type": "usage", "completion_tokens": 900},
                  {"type": "notice", "text": "m went in circles while thinking: x, so the reply was stopped there."},
                  {"type": "handoff", "source": "model", "notes": "n"}):
        store.record_event(task_id, event)
    store.finish_task(task_id, success=False, result="r", reason="finished")
    [found] = audit.collect(store)
    assert found.refusals == {"checks-before-finish": 1}
    assert (found.cut_offs, found.cut_tokens, found.handoffs) == (1, 900, 1)
    assert found.harness == "abc123 rules=all strict"
    assert found.lint_configured is False


def test_steps_and_tokens_are_split_by_what_each_request_did(project, store):
    """H24a: a request's step and output tokens go to its calls' kinds of work; a check is what the log records."""
    chat = store.new_chat(project)
    events = [
        {"type": "usage", "completion_tokens": 100},
        {"type": "tool_call", "id": "1", "name": "Read", "args": {"file_path": "a.py"}},
        {"type": "tool_result", "id": "1", "name": "Read", "output": "x = 1"},
        {"type": "usage", "completion_tokens": 300},  # two calls: half a step and 150 tokens each
        {"type": "tool_call", "id": "2", "name": "Write", "args": {"file_path": "a.py", "content": "x = 2\n"}},
        {"type": "tool_result", "id": "2", "name": "Write", "output": "wrote a.py"},
        {"type": "tool_call", "id": "3", "name": "Bash", "args": {"command": "python -m pytest -q"}},
        {"type": "tool_result", "id": "3", "name": "Bash", "output": "1 passed\n[exit code 0]"},
        {"type": "usage", "completion_tokens": 50},
        {"type": "tool_call", "id": "4", "name": "Bash", "args": {"command": "git status"}},  # not a check
        {"type": "tool_result", "id": "4", "name": "Bash", "output": "clean\n[exit code 0]"},
        {"type": "usage", "completion_tokens": 400},
        {"type": "tool_call", "id": "5", "name": "RunTests", "args": {}},
        {"type": "tool_result", "id": "5", "name": "RunTests", "output": "[tests failed · exit code 1]"},
        {"type": "usage", "completion_tokens": 70, "handoff": True},  # the notes
        {"type": "usage", "completion_tokens": 20},
        {"type": "tool_call", "id": "6", "name": "Plan", "args": {"steps": []}},
        {"type": "tool_result", "id": "6", "name": "Plan", "output": "ok"},
        {"type": "usage", "completion_tokens": 30},  # a reply without a tool call
        {"type": "finish", "verdict": "verified"},
    ]
    task_id = store.add_task(chat, "t", "m", project, mode="code")
    for event in events:
        store.record_event(task_id, event)
    store.finish_task(task_id, success=True, result="", reason="finished")
    other = store.add_task(chat, "t", "m", project, mode="code")  # a task that only wrote
    for event in events[3:6]:
        store.record_event(other, event)
    store.finish_task(other, success=True, result="", reason="finished")

    first, second = audit.collect(store)
    assert first.work_steps == {"verify": 1.5, "write": 0.5, "read": 1.0, "plan": 1.0, "handoff": 1.0, "other": 2.0}
    assert first.work_tokens == {"verify": 550, "write": 150, "read": 100, "plan": 20, "handoff": 70, "other": 80}
    assert second.work_tokens == {"verify": 0, "write": 300, "read": 0, "plan": 0, "handoff": 0, "other": 0}
    summary = audit.summarize([first, second])
    assert summary["verify_step_share_median"] == round((1.5 / 7) / 2, 3)
    assert summary["verify_token_share_median"] == round((550 / 970) / 2, 3)
    assert summary["verify_token_share_by_verdict"] == {"verified": round(550 / 970, 3)}
    assert summary["work_token_shares"] == {
        "verify": round(550 / 1270, 3), "write": round(450 / 1270, 3), "read": round(100 / 1270, 3),
        "plan": round(20 / 1270, 3), "handoff": round(70 / 1270, 3), "other": round(80 / 1270, 3)}


def test_groups_split_models_harnesses_and_subagents(project, store):
    chat = store.new_chat(project)
    tasks = [("m1", "rev1", ""), ("m1", "rev1", ""), ("m1", "rev2", ""), ("m2", "rev1", ""), ("m1", "rev1", "x")]
    for model, revision, parent in tasks:
        task_id = store.add_task(chat, "t", model, project, mode="code", parent_id=parent)
        store.record_event(task_id, {"type": "task_start", "harness": {"revision": revision}})
        store.finish_task(task_id, success=True, result="", reason="finished", steps=4)
    research = store.add_task(chat, "t", "m1", project, mode="research")
    store.finish_task(research, success=True, result="", reason="finished")
    running = store.add_task(chat, "t", "m1", project, mode="code")  # not finished: not counted
    assert running

    groups = audit.grouped(audit.collect(store))
    assert [(g["model"], g["harness"], g["subagent"], g["tasks"]) for g in groups] == [
        ("m1", "rev1", False, 2), ("m1", "rev2", False, 1), ("m2", "rev1", False, 1), ("m1", "rev1", True, 1)]
    assert len(audit.collect(store, mode=None)) == 6
    assert len(audit.collect(store, model="m2")) == 1


def test_a_chain_counts_weak_checks_from_its_last_plan(project, store):
    chat = store.new_chat(project)
    first = store.add_task(chat, "t", "m", project, mode="code")
    second = store.add_task(chat, "t", "m", project, mode="code", continues=first)
    # One weak check in the first plan, two in the last: the first alone would give 1, a sum 3.
    weak = {first: 1, second: 2}
    for task_id, success, reason in ((first, False, "max_steps"), (second, True, "finished")):
        steps = [{"id": i, "status": "completed", "by": "check",
                  "check": f"test -f file{i}.txt" if i <= weak[task_id] else "pytest -q"} for i in (1, 2)]
        store.record_event(task_id, {"type": "plan", "steps": steps})
        store.finish_task(task_id, success=success, result="", reason=reason)

    [chain] = audit.chained(audit.collect(store))
    assert chain.plan_by_weak_check == 2


def test_cli_prints_the_audit(project, capsys):
    store = Store()
    chat = store.new_chat(project)
    task_id = store.add_task(chat, "t", "m", project, mode="code")
    store.record_event(task_id, {"type": "tool_call", "id": "1", "name": "Bash", "args": {"command": "sed -i s/a/b/ x.py"}})
    store.record_event(task_id, {"type": "tool_result", "id": "1", "name": "Bash", "output": "[exit code 0]"})
    store.finish_task(task_id, success=True, result="", reason="finished", steps=2)
    store.close()

    assert main(["audit", "--json", "--tasks"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["groups"][0]["bash_edit"] == 1 and printed["tasks"][0]["task_id"] == task_id
    assert main(["audit", "--since", "1d"]) == 0 and "audit of 1 task" in capsys.readouterr().out
    assert main(["audit", "--since", "yesterday"]) == 1


def test_handoffs_are_measured_by_what_the_next_session_repeated(llm, registry, project, store, capsys):
    """H19g: the cost of a handoff shows in the first steps after it, counted from the tool calls themselves."""
    import shlex
    import sys
    from pathlib import Path

    python = shlex.quote(Path(sys.executable).as_posix())
    registry.models["test"].context_length = 1000
    (project / "a.txt").write_text("hello\n", encoding="utf-8")
    (project / "check.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    llm.add_tool_calls([("Write", {"file_path": "b.txt", "content": "new\n"})], prompt_tokens=100)
    llm.add_tool_calls([("Bash", {"command": f"{python} check.py"})], prompt_tokens=700)
    llm.add_text("## Next\nEdit a.txt.\n\n## Do not retry\nNone\n\n## Decisions\nNone\n\n## Done\nWrote b.txt; "
                 "the check passes.")
    llm.add_tool_calls([("Bash", {"command": f"{python} check.py"})])  # it passed already and nothing changed
    llm.add_tool_calls([("Read", {"file_path": "a.txt"})])
    llm.add_tool_calls([("Edit", {"file_path": "a.txt", "old_string": "helo", "new_string": "bye"})])  # from memory
    llm.add_tool_calls([("Edit", {"file_path": "a.txt", "old_string": "hello", "new_string": "bye"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    record_run(store, registry, project, approver=lambda *a, **k: True)
    [found] = audit.collect(store)

    assert found.handoffs == 1 and (found.handoff_digests, found.handoff_truncated, found.handoff_retried) == (0, 0, 0)
    assert found.rework_reruns == 1 and found.rework_edit_misses == 1
    assert found.steps_to_progress == [4]  # the fourth step of the new session was its first change
    assert found.notes_coverage == [1.0] and found.notes_contradictions == 0
    summary = audit.summarize([found])
    assert summary["steps_to_progress_median"] == 4 and summary["notes_file_coverage"] == 1
    assert summary["success_by_handoffs"] == {"1": 1.0} and summary["handoff_truncated_rate"] == 0


def test_notes_that_were_cut_off_or_contradict_the_checks_are_counted(project, store):
    chat = store.new_chat(project)
    task_id = store.add_task(chat, "t", "m", project, mode="code")
    for event in ({"type": "tool_call", "id": "1", "name": "Write", "args": {"file_path": "src/a.py", "content": "x"}},
                  {"type": "tool_result", "id": "1", "name": "Write", "output": "Wrote src/a.py", "is_error": False},
                  {"type": "tool_call", "id": "2", "name": "Bash", "args": {"command": "npm test"}},
                  {"type": "tool_result", "id": "2", "name": "Bash", "output": "1 failed\n[exit code 1]", "is_error": False},
                  {"type": "handoff", "source": "model", "notes": "All tests pass. Next: polish.", "truncated": True},
                  {"type": "continuation", "session": 2},
                  {"type": "handoff", "source": "digest", "notes": "- Glob() -> x", "retried": True},
                  {"type": "continuation", "session": 3}):
        store.record_event(task_id, event)
    store.finish_task(task_id, success=False, result="r", reason="sessions_exhausted")
    [found] = audit.collect(store)
    assert (found.handoffs, found.handoff_digests, found.handoff_truncated, found.handoff_retried) == (2, 1, 1, 1)
    assert found.notes_contradictions == 1 and found.notes_coverage == [0.0]  # "a.py" is not in the notes
    summary = audit.summarize([found])
    assert summary["handoff_digest_rate"] == 0.5 and summary["ended_unfinished"] == {"sessions_exhausted": 1}
    assert summary["success_by_handoffs"] == {"2+": 0.0}


def test_show_prints_each_handoff_with_the_programs_record(project, capsys):
    store = Store()
    chat = store.new_chat(project)
    task_id = store.add_task(chat, "t", "m", project, mode="code")
    store.record_event(task_id, {
        "type": "handoff", "source": "model", "notes": "## Next\nFix carve().", "truncated": True, "retried": False,
        "tokens": 1200, "context": 5300,
        "facts": {"files": [{"path": "src/terrain.js", "created": False, "step": 9}],
                  "checks": [{"command": "npm run build", "exit_code": 1, "passed": False, "stale": False}]}})
    store.finish_task(task_id, success=True, result="done", reason="finished")
    store.close()
    assert main(["show", chat]) == 0 and "Fix carve()" not in capsys.readouterr().out
    assert main(["show", chat, "--handoffs"]) == 0
    shown = capsys.readouterr().out
    assert "handoff 1 · 1,200 tokens at 5,300 of context · cut off" in shown and "Fix carve()" in shown
    assert "src/terrain.js (modified, last changed in step 9)" in shown and "`npm run build`: FAILED" in shown
