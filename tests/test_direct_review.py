"""Review and commits for a task that works directly in a folder (worktree/direct.py).

A folder that is not a repository, or a repository with isolation off, has no chat branch whose diff
the reviewer could read. A private snapshot records the folder when the task starts instead, and a
repository Familiar initialized gets each task's changes committed in place.
"""

import subprocess

import pytest

from familiar.agent import ChatSession
from familiar.store import Store
from familiar.worktree import direct, git
from familiar.worktree.direct import DEFAULT_GITIGNORE, commit_direct, commits_directly, init_repository, take


def sh(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "direct.db")
    yield s
    s.close()


def reviewed(registry, folder, store, **kwargs):
    return ChatSession(registry, folder, store=store, model_commit_messages=False, review=True, **kwargs)


def script_task(llm, path="util.py", content="def double(x):\n    return x * 2\n", summary="added double()"):
    llm.add_tool_calls([("Write", {"file_path": path, "content": content})])
    llm.add_tool_calls([("finish", {"success": True, "summary": summary})])


# ----- the snapshot ---------------------------------------------------------------------------------


def test_a_snapshot_shows_what_changed_and_leaves_the_folder_alone(project):
    (project / "app.py").write_text("x = 1\n", encoding="utf-8")
    (project / "node_modules" / "lib").mkdir(parents=True)
    (project / "node_modules" / "lib" / "index.js").write_text("old\n", encoding="utf-8")
    snapshot = take(project)

    (project / "app.py").write_text("x = 2\n", encoding="utf-8")
    (project / "src").mkdir()
    (project / "src" / "new.py").write_text("y = 3\n", encoding="utf-8")
    (project / "node_modules" / "lib" / "index.js").write_text("new\n", encoding="utf-8")
    (project / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    (project / "data.bin").write_bytes(b"\0" * (direct.MAX_FILE_BYTES + 1))

    assert snapshot.changed_paths() == ["app.py", "package-lock.json", "src/new.py"]
    diff = snapshot.diff()
    assert "+x = 2" in diff and "+y = 3" in diff
    # A lock file is listed in the stat but kept out of the patch, so it cannot crowd out the source.
    assert "package-lock.json" in diff and "lockfileVersion" not in diff
    assert "data.bin" in diff.splitlines()[0] and "node_modules" not in diff  # large: named; junk: absent
    assert not (project / ".git").exists() and not (project / ".gitignore").exists()
    assert git.repo_root(project) is None


def test_a_snapshot_honours_the_projects_gitignore(project):
    (project / ".gitignore").write_text("secret.txt\n", encoding="utf-8")
    snapshot = take(project)
    (project / "secret.txt").write_text("s\n", encoding="utf-8")
    (project / "shown.txt").write_text("t\n", encoding="utf-8")
    assert snapshot.changed_paths() == ["shown.txt"]


def test_the_next_task_compares_against_its_own_start(project):
    first = take(project)
    (project / "a.txt").write_text("a\n", encoding="utf-8")
    assert first.changed_paths() == ["a.txt"]
    second = take(project)  # same folder, same private git directory
    (project / "b.txt").write_text("b\n", encoding="utf-8")
    assert second.changed_paths() == ["b.txt"] and second.git_dir == first.git_dir


def test_a_folder_too_big_for_a_snapshot_says_so(project, monkeypatch):
    monkeypatch.setattr(direct, "MAX_FILES", 2)
    for name in "abc":
        (project / f"{name}.txt").write_text(name, encoding="utf-8")
    with pytest.raises(direct.SnapshotError, match="more than 2 files"):
        take(project)


# ----- review without a branch ----------------------------------------------------------------------


def test_a_task_in_a_plain_folder_is_reviewed(llm, registry, project, store):
    """The floating-island runs: a new project in an empty folder used to skip the review entirely."""
    script_task(llm)
    llm.add_tool_calls([("Read", {"file_path": "util.py"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "double() is correct."})])

    events = []
    result = reviewed(registry, project, store, on_event=events.append).run("add a double() helper")

    review = next(e for e in events if e["type"] == "review")
    assert review["clean"] and review["round"] == 1 and result.summary == "added double()"
    reviewed_task = llm.requests[2]["messages"][1]["content"]
    assert "def double" in reviewed_task and "util.py" in reviewed_task
    assert not (project / ".git").exists()


def test_a_review_that_cannot_see_the_changes_says_it_did_not_review(llm, registry, project, store, monkeypatch):
    monkeypatch.setattr(direct, "MAX_FILES", 1)
    (project / "a.txt").write_text("a", encoding="utf-8")
    (project / "b.txt").write_text("b", encoding="utf-8")
    script_task(llm)

    events = []
    result = reviewed(registry, project, store, on_event=events.append).run("add double()")

    review = next(e for e in events if e["type"] == "review")
    assert "more than 1 files" in review["skipped"] and not review["clean"]
    assert result.success and len(llm.requests) == 2  # no reviewer ran


def test_a_repository_with_isolation_off_is_reviewed_but_not_committed(llm, registry, tmp_path, store):
    repo = tmp_path / "repo"
    repo.mkdir()
    sh("init", "-q", "-b", "main", cwd=repo)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "mine.py").write_text("half-done\n", encoding="utf-8")  # the user's own uncommitted work
    sh("add", "app.py", cwd=repo)
    sh("-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-qm", "init", cwd=repo)
    script_task(llm)
    llm.add_tool_calls([("finish", {"success": True, "summary": "fine"})])

    events = []
    reviewed(registry, repo, store, on_event=events.append, isolate=False).run("add double()")

    reviewed_task = llm.requests[2]["messages"][1]["content"]
    assert "util.py" in reviewed_task and "half-done" not in reviewed_task  # this task's changes, not the user's
    assert not any(e["type"] == "task_committed" for e in events)
    assert sh("log", "--format=%s", cwd=repo).split("\n")[0] == "init"  # the user's branch is theirs


