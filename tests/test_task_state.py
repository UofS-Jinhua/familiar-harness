"""H17a: task boundaries, retained Git trees and continuation checks against real files."""

import sys
from dataclasses import replace
from pathlib import Path

import pytest

from familiar.agent import ChatSession
from familiar.agent.chat import STALE_STATUSES, format_history
from familiar.agent.checks import MAX_RERUNS, Check, CheckLog
from familiar.agent.handoff import MAX_TASK_STATE_CHARS, interrupted_operation, render_task_state
from familiar.agent.prompts import build_session_message
from familiar.agent.task_state import Closure, closure_state, read_closure
from familiar.store import Store
from familiar.tools.workspace import Workspace
from familiar.worktree import direct, git, manager

PYTHON = f'"{Path(sys.executable).as_posix()}"'
FINISH = ("finish", {"success": True, "summary": "done"})
RULES = "task-state,checkpoints,plan-checks,carry-steers,handoff-facts"
CHECKER = ('from pathlib import Path\nimport sys\n'
           'assert Path(sys.argv[1]).read_text(encoding="utf-8") == "ok\\n"\n'
           'print("checked " + sys.argv[1])\n')


@pytest.fixture(autouse=True)
def task_state_rules(monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", RULES)


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path / "state.db")
    yield value
    value.close()


@pytest.fixture
def repo(project):
    git.git("init", "-q", "-b", "main", cwd=project)
    git.git("config", "user.name", "Test", cwd=project)
    git.git("config", "user.email", "test@example.com", cwd=project)
    (project / "check.py").write_text(CHECKER, encoding="utf-8")
    git.git("add", ".", cwd=project)
    git.git("commit", "-qm", "initial", cwd=project)
    return project


def session(registry, root, store, **options):
    options.setdefault("subtasks", False)
    return ChatSession(registry, root, store=store, model_commit_messages=False,
                       approver=lambda *_: True, **options)


def queue(llm, *calls):
    for call in calls:
        llm.add_tool_calls([call])


def steps():
    return [{"step": "first verified", "check": f"{PYTHON} check.py a.txt", "accept": "first is ok"},
            {"step": "second verified", "check": f"{PYTHON} check.py b.txt"},
            {"step": "reported done"},
            {"step": "remaining", "check": f"{PYTHON} check.py todo.txt"}]


def prepare_run(llm):
    queue(llm, ("Plan", {"steps": steps()}),
          ("Write", {"file_path": "a.txt", "content": "ok\n"}),
          ("Write", {"file_path": "b.txt", "content": "ok\n"}),
          ("Bash", {"command": steps()[0]["check"]}),
          ("Bash", {"command": steps()[1]["check"]}),
          ("Plan", {"update": [{"id": 2, "status": "completed"}, {"id": 3, "status": "completed"}]}))


def stop_run(llm, chat, store):
    prepare_run(llm)
    boundaries = []

    def observe(event):
        if event["type"] == "tool_call":
            record = store.tasks(chat.chat_id)[-1]
            boundaries.append(record)
            if event["name"] == "Write" and event["args"]["file_path"] == "a.txt":
                chat.steer("Keep the existing API. 保留接口。")
        if event["type"] == "tool_result" and event["name"] == "Plan" and chat._task_plan[2]["by"] == "self":
            chat.agent.stop_event.set()

    chat.on_event = observe
    assert chat.run("complete the files").reason == "stopped"
    return store.tasks(chat.chat_id)[-1], boundaries


