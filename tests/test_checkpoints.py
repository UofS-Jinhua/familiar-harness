"""H3b: real Git step snapshots, task lifecycle and scripted model events."""

import io
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from familiar.agent import ChatSession
from familiar.cli.render import TerminalRenderer
from familiar.server import create_app
from familiar.store import Store
from familiar.worktree import direct, git, manager as wm

FINISH = ("finish", {"success": True, "summary": "done"})
PYTHON = f'"{Path(sys.executable).as_posix()}"'
STEPS = [{"step": "first file"}, {"step": "second file"}]
AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture(autouse=True)
def checkpoint_rules(monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "checkpoints")


@pytest.fixture
def store():
    value = Store()
    yield value
    value.close()


@pytest.fixture
def repo(project):
    git.git("init", "-q", "-b", "main", cwd=project)
    git.git("config", "user.name", "Test", cwd=project)
    git.git("config", "user.email", "test@example.com", cwd=project)
    (project / "base.txt").write_text("baseline\n", encoding="utf-8")
    git.git("add", ".", cwd=project)
    git.git("commit", "-qm", "initial", cwd=project)
    return project


def queue(llm, *calls):
    for call in calls:
        llm.add_tool_calls([call])


def write(name, content="new\n"):
    return "Write", {"file_path": name, "content": content}


def done(*ids):
    return "Plan", {"update": [{"id": value, "status": "completed"} for value in ids]}


def checkpoints(events):
    return [event for event in events if event["type"] == "checkpoint"]


def refs(directory, *args):
    return git.out(*args, "for-each-ref", "--format=%(refname)", "refs/familiar/checkpoints/", cwd=directory)


def session(registry, root, store, events, **options):
    return ChatSession(registry, root, store=store, on_event=events.append,
                       model_commit_messages=False, approver=lambda *_: True, **options)


def test_worktree_trees_parents_index_and_final_merge(llm, registry, repo, store):
    events, observed = [], []
    chat = session(registry, repo, store, events)
    before = {}

    def observe(event):
        events.append(event)
        if event["type"] == "plan":
            root = chat.worktree.path
            # Include a staged change and a deleted tracked file in the exact state to preserve.
            if not before:
                (root / "base.txt").unlink()
                (root / "staged.txt").write_text("staged\n", encoding="utf-8")
                git.git("add", "staged.txt", cwd=root)
                (root / "staged.txt").write_text("unstaged\n", encoding="utf-8")
            before["status"] = git.git("status", "--porcelain", cwd=root,
                                        env={"GIT_OPTIONAL_LOCKS": "0"}).stdout
            before["index"] = Path(git.out("rev-parse", "--path-format=absolute", "--git-path", "index",
                                           cwd=root)).read_bytes()
            before["head"] = git.head(root)
        if event["type"] == "checkpoint":
            root = chat.worktree.path
            assert git.git("status", "--porcelain", cwd=root,
                           env={"GIT_OPTIONAL_LOCKS": "0"}).stdout == before["status"]
            index = Path(git.out("rev-parse", "--path-format=absolute", "--git-path", "index", cwd=root))
            assert index.read_bytes() == before["index"]
            assert git.head(root) == before["head"]
            assert git.out("show", f'{event["commit"]}:staged.txt', cwd=repo) == "unstaged"
            assert (root / "staged.txt").read_text(encoding="utf-8") == "unstaged\n"
            assert "base.txt" not in git.out("ls-tree", "-r", "--name-only", event["commit"], cwd=repo)
            assert all(git.out("rev-parse", ref, cwd=repo) == event["commit"] for ref in event["refs"])
            observed.append(event["commit"])

    chat.on_event = observe
    queue(llm, ("Plan", {"steps": STEPS}), write("one.txt"), write("tmp/scratch.txt"),
          write("node_modules/pkg/junk.txt"), write("cache/__pycache__/junk.pyc"), done(1),
          write("two.txt"), done(2), FINISH)
    result = chat.run("make two files")
    assert result.success
    first, second = checkpoints(events)
    assert [first["steps"], second["steps"]] == [[1], [2]]
    assert git.out("rev-parse", first["commit"] + "^", cwd=repo) == before["head"]
    assert git.out("rev-parse", second["commit"] + "^", cwd=repo) == first["commit"]
    assert git.out("ls-tree", "-r", "--name-only", first["commit"], cwd=repo).splitlines() == ["one.txt", "staged.txt"]
    assert git.out("show", f'{second["commit"]}:two.txt', cwd=repo) == "new"
    assert refs(repo) == ""
    assert len(wm.commits(chat.worktree)) == 1
    assert not set(observed) & set(git.out("rev-list", chat.worktree.branch, cwd=repo).splitlines())
    assert len([e for e in events if e["type"] == "task_committed"]) == 1
    assert not any(e["type"] == "review" for e in events)
    assert wm.merge(chat.worktree, lambda diff: "Add two files").status == "merged"
    assert (repo / "two.txt").read_text(encoding="utf-8") == "new\n"