def test_a_task_that_changed_nothing_says_it_was_not_reviewed(llm, registry, project, store):
    llm.add_tool_calls([("finish", {"success": True, "summary": "nothing to change"})])
    events = []
    reviewed(registry, project, store, on_event=events.append).run("check util.py")
    review = next(e for e in events if e["type"] == "review")
    assert review["skipped"] == "this task changed no files" and not review["clean"]
    assert len(llm.requests) == 1  # no reviewer ran


@pytest.mark.parametrize("isolate", [False, True])
def test_a_continued_task_reviews_the_work_of_the_task_it_continues(llm, registry, tmp_path, store, isolate):
    """Measured: a stalled task was continued and finished in three steps; its own diff was empty, so the
    whole project went unreviewed, and nothing said so."""
    folder = tmp_path / "app"
    folder.mkdir()
    if isolate:
        sh("init", "-q", "-b", "main", cwd=folder)
        (folder / "README.md").write_text("app\n", encoding="utf-8")
        sh("add", ".", cwd=folder)
        sh("-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-qm", "init", cwd=folder)
    llm.add_tool_calls([("Write", {"file_path": "util.py", "content": "def double(x):\n    return x * 2\n"})])
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text("## Next\nCall finish: util.py is written.")
    first = reviewed(registry, folder, store, isolate=isolate, max_steps=2, step_extension="off")
    assert first.run("add a double() helper").reason == "max_steps"
    stopped = store.tasks(first.chat_id)[0]
    assert stopped.state["review_base"]

    llm.add_tool_calls([("finish", {"success": True, "summary": "double() is there"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "double() is correct."})])
    events = []
    second = reviewed(registry, folder, store, isolate=isolate, chat_id=first.chat_id, on_event=events.append)
    assert second.run("", continues=stopped.id).success

    review = next(e for e in events if e["type"] == "review")
    assert review["clean"] and "skipped" not in review
    reviewed_task = llm.requests[-1]["messages"][1]["content"]
    assert "def double" in reviewed_task and "util.py" in reviewed_task


# ----- the second look ------------------------------------------------------------------------------


def script_findings_then_fix(llm):
    script_task(llm, "half.py", "def half(x):\n    return x / 0\n", "added half()")
    llm.add_tool_calls([("finish", {"success": False, "summary": "1. half.py divides by zero."})])
    llm.add_tool_calls([("Read", {"file_path": "half.py"})])
    llm.add_tool_calls([("Edit", {"file_path": "half.py", "old_string": "x / 0", "new_string": "x / 2"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "fixed the divisor"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "fixed the divisor"})])  # memory reminder


def test_after_the_fix_the_reviewer_looks_again(llm, registry, project, store):
    script_findings_then_fix(llm)
    llm.add_tool_calls([("finish", {"success": True, "summary": "The divisor is 2 now."})])

    events = []
    result = reviewed(registry, project, store, on_event=events.append).run("add half()")

    reviews = [e for e in events if e["type"] == "review"]
    assert [(r["round"], r["clean"]) for r in reviews] == [(1, False), (2, True)]
    second = llm.requests[-1]["messages"][1]["content"]
    assert "# What you found the first time" in second and "divides by zero" in second and "x / 2" in second
    assert "fixed the divisor" in result.summary and "checked the fix: no problems left" in result.summary