def test_user_stop_saves_boundaries_evidence_and_next_message_without_reruns(llm, registry, repo, store):
    chat = session(registry, repo, store)
    stopped, boundaries = stop_run(llm, chat, store)
    state = stopped.state
    assert set(state) == {"notes", "steers", "files", "checks", "plan", "last_checkpoint"}
    assert [s["by"] for s in state["plan"]] == ["check", "check", "self", ""]
    assert all("→ exit 0" in s["evidence"] for s in state["plan"][:2])
    assert [s["checkpoint"] for s in state["plan"][:3]] == [
        f"refs/familiar/checkpoints/{stopped.id}/{i}" for i in (1, 2, 3)]
    assert state["last_checkpoint"] == state["plan"][2]["checkpoint"]
    assert state["steers"] == ["Keep the existing API. 保留接口。"]
    # Before the first tool and between writes, only the last plan boundary is durable, not each agent step.
    assert boundaries[0].state == {}
    assert boundaries[1].finished is None and boundaries[1].state["plan"][0]["status"] == "pending"
    assert boundaries[2].state["files"] == [] and boundaries[3].state["files"] == []
    assert boundaries[4].state["plan"][0]["by"] == "check"
    assert boundaries[4].state["last_checkpoint"].endswith("/1")
    # Normal stop cleaned refs, but the saved state keeps the names for provenance.
    assert git.out("for-each-ref", "refs/familiar/checkpoints/", cwd=repo) == ""
    root = chat.worktree.path
    (root / "a.txt").write_text("broken\n", encoding="utf-8")
    queue(llm, FINISH)
    events = []
    next_chat = session(registry, repo, store, chat_id=chat.chat_id, on_event=events.append)
    assert next_chat.run("explain what remains").success
    opening = llm.requests[-1]["messages"][1]["content"]
    assert "### Where the previous run stopped" in opening and STALE_STATUSES not in opening
    assert opening.index("Verified steps:") < opening.index("Self-reported completed steps:") < opening.index("Unfinished steps:")
    assert "first verified —" in opening and "→ exit 0" in opening and "reported done (not verified)" in opening
    assert f"remaining; check: `{steps()[3]['check']}`" in opening
    assert "Keep the existing API. 保留接口。" in opening
    assert not next_chat.agent.checks.latest() and not any(e["type"] == "checks_rerun" for e in events)
    assert store.tasks(chat.chat_id)[-1].state == {}


@pytest.mark.parametrize("isolated", [True, False])
def test_continue_rechecks_and_demotes_only_the_failed_step(llm, registry, repo, store, isolated):
    chat = session(registry, repo, store, isolate=isolated)
    stopped, _ = stop_run(llm, chat, store)
    root = chat.agent.workspace.root
    (root / "a.txt").write_text("broken\n", encoding="utf-8")
    queue(llm, ("Plan", {"update": [{"id": 4, "status": "in_progress"}]}), FINISH)
    events = []
    resumed = session(registry, repo, store, isolate=isolated, chat_id=chat.chat_id, on_event=events.append)
    result = resumed.run("ignored", continues=stopped.id)
    opening = llm.requests[6]["messages"][1]["content"]
    assert "# Plan so far" not in opening and "statuses may be out of date" not in opening
    verified, remaining = opening.split("Verified steps:\n", 1)[1].split("Unfinished steps:", 1)
    assert "second verified —" in verified and "first verified —" not in verified
    assert "first verified; check:" in remaining and "its check failed when the program ran it again:" in remaining
    assert f"`{steps()[0]['check']}` → exit 1" in remaining
    assert "1. [ ] first verified" in result.plan and "2. [x] second verified" in result.plan
    [rerun] = [e for e in events if e["type"] == "checks_rerun"]
    assert (rerun["at"], rerun["count"], rerun["failed"]) == ("resume", 2, 1)
    assert "checked b.txt" in rerun["output"] and "AssertionError" in rerun["output"]
    latest = {c.command: c for c in resumed.agent.checks.latest()}
    assert latest[steps()[0]["check"]].passed is False and latest[steps()[1]["check"]].passed is True
    assert all(c.by == "program" for c in latest.values())
    [plan] = [e for e in events if e["type"] == "plan"]
    assert (plan["steps"][0]["status"], plan["steps"][0]["by"]) == ("pending", "")


def crash_run(llm, registry, repo, store, isolated):
    chat = session(registry, repo, store, isolate=isolated)
    prepare_run(llm)
    queue(llm, ("Bash", {"command": "npm install"}))
    captured = []

    def crash(event):
        if event["type"] == "tool_call" and event["name"] == "Bash" and event["args"]["command"] == "npm install":
            captured.append(store.tasks(chat.chat_id)[-1].state)
            raise KeyboardInterrupt("interrupted during the run")

    chat.on_event = crash
    with pytest.raises(KeyboardInterrupt, match="during the run"):
        chat.run("complete the files")
    stopped = store.tasks(chat.chat_id)[-1]
    assert stopped.state["plan"] == captured[0]["plan"]
    # An owner that disappeared leaves the same durable boundary, without the normal end marker.
    store._db.execute("UPDATE tasks SET finished = NULL, owner = '1:1' WHERE id = ?", (stopped.id,))
    return chat, store.tasks(chat.chat_id)[-1]