def test_batch_completion_is_one_commit_with_two_refs(llm, registry, repo, store):
    events = []
    chat = session(registry, repo, store, events)
    queue(llm, ("Plan", {"steps": STEPS}), write("one.txt"), done(1, 2), FINISH)
    chat.run("batch")
    [event] = checkpoints(events)
    assert event["steps"] == [1, 2]
    assert event["refs"] == [f"refs/familiar/checkpoints/{chat.task_id}/{n}" for n in (1, 2)]
    assert git.out("show", f'{event["commit"]}:one.txt', cwd=repo) == "new"
    assert refs(repo) == ""


def test_recompletion_overwrites_ref_but_verification_is_not_new_completion(llm, registry, repo, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "checkpoints,plan-checks")
    check = f'{PYTHON} -c "assert 1 == 1"'
    events, targets = [], []
    chat = session(registry, repo, store, events)

    def observe(event):
        events.append(event)
        if event["type"] == "checkpoint":
            targets.append(git.out("rev-parse", event["refs"][0], cwd=repo))

    chat.on_event = observe
    queue(llm, ("Plan", {"steps": [{"step": "one", "check": check}]}), done(1),
          ("Bash", {"command": check}),
          ("Plan", {"update": [{"id": 1, "status": "pending"}]}), write("one.txt"), done(1), FINISH)
    chat.run("redo")
    plans = [e for e in events if e["type"] == "plan"]
    assert [plans[1]["steps"][0]["by"], plans[2]["steps"][0]["by"]] == ["self", "check"]
    assert len(checkpoints(events)) == 2 and targets[0] != targets[1]
    assert checkpoints(events)[0]["refs"] == checkpoints(events)[1]["refs"]
    assert git.out("rev-parse", targets[1] + "^", cwd=repo) == targets[0]


def test_program_check_marks_and_checkpoints_the_step(llm, registry, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "checkpoints,plan-checks")
    events = []
    check = f'{PYTHON} -c "from pathlib import Path; assert Path(\'one.txt\').read_text() == \'new\\n\'"'
    chat = session(registry, project, store, events)
    queue(llm, ("Plan", {"steps": [{"step": "one", "check": check}]}), write("one.txt"),
          ("Bash", {"command": check}), FINISH)
    chat.run("verify")
    assert checkpoints(events)[0]["steps"] == [1]
    assert [e for e in events if e["type"] == "plan"][-1]["steps"][0]["by"] == "check"


def test_handoff_status_line_also_creates_a_checkpoint(llm, registry, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "checkpoints,plan-handoff")
    registry.models["test"].context_length = 1000
    events = []
    chat = session(registry, project, store, events)
    queue(llm, ("Plan", {"steps": STEPS}))
    llm.add_tool_calls([write("one.txt")], prompt_tokens=800)
    llm.add_text("PLAN: 1=done 2=doing\n## Next\nFinish the second file.")
    queue(llm, write("two.txt"), done(2), FINISH)
    assert chat.run("handoff").success
    assert [e["steps"] for e in checkpoints(events)] == [[1], [2]]
    first = checkpoints(events)[0]
    assert events.index(first) < next(i for i, e in enumerate(events) if e["type"] == "handoff")


