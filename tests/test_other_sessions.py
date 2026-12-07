"""H9f: real store, git/worktrees and the first user message sent over HTTP."""

from datetime import datetime

import pytest

from familiar.agent import Agent, ChatSession
from familiar.agent.other_sessions import BOUNDARY, SEARCH_BOUNDARY, HEADING, other_sessions
from familiar.agent.rules import feature
from familiar.config import chat_dir
from familiar.memory import add_memory, clean_proposals
from familiar.store import Store
from familiar.worktree import git, manager

FINISH = ("finish", {"success": True, "summary": "done"})
NOTES = "## Next\nContinue checking the files.\n\n## Done\nListed files.\n\n## Decisions\nKeep the interface.\n\n## Do not retry\nNone."
WHEN = 1_800_000_000


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "sessions.db")
    yield db
    db.close()


@pytest.fixture
def repo(project):
    git.git("init", "-q", "-b", "main", cwd=project)
    git.git("config", "user.name", "Test", cwd=project)
    git.git("config", "user.email", "test@example.com", cwd=project)
    (project / "base.txt").write_text("base\n", encoding="utf-8")
    git.git("add", ".", cwd=project)
    git.git("commit", "-qm", "initial", cwd=project)
    return project


def peer(store, project, title, *, task="", reason="finished", verdict="", when=WHEN):
    chat = store.new_chat(project, title)
    store._db.execute("UPDATE chats SET created = ? WHERE id = ?", (when, chat))
    if task:
        task_id = store.add_task(chat, task, "test", project)
        store.finish_task(task_id, success=reason == "finished", result="private result", reason=reason, verdict=verdict)
        store._db.execute("UPDATE tasks SET created = ? WHERE id = ?", (when, task_id))
    return chat


def branch_for(store, repo, chat, files, commits=1):
    wt = manager.prepare(repo, chat).worktree
    store.set_chat_branch(chat, wt.branch, wt.base)
    for n in range(commits):
        for file in files:
            target = wt.path / file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"{chat}: {n}\n", encoding="utf-8")
        assert manager.commit_changes(wt, lambda diff: "update files") is not None
    return wt


def first_user(request):
    return next(message["content"] for message in request["messages"] if message["role"] == "user")


def section(request):
    text = first_user(request)
    start = text.index(HEADING)
    boundary = SEARCH_BOUNDARY if feature("search-history") else BOUNDARY
    return text[start:text.index(boundary, start) + len(boundary)]


@pytest.mark.parametrize("mode", ["code", "research", "write"])
def test_only_current_chat_has_no_section(llm, registry, project, store, tmp_path, mode):
    peer(store, tmp_path, "Another project", task="must not leak")
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False, mode=mode).run("do it")
    assert HEADING not in first_user(llm.requests[0])