@pytest.mark.parametrize("isolated", [True, False])
def test_crash_opening_unknown_effect_changed_files_and_cleanup(llm, registry, repo, store, isolated):
    chat, crashed = crash_run(llm, registry, repo, store, isolated)
    root = chat.agent.workspace.root
    (root / "after.txt").write_text("after checkpoint\n", encoding="utf-8")
    (root / "b.txt").write_text("still ok?\n", encoding="utf-8")
    args = () if isolated else (f"--git-dir={chat.snapshot.git_dir}",)
    assert len(git.out(*args, "for-each-ref", "refs/familiar/checkpoints/", cwd=repo).splitlines()) == 3
    index = (Path(git.out("rev-parse", "--path-format=absolute", "--git-path", "index", cwd=root)) if isolated
             else chat.snapshot.git_dir / "index")
    before = index.read_bytes()
    resumed = session(registry, repo, store, chat_id=chat.chat_id, isolate=isolated)
    # Build the opening before running checks or committing: comparing trees preserves index and files.
    resumed._workspace()
    resume = resumed._resume(crashed)
    assert index.read_bytes() == before and resume.changed == ["after.txt", "b.txt"]
    assert resume.interrupted == "`Bash command=npm install` was interrupted; check its effect before going on"
    queue(llm, FINISH)
    assert resumed.run("", continues=crashed.id).success
    opening = llm.requests[-1]["messages"][1]["content"]
    assert resume.interrupted in opening and "Files changed since the last checkpoint" in opening
    assert "- after.txt\n- b.txt" in opening
    assert (root / "b.txt").read_text(encoding="utf-8") == "still ok?\n"
    assert git.out(*args, "for-each-ref", "refs/familiar/checkpoints/", cwd=repo) == ""


def test_continuation_error_retains_original_refs_until_a_normal_end(llm, registry, repo, store):
    chat, crashed = crash_run(llm, registry, repo, store, True)
    resumed = session(registry, repo, store, chat_id=chat.chat_id)

    def crash(event):
        if event["type"] == "tool_call" and event["name"] == "Read":
            raise KeyboardInterrupt("another interruption")

    resumed.on_event = crash
    queue(llm, ("Read", {"file_path": "a.txt"}))
    with pytest.raises(KeyboardInterrupt, match="another interruption"):
        resumed.run("", continues=crashed.id)
    assert git.out("for-each-ref", "refs/familiar/checkpoints/", cwd=repo)
    queue(llm, FINISH)
    final = session(registry, repo, store, chat_id=chat.chat_id)
    assert final.run("", continues=resumed.task_id).success
    assert git.out("for-each-ref", "refs/familiar/checkpoints/", cwd=repo) == ""


def test_evidence_survives_writes_after_verification(llm, registry, repo, store):
    chat = session(registry, repo, store)
    prepare_run(llm)
    queue(llm, ("Write", {"file_path": "later.txt", "content": "later\n"}),
          ("Plan", {"update": [{"id": 4, "status": "in_progress"}]}))

    def stop(event):
        if event["type"] == "tool_result" and event["name"] == "Plan" and chat._task_plan[3]["status"] == "in_progress":
            chat.agent.stop_event.set()

    chat.on_event = stop
    chat.run("complete the files")
    state = store.tasks(chat.chat_id)[-1].state
    assert all(s["by"] == "check" and "→ exit 0" in s["evidence"] for s in state["plan"][:2])
    assert all(c["stale"] for c in state["checks"])
    assert state["files"][-1]["path"] == "later.txt"