def test_direct_folder_uses_private_git_without_commit_or_review(llm, registry, project, store):
    events = []
    chat = session(registry, project, store, events)
    queue(llm, ("Plan", {"steps": STEPS}), write("one.txt"), done(1), write("two.txt"), done(2), FINISH)
    chat.run("direct")
    first, second = checkpoints(events)
    git_dir = chat.snapshot.git_dir
    args = (f"--git-dir={git_dir}",)
    assert not (project / ".git").exists()
    assert git.out(*args, "rev-list", "--parents", "-1", first["commit"], cwd=project) == first["commit"]
    assert git.out(*args, "rev-parse", second["commit"] + "^", cwd=project) == first["commit"]
    assert git.out(*args, "ls-tree", "-r", "--name-only", first["commit"], cwd=project) == "one.txt"
    assert refs(project, *args) == ""
    assert not any(e["type"] in ("task_committed", "review") for e in events)


def test_ignored_environment_does_not_disable_direct_checkpoints(llm, registry, repo, store):
    (repo / ".gitignore").write_text(".venv/\ntmp/\n", encoding="utf-8")
    for path in (".venv/lib/dependency.txt", "tmp/scratch.txt"):
        file = repo / path
        file.parent.mkdir(parents=True)
        file.write_text("ignored\n", encoding="utf-8")
    events = []
    chat = session(registry, repo, store, events, isolate=False)
    queue(llm, ("Plan", {"steps": STEPS}), write("one.txt"), write("pkg/venv/kept.txt"), done(1, 2), FINISH)
    assert chat.run("project with ignored environment").success
    [event] = checkpoints(events)
    files = git.out(f"--git-dir={chat.snapshot.git_dir}", "ls-tree", "-r", "--name-only", event["commit"], cwd=repo)
    assert files.splitlines() == [".gitignore", "base.txt", "one.txt", "pkg/venv/kept.txt"]
    assert not chat._unseen


def test_private_git_uses_its_own_identity_configuration(llm, registry, repo, store, tmp_path, monkeypatch):
    config = tmp_path / "global-config"
    config.touch()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # The project's identity is local to its .git/config, so the separate snapshot repository needs the fallback.
    events = []
    chat = session(registry, repo, store, events, isolate=False)
    queue(llm, ("Plan", {"steps": STEPS}), done(1, 2), FINISH)
    assert chat.run("private identity").success
    [event] = checkpoints(events)
    author = git.out(f"--git-dir={chat.snapshot.git_dir}", "show", "-s", "--format=%an <%ae>",
                     event["commit"], cwd=repo)
    assert author == "Familiar <familiar@localhost>"


@pytest.mark.parametrize("isolated", [True, False])
def test_crash_keeps_refs_and_chat_deletion_removes_all_tasks(llm, registry, repo, store, isolated):
    events = []
    chat = session(registry, repo, store, events, isolate=isolated)

    def crash(event):
        events.append(event)
        if len(checkpoints(events)) == 2 and event["type"] == "step_start":
            raise KeyboardInterrupt("interrupted at the next step boundary")

    chat.on_event = crash
    queue(llm, ("Plan", {"steps": STEPS}), write("one.txt"), done(1), write("two.txt"), done(2), FINISH)
    with pytest.raises(KeyboardInterrupt):
        chat.run("interrupted")
    first_task = chat.task_id
    args = () if isolated else (f"--git-dir={chat.snapshot.git_dir}",)
    assert len(refs(repo, *args).splitlines()) == 2
    assert store.tasks(chat.chat_id)[0].reason == "interrupted"
    reopen_ref = f"{git.REOPEN_REFS}{first_task}/1"
    git.git(*args, "update-ref", reopen_ref, checkpoints(events)[0]["commit"], cwd=repo)
    chat.on_event = events.append
    # The queued finish response ends the next task; it must not delete the crashed task's refs.
    chat.run("another task")
    assert len(refs(repo, *args).splitlines()) == 2
    assert git.out(*args, "for-each-ref", "--format=%(refname)", git.REOPEN_REFS, cwd=repo) == reopen_ref
    registry.save()
    with TestClient(create_app("test-token", store=store, static_dir=None)) as client:
        if not isolated:
            other_chat = store.new_chat(repo)  # keep the shared snapshot to inspect its refs
        response = client.delete(f"/api/chats/{chat.chat_id}?discard_branch=true", headers=AUTH)
        assert response.status_code == 200
        assert refs(repo, *args) == ""
        assert git.out(*args, "for-each-ref", "--format=%(refname)", git.REOPEN_REFS, cwd=repo) == ""
        if not isolated:
            assert client.delete(f"/api/chats/{other_chat}", headers=AUTH).status_code == 200
            assert not chat.snapshot.git_dir.exists()  # the folder's last chat takes its snapshot (H28)