@pytest.mark.parametrize("closed_action", ["merge", "discard"])
def test_summary_outcomes_branches_order_and_original_folder(llm, registry, repo, store, closed_action):
    direct = peer(store, repo, "Direct", task="Update docs\nprivate second line", when=WHEN + 120)
    pending = peer(store, repo, "Pending", task="Fix checks", verdict="failing", when=WHEN + 60)
    closed = peer(store, repo, "Closed", task="Add helper", when=WHEN)
    branch_for(store, repo, pending, ["pending.txt"], commits=2)
    wt = branch_for(store, repo, closed, ["closed.txt"])
    if closed_action == "merge":
        assert manager.merge(wt, lambda diff: "merge helper").status == "merged"
    else:
        assert manager.discard(wt) == []
    assert store.chat(closed).branch == wt.branch and manager.load(repo, closed) is None
    assert not git.succeeds("config", "--get", f"branch.{wt.branch}.la-baseline", cwd=repo)
    # A subtask is newer, but the summary must still describe the last main task.
    child = store.add_task(direct, "private child task", "test", repo, parent_id=store.tasks(direct)[0].id)
    store.finish_task(child, success=False, result="private child result", reason="error", verdict="failing")
    current = store.new_chat(repo, "Current")
    add_memory(repo, clean_proposals(["Keep public APIs stable"]))
    llm.add_tool_calls([FINISH])
    chat = ChatSession(registry, repo, store=store, chat_id=current, model_commit_messages=False)
    chat.run("inspect the project")
    text = first_user(llm.requests[0])
    block = section(llm.requests[0])
    expected = [
        f'- "Direct" | {datetime.fromtimestamp(WHEN + 120):%Y-%m-%d %H:%M} | Update docs; completed | direct in folder',
        f'- "Pending" | {datetime.fromtimestamp(WHEN + 60):%Y-%m-%d %H:%M} | Fix checks; failed checks | pending 2 commits',
        f'- "Closed" | {datetime.fromtimestamp(WHEN):%Y-%m-%d %H:%M} | Add helper; completed | closed',
    ]
    assert block == "\n".join([HEADING, *expected, SEARCH_BOUNDARY])
    assert text.index("Project memory") < text.index(HEADING) < text.index("# Task")
    assert "Current" not in block and current not in block and "private" not in block
    assert chat.worktree.work_dir != repo


@pytest.mark.parametrize("reason,verdict,outcome", [
    ("finished", "unverified", "completed"), ("implicit_finish", "", "completed"),
    ("finished", "failing", "failed checks"), ("max_steps", "failing", "failed checks"),
    ("max_steps", "", "unfinished"), ("stalled", "", "unfinished"), ("budget", "", "unfinished"),
    ("rework_limit", "", "unfinished"), ("stopped", "", "unfinished"), ("error", "", "unfinished"),
    ("", "", "unfinished"),
])
def test_task_endings(project, store, reason, verdict, outcome):
    current = store.new_chat(project, "Current")
    peer(store, project, "Peer", task="Last task", reason=reason, verdict=verdict)
    assert f"Last task; {outcome} | direct in folder" in other_sessions(store, project, current)


def test_latest_five_and_no_tasks_yet(llm, registry, project, store):
    for n in range(7):
        peer(store, project, f"Peer {n}", when=WHEN + n * 60)
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False).run("look")
    block = section(llm.requests[0])
    assert [line.split('"')[1] for line in block.splitlines() if line.startswith("- ")] == [
        "Peer 6", "Peer 5", "Peer 4", "Peer 3", "Peer 2"]
    assert block.count("no tasks yet") == 5 and len(block) <= 800


def test_active_old_chat_is_not_lost_to_the_store_default_limit(project, store):
    current = store.new_chat(project, "Current")
    old = peer(store, project, "Active old chat", when=WHEN)
    for n in range(24):
        peer(store, project, f"Newer {n}", when=WHEN + n + 1)
    task = store.add_task(old, "Recent work", "test", project)
    store._db.execute("UPDATE tasks SET created = ? WHERE id = ?", (WHEN + 3600, task))
    block = other_sessions(store, project, current)
    assert block.splitlines()[1].startswith('- "Active old chat"')
    assert block.count("\n- ") == 5


def test_cap_drops_whole_oldest_rows_and_preserves_boundary(llm, registry, project, store):
    for n in range(7):
        peer(store, project, f"Peer {n} " + "title " * 80, task="task " * 500, when=WHEN + n * 60)
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False).run("look")
    block = section(llm.requests[0])
    rows = block.splitlines()[1:-1]
    assert 0 < len(rows) < 5 and len(block) <= 800 and block.endswith(SEARCH_BOUNDARY)
    assert [int(row.split('"')[1].split()[1]) for row in rows] == list(range(6, 6 - len(rows), -1))
    assert all(row.endswith("; completed | direct in folder") for row in rows)
    assert all("..." in row and "task " in row for row in rows)