def test_new_message_reads_crash_state_without_reruns_or_ref_cleanup(llm, registry, repo, store):
    chat, crashed = crash_run(llm, registry, repo, store, True)
    (chat.worktree.path / "after.txt").write_text("new\n", encoding="utf-8")
    queue(llm, FINISH)
    fresh = session(registry, repo, store, chat_id=chat.chat_id)
    assert fresh.run("explain the unfinished work").success
    opening = llm.requests[-1]["messages"][1]["content"]
    assert "Where the previous run stopped" in opening and "was interrupted; check its effect" in opening
    assert "- after.txt" in opening and not fresh.agent.checks.latest()
    assert git.out("for-each-ref", f"refs/familiar/checkpoints/{crashed.id}/", cwd=repo)


@pytest.mark.parametrize("setting", ["off", "checkpoints,plan-checks,carry-steers,handoff-facts"])
def test_feature_off_keeps_legacy_state_and_opening_exactly(llm, registry, repo, store, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    chat = session(registry, repo, store, max_steps=1, step_extension="off")
    queue(llm, ("Plan", {"steps": [{"step": "remaining"}]}))
    llm.add_text("Next: finish the remaining step. " * 6)
    assert chat.run("complete the files").reason == "max_steps"
    record = store.tasks(chat.chat_id)[-1]
    assert set(record.state) == {"notes", "steers", "files", "checks"}
    expected = ("## Earlier tasks in this chat (for reference)\n\n### Task 1\ncomplete the files\n\n"
                f"### Result 1 (not completed)\n{record.result}\n\n"
                f"### Plan 1 when it stopped ({STALE_STATUSES})\n1. [ ] remaining\n\n---")
    assert format_history([record]) == expected
    # Even a new-format record is ignored when the behavior is switched off.
    record.state["plan"] = [{"id": 1, "step": "not shown"}]
    assert format_history([record]) == expected
    queue(llm, FINISH)
    resumed = session(registry, repo, store, chat_id=chat.chat_id)
    assert resumed.run("", continues=record.id).success
    opening = llm.requests[-1]["messages"][1]["content"]
    expected_opening = build_session_message(
        record.task, format_history(store.tasks(chat.chat_id)[:1], continued=record.id),
        [(0, record.state["notes"])], continuation=1, plan=record.plan)
    assert opening == expected_opening
    assert "# Plan so far" in opening and "Where the previous run stopped" not in opening
    assert not any(e["type"] == "checks_rerun" for e in store.events(resumed.task_id))


def test_old_record_falls_back_and_missing_ref_is_omitted(llm, registry, repo, store):
    chat_id = store.new_chat(repo)
    task_id = store.add_task(chat_id, "legacy task", "test", repo)
    store.finish_task(task_id, success=False, result="stopped", reason="stopped", plan="1. [ ] remaining",
                      state={"notes": "Next: finish it", "steers": []})
    assert "Plan 1 when it stopped" in format_history(store.tasks(chat_id))
    queue(llm, FINISH)
    resumed = session(registry, repo, store, chat_id=chat_id, isolate=False)
    resumed.run("", continues=task_id)
    assert "# Plan so far" in llm.requests[-1]["messages"][1]["content"]
    assert not resumed._checkpoint([], since=f"refs/familiar/checkpoints/{task_id}/1")


def test_interrupted_operation_selects_last_unmatched_call_and_section_is_bounded():
    events = [{"type": "tool_call", "id": "1", "name": "Bash", "args": {"command": "first"}},
              {"type": "tool_call", "id": "2", "name": "Bash", "args": {"command": "last"}},
              {"type": "tool_call", "id": "3", "name": "Read", "args": {"file_path": "done"}},
              {"type": "tool_result", "id": "3", "output": "done"}]
    assert interrupted_operation(events).startswith("`Bash command=last` was interrupted")
    assert interrupted_operation(events[-2:]) == "" and interrupted_operation([]) == ""
    state = {"plan": [{"id": 1, "step": "long " * 2000, "status": "pending", "by": "", "check": ""}]}
    assert len(render_task_state(state)) < MAX_TASK_STATE_CHARS + 60


def test_resume_reruns_use_the_existing_check_limit_and_deduplicate(project):
    (project / "check.py").write_text(CHECKER, encoding="utf-8")
    (project / "ok.txt").write_text("ok\n", encoding="utf-8")
    commands = [f"{PYTHON} check.py ok.txt {i}" for i in range(MAX_RERUNS + 2)]
    checks = CheckLog()
    output, count, failed = checks.rerun(Workspace(project), checks=[Check(c, None, None) for c in commands + commands])
    assert (count, failed) == (MAX_RERUNS, 0) and "checked ok.txt" in output
    assert [c.command for c in checks.latest()] == commands[-MAX_RERUNS:]


def test_changed_since_limits_paths_and_does_not_restore_or_stage(repo):
    snapshot = direct.take(repo)
    _, [ref] = snapshot.checkpoint("task", [1], "")
    before = (snapshot.git_dir / "index").read_bytes()
    for number in range(12):
        (repo / f"new-{number:02}.txt").write_text("new\n", encoding="utf-8")
    assert direct.changed_since(repo, ref) == [f"new-{number:02}.txt" for number in range(10)]
    assert (snapshot.git_dir / "index").read_bytes() == before
    assert len(list(repo.glob("new-*.txt"))) == 12
    (repo / " leading space.txt").write_text("new\n", encoding="utf-8")
    assert direct.changed_since(repo, ref)[0] == " leading space.txt"


@pytest.mark.parametrize("isolate", [False, True])
def test_changed_paths_lists_untracked_files_and_not_deleted_ones(repo, isolate):
    """Both start comparisons return all new and modified paths, excluding deletions and leaving the index alone."""
    (repo / "deleted.txt").write_text("delete me\n", encoding="utf-8")
    git.git("add", "deleted.txt", cwd=repo)
    git.git("commit", "-qm", "add a file to delete", cwd=repo)
    if isolate:
        worktree = manager.prepare(repo, "escape-start").worktree
        root = worktree.path
        base = git.head(root)
        index = Path(git.out("rev-parse", "--path-format=absolute", "--git-path", "index", cwd=root))
    else:
        snapshot = direct.take(repo)
        root, base, index = snapshot.work_tree, snapshot.tree, snapshot.git_dir / "index"
    before = index.read_bytes()

    (root / "check.py").write_text("print('changed')\n", encoding="utf-8")
    (root / "deleted.txt").unlink()
    names = [f"new-{number:02}.txt" for number in range(12)]
    for name in names:
        (root / name).write_text("new\n", encoding="utf-8")

    paths = manager.changed_paths(worktree, base) if isolate else direct.changed_paths(root, base)
    assert paths == ["check.py", *names]
    assert index.read_bytes() == before


def test_git_comparison_failure_omits_paths_without_disabling_checkpoints(llm, registry, repo, store):
    chat, crashed = crash_run(llm, registry, repo, store, True)
    index = Path(git.out("rev-parse", "--path-format=absolute", "--git-path", "index", cwd=chat.worktree.path))
    before = index.read_bytes()
    index.write_bytes(b"invalid index")
    try:
        assert chat._checkpoint([], since=crashed.state["last_checkpoint"]) == []
        assert not chat._checkpoint_failed
    finally:
        index.write_bytes(before)


def test_child_plan_does_not_change_the_parent_state(llm, registry, repo, store):
    registry.models["test"].context_length = 32768
    chat = session(registry, repo, store, subtasks=True)
    queue(llm, ("Plan", {"steps": [{"step": "parent still pending"}]}),
          ("Task", {"instructions": "Write a file and complete your own plan", "read_only": False}),
          ("Plan", {"steps": [{"step": "child done", "status": "completed"}]}),
          ("Write", {"file_path": "child.txt", "content": "child\n"}), FINISH)
    chat.on_event = lambda e: chat.agent.stop_event.set() if e["type"] == "tool_result" and e["name"] == "Task" else None
    assert chat.run("delegate one part").reason == "stopped"
    record = store.tasks(chat.chat_id)[-1]
    assert [(s["step"], s["status"], s["by"]) for s in record.state["plan"]] == [("parent still pending", "pending", "")]
    assert "last_checkpoint" not in record.state
    [child] = store.tasks(chat.chat_id, parent_id=record.id)
    assert any(e["type"] == "plan" for e in store.events(child.id))


def test_legacy_passed_labels_do_not_create_missing_evidence_on_a_new_boundary(llm, registry, repo, store):
    chat_id = store.new_chat(repo)
    task_id = store.add_task(chat_id, "legacy task", "test", repo)
    plan = f"1. [x] old verified (check: `{steps()[0]['check']}`, passed)\n2. [ ] remaining"
    store.finish_task(task_id, success=False, result="stopped", reason="stopped", plan=plan,
                      state={"notes": "Next: finish it", "steers": []})
    queue(llm, ("Plan", {"update": [{"id": 2, "status": "in_progress"}]}))
    resumed = session(registry, repo, store, chat_id=chat_id, isolate=False)
    resumed.on_event = lambda e: resumed.agent.stop_event.set() if e["type"] == "tool_result" else None
    resumed.run("", continues=task_id)
    assert plan in llm.requests[-1]["messages"][1]["content"]
    [first, _] = store.tasks(chat_id)[-1].state["plan"]
    assert first["by"] == "self" and "evidence" not in first


def test_viewpage_continuation_reuses_recorded_tool_arguments(llm, registry, repo, store, monkeypatch):
    from familiar.tools.browser import find_browser

    monkeypatch.delenv("FAMILIAR_BROWSER")
    browser = find_browser()
    if browser is None:
        pytest.skip("no Chrome, Edge or Chromium on this machine")
    monkeypatch.setenv("FAMILIAR_BROWSER", str(browser))
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",page-checks")
    chat = session(registry, repo, store)
    queue(llm, ("Plan", {"steps": [{"step": "page works", "check": "ViewPage index.html"}, {"step": "later"}]}),
          ("Write", {"file_path": "index.html", "content": '<p id="value">ok</p>'}),
          ("ViewPage", {"url": "index.html", "steps": [{"eval": "document.querySelector('#value').textContent", "expect": "ok"}]}))
    chat.on_event = lambda e: chat.agent.stop_event.set() if e["type"] == "tool_result" and e["name"] == "ViewPage" else None
    assert chat.run("complete the page").reason == "stopped"
    stopped = store.tasks(chat.chat_id)[-1]
    assert stopped.state["plan"][0]["by"] == "check"
    store.record_event(stopped.id, {"type": "tool_call", "id": "interrupted-page", "name": "ViewPage",
                                   "args": {"url": "index.html", "steps": [{"eval": "'other'", "expect": "other"}]}})
    (chat.worktree.path / "index.html").write_text('<p id="value">broken</p>', encoding="utf-8")
    queue(llm, FINISH)
    resumed = session(registry, repo, store, chat_id=chat.chat_id)
    assert resumed.run("", continues=stopped.id).success
    [event] = [e for e in store.events(resumed.task_id) if e["type"] == "checks_rerun"]
    assert event["at"] == "resume" and event["failed"] == 1
    assert "[FAILED]" in event["output"] and "broken" in event["output"]
    assert "its check failed when the program ran it again" in llm.requests[3]["messages"][1]["content"]