@pytest.mark.parametrize("entry", ["api", "cli"])
def test_discard_removes_crashed_task_refs_including_packed_refs(llm, registry, repo, store, entry):
    events = []
    chat = session(registry, repo, store, events)

    def crash(event):
        events.append(event)
        if event["type"] == "checkpoint":
            raise KeyboardInterrupt("interrupted after the checkpoint was saved")

    chat.on_event = crash
    queue(llm, ("Plan", {"steps": STEPS}), done(1))
    with pytest.raises(KeyboardInterrupt):
        chat.run("crash")
    reopen_ref = f"{git.REOPEN_REFS}{chat.task_id}/1"
    git.git("update-ref", reopen_ref, checkpoints(events)[0]["commit"], cwd=repo)
    git.git("pack-refs", "--all", cwd=repo)
    if entry == "api":
        registry.save()
        with TestClient(create_app("test-token", store=store, static_dir=None)) as client:
            response = client.post(f"/api/chats/{chat.chat_id}/discard", headers=AUTH)
            assert response.status_code == 200
    else:
        from familiar.cli.main import main

        assert main(["discard", chat.chat_id, "-y", "-w", str(repo)]) == 0
    assert refs(repo) == ""
    assert git.out("for-each-ref", "--format=%(refname)", git.REOPEN_REFS, cwd=repo) == ""
    assert not git.branch_exists(repo, wm.branch_name(chat.chat_id))


def test_git_failure_notices_once_and_stops_recording_but_cleans_old_refs(llm, registry, repo, store):
    events = []
    chat = session(registry, repo, store, events)
    lock = None

    def observe(event):
        nonlocal lock
        events.append(event)
        if event["type"] == "checkpoint":
            lock = git.common_dir(repo) / "refs" / "familiar" / "checkpoints" / chat.task_id / "2.lock"
            lock.write_text("busy", encoding="utf-8")
        if event["type"] == "notice" and "checkpoints disabled" in event["text"]:
            lock.unlink()  # git would succeed again, but recording stays disabled for this task

    chat.on_event = observe
    queue(llm, ("Plan", {"steps": STEPS + [{"step": "third"}]}), done(1), done(2), done(3), FINISH)
    result = chat.run("locked ref")
    assert result.success and len(checkpoints(events)) == 1
    assert len([e for e in events if e["type"] == "notice" and "checkpoints disabled" in e["text"]]) == 1
    assert refs(repo) == ""