@pytest.mark.parametrize("current_pending", [False, True])
def test_merge_conflicts_include_current_branch_and_shorten_file_lists(
        llm, registry, repo, store, current_pending):
    current = store.new_chat(repo, "Current")
    left = current if current_pending else peer(store, repo, "Left")
    right = peer(store, repo, "Right")
    shared = [f"shared-{n}.txt" for n in range(6)]
    branch_for(store, repo, left, shared)
    branch_for(store, repo, right, shared)
    llm.add_tool_calls([FINISH])
    ChatSession(registry, repo, store=store, chat_id=current, isolate=current_pending,
                model_commit_messages=False).run("look")
    block = section(llm.requests[0])
    warning = next(line for line in block.splitlines() if line.startswith("Merge conflicts:"))
    assert ('"Current"' if current_pending else '"Left"') in warning and '"Right"' in warning
    assert "shared-0.txt, shared-1.txt, shared-2.txt and 3 more" in warning
    assert "base.txt" not in warning and len(block) <= 800


def test_shared_user_baselines_and_other_projects_do_not_warn(repo, store):
    current = store.new_chat(repo, "Current")
    (repo / "base.txt").write_text("user changes\n", encoding="utf-8")
    first = peer(store, repo, "First")
    second = peer(store, repo, "Second")
    branch_for(store, repo, first, ["first.txt"])
    branch_for(store, repo, second, ["second.txt"])
    subproject = repo / "subproject"
    subproject.mkdir()
    outsider = peer(store, subproject, "Other project")
    branch_for(store, repo, outsider, ["first.txt", "second.txt"])
    block = other_sessions(store, repo, current)
    assert "Merge conflicts" not in block and "Other project" not in block


def test_conflicts_also_compare_branches_older_than_the_five_summaries(repo, store):
    current = store.new_chat(repo, "Current")
    for n in range(7):
        chat = peer(store, repo, f"Peer {n}", when=WHEN + n)
        if n < 2:
            branch_for(store, repo, chat, ["shared.txt"])
    block = other_sessions(store, repo, current)
    assert block.count("\n- ") == 5
    assert '- "Peer 0"' not in block and '- "Peer 1"' not in block
    assert '"Peer 0"' in block and '"Peer 1"' in block and "shared.txt" in block
    assert len(block) <= 800


def test_dense_conflicts_still_fit_and_drop_only_whole_rows(repo, store):
    current = store.new_chat(repo, "Current " + "x" * 100)
    shared = [f"folder-{n}/" + "file" * 14 + ".txt" for n in range(5)]
    branch_for(store, repo, current, shared)
    for n in range(5):
        chat = peer(store, repo, f"Peer {n} " + "y" * 100, task="task " * 80, when=WHEN + n)
        branch_for(store, repo, chat, shared)
    block = other_sessions(store, repo, current)
    assert len(block) <= 800 and block.endswith(SEARCH_BOUNDARY) and "Merge conflicts:" in block
    rows = [line for line in block.splitlines() if line.startswith("- ")]
    assert rows and all(row.endswith("pending 1 commits") for row in rows)
    assert rows[0].startswith('- "Peer 4 ')
    assert shared[0] in block


@pytest.mark.parametrize("mode", ["code", "research", "write"])
def test_project_modes_get_context_and_leave_system_and_tools_unchanged(
        llm, registry, project, store, mode):
    for title in ("First", "Second"):
        llm.add_tool_calls([FINISH])
        ChatSession(registry, project, store=store, isolate=False, mode=mode).run(title)
    assert HEADING in first_user(llm.requests[1])
    assert llm.requests[0]["messages"][0] == llm.requests[1]["messages"][0]
    assert llm.requests[0]["tools"] == llm.requests[1]["tools"]


