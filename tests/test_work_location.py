"""Where a new session works, chosen per repository from three (H30, docs/harness-plan-appendix.md).

Separate branch (the default), the checked-out branch with a commit per task, or the checked-out branch
with nothing committed. The second used to exist only in repositories Familiar initialized; now the user
can choose it for their own repository, which writes the same mark. Three lifecycles stay apart: the
repository's preference (changed any time), the chat's place (fixed by its first task) and whether one
task commits (decided when it starts). Real repositories, real tasks, the real server and Chromium.
"""

import json
import subprocess
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from familiar.agent import ChatSession
from familiar.server import create_app
from familiar.store import Store
from familiar.worktree import direct, git

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def sh(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "shop"
    root.mkdir()
    sh("init", "-q", "-b", "main", cwd=root)
    sh("config", "user.email", "test@example.com", cwd=root)
    sh("config", "user.name", "Test", cwd=root)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    sh("add", ".", cwd=root)
    sh("commit", "-qm", "init", cwd=root)
    return root


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "location.db")
    yield s
    s.close()


def task(llm, registry, repo, store, name, *, chat_id=None, on_event=None):
    """One task writing *name*, as the page sends it: isolate only when new sessions work on a branch."""
    llm.add_tool_calls([("Write", {"file_path": name, "content": f"# {name}\n"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": f"wrote {name}"})])
    llm.add_text(f"feat: add {name}")  # a commit message, when one is written
    session = ChatSession(registry, repo, store=store, chat_id=chat_id, on_event=on_event,
                          isolate=direct.location(repo) == "branch")
    session.run(f"write {name}")
    return session


def commits_on_main(repo):
    return sh("log", "--format=%s", "main", cwd=repo).splitlines()


@pytest.mark.parametrize("place", ["folder", "branch", "commit", "detached", "chat"])
def test_task_records_its_actual_work_place(llm, registry, project, store, place):
    if place in {"branch", "commit", "detached"}:
        direct.init_repository(project)
    if place == "branch":
        direct.set_location(project, "branch")
    if place == "detached":
        git.git("checkout", "--detach", cwd=project)
    if place == "chat":
        llm.add_text("Hello")
    else:
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    session = ChatSession(registry, project, store=store, isolate=place == "branch",
                          mode="chat" if place == "chat" else "code", subtasks=False, model_commit_messages=False)
    assert session.run("Look around").success
    record = next(event for event in store.events(session.task_id) if event["type"] == "task_record")
    if place == "chat":
        assert "work_place" not in record
    elif place == "branch":
        assert record["work_place"] == {"kind": "branch", "where": session.worktree.branch, "commits": "chat-branch"}
    else:
        where = git.current_branch(project) if place == "commit" else str(project.resolve())
        commits = "none" if place == "folder" else "current-branch"
        assert record["work_place"] == {"kind": "folder", "where": where, "commits": commits}


def test_each_of_the_three_places(llm, registry, repo, store):
    assert direct.location(repo) == "branch"
    on_branch = task(llm, registry, repo, store, "a.py")
    assert on_branch.worktree is not None and not (repo / "a.py").exists()
    assert commits_on_main(repo) == ["init"]

    direct.set_location(repo, "commit")
    assert direct.location(repo) == "commit" and direct.commits_directly(repo)
    committing = task(llm, registry, repo, store, "b.py")
    assert committing.worktree is None and commits_on_main(repo) == ["feat: add b.py", "init"]
    assert sh("show", "--name-only", "--format=", "main", cwd=repo).split() == ["b.py"]

    direct.set_location(repo, "folder")
    assert direct.location(repo) == "folder" and not direct.commits_directly(repo)
    in_folder = task(llm, registry, repo, store, "c.py")
    assert in_folder.worktree is None and (repo / "c.py").exists()
    assert commits_on_main(repo) == ["feat: add b.py", "init"]
    assert sh("status", "--porcelain", cwd=repo).strip() == "?? c.py"


def test_the_mark_is_written_and_taken_away(repo, tmp_path):
    def config(key):
        return subprocess.run(["git", "config", "--get", key], cwd=repo, capture_output=True, text=True).stdout.strip()

    direct.set_location(repo, "commit")
    assert config(direct.DIRECT_KEY) == "true" and config(direct.LOCATION_KEY) == ""
    direct.set_location(repo, "folder")
    assert config(direct.DIRECT_KEY) == "" and config(direct.LOCATION_KEY) == "folder"
    direct.set_location(repo, "branch")
    assert config(direct.DIRECT_KEY) == "" and direct.location(repo) == "branch"
    with pytest.raises(ValueError):
        direct.set_location(repo, "elsewhere")
    # A repository Familiar initialized commits by default, and can be changed back the same way.
    made = tmp_path / "made"
    made.mkdir()
    direct.init_repository(made, None)
    assert direct.location(made) == "commit"
    direct.set_location(made, "branch")
    assert direct.location(made) == "branch" and not direct.commits_directly(made)


def test_existing_chats_keep_their_place_when_the_preference_changes(llm, registry, repo, store):
    first = task(llm, registry, repo, store, "a.py")  # on a branch
    direct.set_location(repo, "folder")
    second = task(llm, registry, repo, store, "b.py")  # in the folder, nothing committed
    direct.set_location(repo, "commit")
    third = task(llm, registry, repo, store, "c.py")  # in the folder, committed
    assert first.worktree is not None and second.worktree is None and third.worktree is None

    # Their next tasks, with the preference now "commit" and even with the page asking for a branch.
    llm.add_tool_calls([("Write", {"file_path": "a2.py", "content": "# a2\n"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "wrote a2.py"})])
    llm.add_text("feat: add a2.py")
    again = ChatSession(registry, repo, store=store, chat_id=first.chat_id, isolate=False)
    again.run("write a2.py")
    assert again.worktree is not None and (again.worktree.path / "a2.py").exists() and not (repo / "a2.py").exists()
    llm.add_tool_calls([("Write", {"file_path": "b2.py", "content": "# b2\n"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "wrote b2.py"})])
    llm.add_text("feat: add b2.py")
    stays = ChatSession(registry, repo, store=store, chat_id=second.chat_id, isolate=True)
    stays.run("write b2.py")
    assert stays.worktree is None and (repo / "b2.py").exists()
    # Whether a task commits is decided when it starts, from the repository's preference at that moment.
    assert commits_on_main(repo) == ["feat: add b2.py", "feat: add c.py", "init"]


def test_a_running_task_keeps_how_it_started(llm, registry, repo, store):
    direct.set_location(repo, "folder")

    def switch(event):
        if event["type"] == "tool_result":  # the user picks "commit" while the task runs
            direct.set_location(repo, "commit")

    task(llm, registry, repo, store, "a.py", on_event=switch)
    assert commits_on_main(repo) == ["init"] and direct.location(repo) == "commit"
    task(llm, registry, repo, store, "b.py")  # the next task commits
    assert commits_on_main(repo) == ["feat: add b.py", "init"]


def test_through_the_server_only_the_tasks_files_are_committed(llm, registry, repo, store):
    """The user staged an unrelated file before choosing a commit per task: it stays staged, out of the commit."""
    registry.save()
    (repo / "notes.txt").write_text("my own notes\n", encoding="utf-8")
    sh("add", "notes.txt", cwd=repo)
    with TestClient(create_app(TOKEN, store=store, static_dir=None)) as client:
        assert client.get("/api/repo", params={"work_dir": str(repo)}, headers=AUTH).json()["location"] == "branch"
        refused = client.put("/api/git/location", json={"work_dir": str(repo), "location": "nowhere"}, headers=AUTH)
        assert refused.status_code == 400
        state = client.put("/api/git/location", json={"work_dir": str(repo), "location": "commit"}, headers=AUTH).json()
        assert state["location"] == "commit" and state["direct_commits"] and state["branches"] == ["main"]

        llm.add_tool_calls([("Write", {"file_path": "util.py", "content": "def f():\n    return 1\n"})])
        llm.add_tool_calls([("finish", {"success": True, "summary": "added util.py"})])
        llm.add_text("feat: add util.py")
        with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(repo), "task": "add util.py", "isolate": False})
            for _ in range(300):
                if ws.receive_json()["type"] == "task_finished":
                    break
    assert sh("show", "--name-only", "--format=%s", "main", cwd=repo).split() == ["feat:", "add", "util.py", "util.py"]
    assert sh("diff", "--cached", "--name-only", cwd=repo).split() == ["notes.txt"]  # still staged, still the user's