def test_what_the_second_look_still_finds_is_reported_not_fixed_again(llm, registry, project, store):
    script_findings_then_fix(llm)
    llm.add_tool_calls([("finish", {"success": False, "summary": "1. half.py has no test."})])

    events = []
    result = reviewed(registry, project, store, on_event=events.append).run("add half()")

    assert [r["clean"] for r in events if r["type"] == "review"] == [False, False]
    assert "checked the fix and still found" in result.summary and "has no test" in result.summary
    assert len(llm.requests) == 8  # task 2, review 1, fix 4 (memory reminder), second review 1


def test_a_fix_that_stops_leaves_its_second_look_to_the_continue(llm, registry, project, store):
    """Measured: the fix pass ended (the process was killed), the Continue's review started over from round 1
    and never checked the earlier findings."""
    script_task(llm, "half.py", "def half(x):\n    return x / 0\n", "added half()")
    llm.add_tool_calls([("finish", {"success": False, "summary": "1. half.py divides by zero."})])
    llm.add_tool_calls([("Read", {"file_path": "half.py"})])
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})])
    llm.add_text("## Next\nChange the divisor in half.py to 2.")  # the fix pass hits the step limit
    first = reviewed(registry, project, store, max_steps=2, step_extension="off")
    assert first.run("add half()").reason == "max_steps"
    stopped = store.tasks(first.chat_id)[0]
    assert "divides by zero" in stopped.state["review_findings"]

    llm.add_tool_calls([("Read", {"file_path": "half.py"})])
    llm.add_tool_calls([("Edit", {"file_path": "half.py", "old_string": "x / 0", "new_string": "x / 2"})])
    for _ in range(2):  # finish, and the memory reminder the review issues bring
        llm.add_tool_calls([("finish", {"success": True, "summary": "fixed the divisor"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "The divisor is 2 now."})])
    events = []
    second = reviewed(registry, project, store, chat_id=first.chat_id, on_event=events.append)
    result = second.run("", continues=stopped.id)

    reviews = [e for e in events if e["type"] == "review"]
    assert [(r["round"], r["clean"]) for r in reviews] == [(2, True)]
    look = llm.requests[-1]["messages"][1]["content"]
    assert "# What you found the first time" in look and "divides by zero" in look and "x / 2" in look
    assert result.success and "checked the fix: no problems left" in result.summary


def test_a_fix_whose_changes_cannot_be_read_says_the_second_look_did_not_happen(llm, registry, project, store,
                                                                                monkeypatch):
    script_findings_then_fix(llm)
    reads = []
    real = direct.Snapshot.diff

    def diff(self, *args, **kwargs):
        reads.append(1)
        if len(reads) > 1:
            raise direct.SnapshotError("the snapshot is gone")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(direct.Snapshot, "diff", diff)
    events = []
    reviewed(registry, project, store, on_event=events.append).run("add half()")
    reviews = [e for e in events if e["type"] == "review"]
    assert [(r["round"], r.get("skipped", "")) for r in reviews] == [(1, ""), (2, "the snapshot is gone")]


def test_a_reviewer_that_fails_is_not_a_list_of_findings(llm, registry, project, store):
    """With no reply left the reviewer's request fails: that is no verdict, and nothing for the author to fix."""
    script_task(llm)

    events = []
    result = reviewed(registry, project, store, on_event=events.append).run("add double()")

    review = next(e for e in events if e["type"] == "review")
    assert review["skipped"].startswith("the review did not finish")
    assert result.summary == "added double()"


def test_the_review_prompt_asks_about_weakened_checks(llm, registry, project, store):
    script_task(llm)
    llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
    reviewed(registry, project, store).run("add double()")
    prompt = llm.requests[2]["messages"][1]["content"]
    assert "A check that was made weaker is a finding" in prompt
    assert "# What you found the first time" not in prompt


# ----- repositories Familiar initialized ------------------------------------------------------------


def test_initialize_writes_a_gitignore_and_commits_without_junk(project):
    (project / "index.html").write_text("<h1>hi</h1>\n", encoding="utf-8")
    (project / "node_modules" / "three").mkdir(parents=True)
    (project / "node_modules" / "three" / "index.js").write_text("x\n", encoding="utf-8")

    init_repository(project)

    assert (project / ".gitignore").read_text(encoding="utf-8") == DEFAULT_GITIGNORE
    assert sorted(sh("ls-files", cwd=project).split()) == [".gitignore", "index.html"]
    assert commits_directly(project) and sh("log", "--format=%s", cwd=project).strip() == "Initial commit"
    with pytest.raises(ValueError, match="already in a git repository"):
        init_repository(project)