def test_chat_and_helpers_have_no_project_snapshot(llm, registry, project, store):
    peer(store, chat_dir(), "Other Chat", task="Private chat")
    llm.add_text("hello")
    ChatSession(registry, project, store=store, mode="chat").run("hello")
    assert HEADING not in first_user(llm.requests[-1])
    peer(store, project, "Project peer", task="Other work")
    for role, mode in [("subagent", "code"), ("reader", "reader"), ("reviewer", "code")]:
        llm.add_tool_calls([FINISH])
        Agent(registry, project, role=role, mode=mode, read_only=role != "subagent").run("inspect")
        assert HEADING not in first_user(llm.requests[-1])


@pytest.mark.parametrize("mode,tool,arguments", [
    ("code", "Task", {"instructions": "Inspect files", "read_only": True}),
    ("research", "ReadPaper", {"file_path": "paper.txt", "question": "What is described?"}),
])
def test_delegated_requests_do_not_inherit_the_main_snapshot(llm, registry, project, store, mode, tool, arguments):
    registry.models["test"].context_length = 120_000  # enough room to lend a helper its own window
    peer(store, project, "Project peer", task="Other work")
    (project / "paper.txt").write_text("--- page 1 ---\nA description of routing.\n", encoding="utf-8")
    llm.add_tool_calls([(tool, arguments)])
    llm.add_tool_calls([FINISH])
    llm.add_tool_calls([FINISH])
    chat = ChatSession(registry, project, store=store, isolate=False, mode=mode)
    assert chat.run("inspect").success
    assert len(llm.requests) == 3
    assert HEADING in first_user(llm.requests[0]) and HEADING not in first_user(llm.requests[1])
    assert len(store.tasks(chat.chat_id, parent_id=chat.task_id)) == 1


def test_handoff_reuses_snapshot_and_continue_refreshes_it(llm, registry, project, store):
    other = peer(store, project, "Before handoff", task="Old task")
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    llm.add_text(NOTES)
    llm.add_tool_calls([FINISH])

    def update_on_handoff(event):
        if event["type"] == "handoff":
            store.set_title(other, "After handoff")

    chat = ChatSession(registry, project, store=store, isolate=False, on_event=update_on_handoff)
    result = chat.run("inspect")
    assert result.sessions == 2
    assert section(llm.requests[0]) == section(llm.requests[-1])
    assert "Before handoff" in section(llm.requests[-1]) and store.chat(other).title == "After handoff"
    registry.models["test"].context_length = 8192
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text(NOTES)
    stopped = ChatSession(registry, project, store=store, chat_id=chat.chat_id, isolate=False,
                          max_steps=1, step_extension="off")
    assert stopped.run("continue work").reason == "max_steps"
    store.set_title(other, "Before Continue")
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, chat_id=chat.chat_id, isolate=False).run("", continues=stopped.task_id)
    assert "Before Continue" in section(llm.requests[-1]) and "After handoff" not in section(llm.requests[-1])


def test_disabled_first_request_matches_the_original_byte_for_byte(llm, registry, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "handoff-facts,plan-checks")
    add_memory(project, clean_proposals(["Preserve public interfaces"]))
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False).run("same task")
    original = llm.requests[-1]
    peer(store, project, "Peer", task="Other work")
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False).run("same task")
    assert llm.requests[-1] == original
    monkeypatch.setenv("FAMILIAR_RULES", "handoff-facts,plan-checks,other-sessions")
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False).run("same task")
    enabled = llm.requests[-1]
    assert HEADING in first_user(enabled)
    assert first_user(enabled).replace(section(enabled) + "\n\n", "") == first_user(original)
    assert enabled["messages"][0] == original["messages"][0] and enabled["tools"] == original["tools"]


def test_a_model_role_other_than_main_still_gets_the_section(llm, registry, project, store):
    # --role picks the task's model from the registry; it is still the main agent of the task.
    registry.roles["fast"] = registry.roles["main"]
    peer(store, project, "Peer", task="Other work")
    llm.add_tool_calls([FINISH])
    ChatSession(registry, project, store=store, isolate=False, role="fast").run("do it")
    assert '"Peer"' in section(llm.requests[0])