CLOSURE = Closure(
    dropped={3: ("test -f page.html || true", "always passes")},
    reopened=[1, 2],
    open_findings={1: "one.txt needs a greeting"},
    unreviewed=[5, 4],
    reopen_base={1: "a" * 40},
    review_rounds={1: 1, 2: 2},
)
STORED_CLOSURE = {
    "dropped_checks": {"3": ["test -f page.html || true", "always passes"]},
    "reopened": [1, 2],
    "open_findings": {"1": "one.txt needs a greeting"},
    "unreviewed": [5, 4],
    "reopen_base": {"1": "a" * 40},
    "review_rounds": {"1": 1, "2": 2},
}


def test_closure_state_writes_the_stored_form():
    """Keep the stored keys and values stable, including which lists keep their order."""
    assert closure_state(replace(CLOSURE, reopened=[2, 1])) == STORED_CLOSURE
    assert closure_state(Closure()) == {}


def test_read_closure_reads_the_stored_form_and_old_records():
    """Read step ids as integers and give older records empty state for absent fields."""
    assert read_closure(STORED_CLOSURE) == CLOSURE
    assert read_closure({}) == Closure()
    old = {key: STORED_CLOSURE[key] for key in ("dropped_checks", "reopened", "open_findings", "unreviewed")}
    assert read_closure(old) == replace(CLOSURE, reopen_base={}, review_rounds={})