@pytest.mark.parametrize("setting", ["off", "plan-checks"])
def test_disabled_feature_has_no_snapshot_recording_or_cleanup(llm, registry, repo, store, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    events = []
    chat = session(registry, repo, store, events, isolate=False)
    queue(llm, ("Plan", {"steps": STEPS}), done(1, 2), FINISH)
    chat.run("feature off")
    retained = wm.checkpoint(wm.prepare(repo, "retained").worktree, chat.task_id, [1], "")[1][0]
    assert chat.snapshot is None and not direct.snapshot_dir(repo).exists()
    assert not checkpoints(events) and refs(repo) == retained
    registry.save()
    with TestClient(create_app("test-token", store=store, static_dir=None)) as client:
        assert client.delete(f"/api/chats/{chat.chat_id}", headers=AUTH).status_code == 200
    assert refs(repo) == retained


def test_snapshot_limit_disables_checkpoints_without_changing_the_task(llm, registry, project, store):
    # Use the actual folder-size boundary, not a replaced constant or a fake snapshot.
    for n in range(direct.MAX_FILES + 1):
        (project / f"file{n}.txt").touch()
    events = []
    chat = session(registry, project, store, events, review=True)
    queue(llm, ("Plan", {"steps": STEPS}), done(1, 2), FINISH)
    assert chat.run("too many files").success
    assert chat.snapshot is None and not checkpoints(events)
    assert "more than" in chat._unseen
    assert [e for e in events if e["type"] == "review"][0]["skipped"] == chat._unseen


def test_private_git_failure_only_disables_recording(llm, registry, project, store):
    events = []
    chat = session(registry, project, store, events)
    original = ""

    def observe(event):
        nonlocal original
        events.append(event)
        if event["type"] == "plan" and not original:
            head = chat.snapshot.git_dir / "HEAD"
            original = head.read_text(encoding="utf-8")
            head.write_text("broken\n", encoding="utf-8")
        if event["type"] == "notice" and "checkpoints disabled" in event["text"]:
            (chat.snapshot.git_dir / "HEAD").write_text(original, encoding="utf-8")

    chat.on_event = observe
    queue(llm, ("Plan", {"steps": STEPS}), done(1), done(2), FINISH)
    assert chat.run("broken private git").success
    assert not checkpoints(events)
    assert len([e for e in events if e["type"] == "notice" and "checkpoints disabled" in e["text"]]) == 1


def test_each_task_has_its_own_parent_chain(llm, registry, repo, store):
    events = []
    chat = session(registry, repo, store, events)
    for name in ("one.txt", "two.txt"):
        queue(llm, ("Plan", {"steps": [{"step": name}]}), write(name), done(1), FINISH)
        chat.run(name)
    first, second = checkpoints(events)
    assert first["refs"] != second["refs"]
    commits = wm.commits(chat.worktree)
    assert git.out("rev-parse", second["commit"] + "^", cwd=repo).startswith(commits[0][0])
    assert refs(repo) == ""


def test_child_plan_is_stored_only_with_child_and_has_no_checkpoint(llm, registry, repo, store):
    registry.models["test"].context_length = 32768
    events = []
    chat = session(registry, repo, store, events)
    queue(llm, ("Plan", {"steps": [{"step": "parent"}]}),
          ("Task", {"instructions": "Write one file and mark your own plan done", "read_only": False}),
          ("Plan", {"steps": STEPS}), write("child.txt"), done(1, 2), FINISH, done(1), FINISH)
    result = chat.run("delegate")
    assert result.success
    children = store.tasks(chat.chat_id, parent_id=chat.task_id)
    assert len(children) == 1
    child_events = store.events(children[0].id)
    assert any(e["type"] == "plan" for e in child_events)
    assert not checkpoints(child_events)
    assert [e["steps"] for e in checkpoints(events)] == [[1]]
    assert any(e["type"] == "subtask_event" and e["event"]["type"] == "plan" for e in events)


@pytest.mark.parametrize("ending", ["failed", "stopped", "max_steps"])
def test_normal_unsuccessful_endings_also_remove_refs(llm, registry, project, store, ending):
    events = []
    stop = threading.Event()
    chat = session(registry, project, store, events, stop_event=stop, max_steps=3 if ending == "max_steps" else 10,
                   step_extension="off")

    def observe(event):
        events.append(event)
        if event["type"] == "checkpoint" and ending == "stopped":
            stop.set()

    chat.on_event = observe
    queue(llm, ("Plan", {"steps": STEPS}), write("one.txt"), done(1))
    if ending == "failed":
        queue(llm, ("finish", {"success": False, "summary": "could not complete the second step"}))
    else:
        llm.add_text("Next: finish the second step.")
    result = chat.run("end unfinished")
    assert not result.success and checkpoints(events)
    assert refs(project, f"--git-dir={chat.snapshot.git_dir}") == ""


def test_renderer_ignores_checkpoint_events():
    output = io.StringIO()
    renderer = TerminalRenderer(Console(file=output))
    renderer({"type": "checkpoint", "steps": [1], "commit": "abc", "refs": ["refs/familiar/checkpoints/task/1"]})
    assert output.getvalue() == ""