def test_initialize_keeps_the_folders_own_gitignore(project):
    (project / ".gitignore").write_text("out/\n", encoding="utf-8")
    (project / "out").mkdir()
    (project / "out" / "built.js").write_text("x\n", encoding="utf-8")
    init_repository(project, "something else\n")
    assert (project / ".gitignore").read_text(encoding="utf-8") == "out/\n"
    assert sh("ls-files", cwd=project).split() == [".gitignore"]


def test_initialize_with_an_empty_folder_still_has_a_first_commit(project):
    init_repository(project, "")
    assert not (project / ".gitignore").exists() and git.has_commits(project)


def test_a_direct_commit_takes_only_the_tasks_files(project):
    init_repository(project)
    (project / "mine.txt").write_text("the user's\n", encoding="utf-8")
    sh("add", "mine.txt", cwd=project)  # staged by the user before the task
    snapshot = take(project)
    (project / "app.js").write_text("console.log(1)\n", encoding="utf-8")
    (project / ".gitignore").unlink()  # a deletion is a change too

    committed = commit_direct(project, snapshot.changed_paths(), lambda diff: "Add app.js", snapshot.diff())

    assert committed is not None and committed[1] == "Add app.js"
    assert sorted(sh("show", "--name-only", "--format=", "HEAD", cwd=project).split()) == [".gitignore", "app.js"]
    assert sh("diff", "--cached", "--name-only", cwd=project).split() == ["mine.txt"]  # still staged, still theirs
    assert commit_direct(project, [], lambda diff: "x", "") is None


def test_tasks_in_an_initialized_repository_are_committed_in_place(llm, registry, project, store):
    init_repository(project)
    script_task(llm)

    events = []
    chat = ChatSession(registry, project, store=store, model_commit_messages=False, isolate=False,
                       on_event=events.append)
    chat.run("add double()")

    committed = next(e for e in events if e["type"] == "task_committed")
    assert committed["branch"] == git.current_branch(project)
    assert "util.py" in sh("show", "--name-only", "--format=", "HEAD", cwd=project)
    assert chat.worktree is None and not (project / ".la-worktrees").exists()


def test_a_chat_that_worked_in_the_folder_stays_there_after_initialize(llm, registry, project, store):
    """Initialize Git mid-chat: the chat's next task must not move onto a branch of its own."""
    script_task(llm, "a.py", "a = 1\n", "added a.py")
    chat = ChatSession(registry, project, store=store, model_commit_messages=False)
    chat.run("add a.py")
    init_repository(project)

    script_task(llm, "b.py", "b = 2\n", "added b.py")
    events = []
    later = ChatSession(registry, project, store=store, chat_id=chat.chat_id, model_commit_messages=False,
                        on_event=events.append)  # isolate=True, as the page sends by default
    later.run("add b.py")

    assert later.worktree is None and (project / "b.py").exists()
    assert sh("show", "--name-only", "--format=", "HEAD", cwd=project).split() == ["b.py"]
    assert any(e["type"] == "task_committed" for e in events)


def test_a_regression_the_fix_introduced_gets_one_more_pass_unreviewed(llm, registry, project, store):
    """Measured: a fix made click() stop returning its Promise; the second look caught it, and it shipped anyway."""
    script_findings_then_fix(llm)
    llm.add_tool_calls([("finish", {"success": False,
                                    "summary": "1. REGRESSION: half.py now returns a string instead of a number."})])
    llm.add_tool_calls([("Read", {"file_path": "half.py"})])
    llm.add_tool_calls([("Edit", {"file_path": "half.py", "old_string": "x / 2", "new_string": "x / 2.0"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "returns a number again"})])

    events = []
    result = reviewed(registry, project, store, on_event=events.append).run("add half()")

    reviews = [e for e in events if e["type"] == "review"]
    assert [(r["round"], r["clean"], r.get("fix_again", False)) for r in reviews] == [(1, False, False), (2, False, True)]
    assert "REGRESSION:" in llm.requests[7]["messages"][1]["content"]  # the second look is told how to mark it
    last_fix = llm.requests[8]["messages"][1]["content"]
    assert "broke something that worked before" in last_fix and "returns a string" in last_fix
    assert len(llm.requests) == 11  # task 2, review 1, fix 4 (memory reminder), review 1, last fix 3
    assert "returns a number again" in result.summary and "not reviewed again" in result.summary
    assert (project / "half.py").read_text(encoding="utf-8").endswith("x / 2.0\n")
