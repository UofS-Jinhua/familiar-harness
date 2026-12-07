"""Private snapshots are protected, compacted and cleaned up (H28, docs/harness-plan-appendix.md).

``data/snapshots/`` used to only grow: ``gc.auto`` is off, the directories are named by a hash, and a
project's directory stayed after the project was gone. A continued task's review compares with a tree
that no ref held, so the first ``gc --prune=now`` would have taken it. Here the trees still needed get a
ref first, ``take`` compacts past a loose-object threshold, a folder's snapshot goes with its last chat,
and orphans are listed and deleted on request. Real git, real files, the real server.
"""

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from familiar.agent import ChatSession
from familiar.agent.chat import REOPEN_BASE_GONE, snapshot_bases
from familiar.config import home_dir
from familiar.fsutil import remove_tree
from familiar.server import create_app
from familiar.store import Store
from familiar.worktree import cleanup, direct, git
from tests.test_step_review import FINISH, RULES, cloud, done, queue, reopened_task, review, reviews, session, write

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "snapshots.db")
    yield s
    s.close()


def refs(git_dir: Path, prefix: str = direct.BASE_REFS) -> dict[str, str]:
    out = subprocess.run(["git", f"--git-dir={git_dir}", "for-each-ref", "--format=%(refname) %(objectname)",
                          prefix], capture_output=True, text=True, check=True).stdout
    return dict(line.split(" ") for line in out.splitlines())


def bloat(git_dir: Path, count: int, tmp_path: Path) -> None:
    """Write *count* loose objects nothing refers to, the way many earlier snapshots leave them."""
    scratch = tmp_path / "bloat"
    scratch.mkdir(exist_ok=True)
    paths = []
    for i in range(count):
        path = scratch / f"{i}.txt"
        path.write_text(f"old content {i}\n", encoding="utf-8")
        paths.append(str(path))
    subprocess.run(["git", f"--git-dir={git_dir}", "hash-object", "-w", "--stdin-paths"], input="\n".join(paths),
                   capture_output=True, text=True, check=True)


def stopped_task(llm, registry, folder, store, *, chat_id=None, path="util.py", continues=""):
    """A reviewed task that runs out of steps after writing *path*: it can be continued."""
    llm.add_tool_calls([("Write", {"file_path": path, "content": f"# {path}\n"})])
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text("## Next\nCall finish.")
    session = ChatSession(registry, folder, store=store, model_commit_messages=False, review=True, max_steps=2,
                          step_extension="off", chat_id=chat_id)
    assert session.run("add files", continues=continues).reason == "max_steps"
    return session


def finished_task(llm, registry, folder, store, *, chat_id, continues, events):
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "The files are fine."})])  # the reviewer
    session = ChatSession(registry, folder, store=store, model_commit_messages=False, review=True,
                          chat_id=chat_id, on_event=events.append)
    assert session.run("", continues=continues).success
    return session


def test_a_snapshot_records_its_folder(project):
    snapshot = direct.take(project)
    assert (snapshot.git_dir / direct.FOLDER_FILE).read_text(encoding="utf-8") == str(project.resolve())


def test_a_base_ref_lives_while_the_task_can_be_continued_and_moves_to_its_successor(llm, registry, project, store):
    git_dir = direct.snapshot_dir(project.resolve())
    first = stopped_task(llm, registry, project, store)
    [a] = store.tasks(first.chat_id)
    assert refs(git_dir) == {direct.BASE_REFS + a.id: a.state["review_base"]}

    second = stopped_task(llm, registry, project, store, chat_id=first.chat_id, path="more.py", continues=a.id)
    b = store.tasks(first.chat_id)[-1]
    # The successor holds the original baseline, and the predecessor's ref is gone.
    assert b.state["review_base"] == a.state["review_base"]
    assert refs(git_dir) == {direct.BASE_REFS + b.id: a.state["review_base"]}

    events = []
    finished_task(llm, registry, project, store, chat_id=second.chat_id, continues=b.id, events=events)
    assert refs(git_dir) == {}  # nothing left to continue, nothing held
    review = next(e for e in events if e["type"] == "review")
    looked_at = llm.requests[-1]["messages"][1]["content"]
    assert review["clean"] and "incomplete" not in review and "util.py" in looked_at and "more.py" in looked_at


def test_a_finished_task_holds_no_base(llm, registry, project, store):
    llm.add_tool_calls([("Write", {"file_path": "a.py", "content": "a = 1\n"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "wrote a.py"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "Fine."})])
    ChatSession(registry, project, store=store, model_commit_messages=False, review=True).run("write a.py")
    assert refs(direct.snapshot_dir(project.resolve())) == {}


def test_compaction_back_fills_old_tasks_and_keeps_their_baselines(llm, registry, project, store, tmp_path):
    """A task from before base refs (none was made) still has its review after ``gc --prune=now``."""
    git_dir = direct.snapshot_dir(project.resolve())
    first = stopped_task(llm, registry, project, store)
    [a] = store.tasks(first.chat_id)
    subprocess.run(["git", f"--git-dir={git_dir}", "update-ref", "-d", direct.BASE_REFS + a.id], check=True)
    # Another chat of the folder, whose baseline is already gone: it is said, not silently lost.
    other = store.new_chat(project)
    lost = store.add_task(other, "an old task", "test", project)
    store.finish_task(lost, success=False, result="stopped", reason="max_steps",
                      state={"review_base": "0123456789abcdef0123456789abcdef01234567", "notes": "n"})
    bloat(git_dir, direct.LOOSE_LIMIT + 1, tmp_path)
    loose = direct.loose_objects(git_dir)

    events = []
    finished_task(llm, registry, project, store, chat_id=first.chat_id, continues=a.id, events=events)
    compacted = [e["text"] for e in events if e["type"] == "notice" and "compacted" in e["text"]]
    assert compacted and direct.loose_objects(git_dir) < loose // 10
    review = next(e for e in events if e["type"] == "review")
    looked_at = llm.requests[-1]["messages"][1]["content"]
    assert review["clean"] and "incomplete" not in review and "+++ b/util.py" in looked_at  # the old run's file

    [old] = store.tasks(other)
    assert old.state["baseline_unavailable"] and "review_base" not in old.state and old.state["notes"] == "n"


def review_after_compaction(llm, cloud, project, store, first, tmp_path):
    bloat(first.snapshot.git_dir, direct.LOOSE_LIMIT + 1, tmp_path)
    queue(llm, write("two.txt", "second\n"), done(1), review(), FINISH)
    events = []
    resumed = session(cloud, project, store, events, step_review="on", chat_id=first.chat_id)
    assert resumed.run("", continues=first.task_id).success
    assert any(e["type"] == "notice" and "compacted this folder's private snapshot" in e["text"] for e in events)
    [second] = reviews(events)
    assert (second["steps"], second["round"], second["clean"]) == ([1], 2, True)
    return [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]


def test_compaction_keeps_where_a_continuable_task_was_reopened(llm, cloud, project, store, tmp_path, monkeypatch):
    """Compaction keeps a continuable task's exact review baseline and drops an ended task's ref."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state,continue-review")
    first = reopened_task(llm, cloud, project, store)
    git_dir = first.snapshot.git_dir
    [a] = store.tasks(first.chat_id)
    sha = a.state["reopen_base"]["1"]
    assert refs(git_dir, git.REOPEN_REFS) == {f"{git.REOPEN_REFS}{a.id}/1": sha}

    other = store.new_chat(project)
    ended = store.add_task(other, "an old task", "test", project)
    store.finish_task(ended, success=True, result="done", reason="finished")
    orphan_ref = f"{git.REOPEN_REFS}{ended}/1"
    git.git(f"--git-dir={git_dir}", "update-ref", orphan_ref, sha, cwd=git_dir)

    prompt = review_after_compaction(llm, cloud, project, store, first, tmp_path)
    assert "+hello" in prompt and REOPEN_BASE_GONE not in prompt
    assert orphan_ref not in refs(git_dir, git.REOPEN_REFS)


def test_without_its_ref_a_compacted_reopen_baseline_is_gone(llm, cloud, project, store, tmp_path, monkeypatch):
    """Deleting the reopen ref lets compaction prune the checkpoint and widen the review."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state,continue-review")
    first = reopened_task(llm, cloud, project, store)
    git_dir = first.snapshot.git_dir
    git.git(f"--git-dir={git_dir}", "update-ref", "-d", f"{git.REOPEN_REFS}{first.task_id}/1", cwd=git_dir)

    prompt = review_after_compaction(llm, cloud, project, store, first, tmp_path)
    assert REOPEN_BASE_GONE in prompt


def test_repeated_compactions_keep_a_reopen_ref_after_the_task_start_is_gone(
        llm, cloud, project, store, tmp_path, monkeypatch):
    """A later compaction still keeps a continuable task's reopen ref after an earlier one dropped its lost start."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state,continue-review")
    first = reopened_task(llm, cloud, project, store)
    git_dir = first.snapshot.git_dir
    [a] = store.tasks(first.chat_id)
    sha = a.state["reopen_base"]["1"]
    store.save_task_state(a.id, a.plan, {**a.state, "review_base": "0" * 40})

    for n in range(2):
        bloat(git_dir, direct.LOOSE_LIMIT + 1, tmp_path)
        queue(llm, FINISH)
        events = []
        other = session(cloud, project, store, events, step_review="off")
        assert other.run(f"compact {n}").success
        assert any(e["type"] == "notice" and "compacted this folder's private snapshot" in e["text"] for e in events)
        assert refs(git_dir, git.REOPEN_REFS) == {f"{git.REOPEN_REFS}{a.id}/1": sha}
        assert refs(git_dir) == {}
        [updated] = store.tasks(first.chat_id)
        assert updated.state.get("baseline_unavailable") and "review_base" not in updated.state

    queue(llm, write("two.txt", "second\n"), done(1), review(), FINISH)
    events = []
    resumed = session(cloud, project, store, events, step_review="on", chat_id=first.chat_id)
    assert resumed.run("", continues=first.task_id).success
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]
    assert "+hello" in prompt and REOPEN_BASE_GONE not in prompt


def test_compaction_keeps_a_reopen_ref_without_a_review_base(llm, cloud, project, store, tmp_path, monkeypatch):
    """A continuable task with a reopen baseline keeps its ref even when continue-review left no review_base."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state")
    first = reopened_task(llm, cloud, project, store)
    git_dir = first.snapshot.git_dir
    [a] = store.tasks(first.chat_id)
    sha = a.state["reopen_base"]["1"]
    assert "review_base" not in a.state and sha
    git.git(f"--git-dir={git_dir}", "update-ref", direct.BASE_REFS + a.id, sha, cwd=git_dir)

    prompt = review_after_compaction(llm, cloud, project, store, first, tmp_path)
    assert "+hello" in prompt and REOPEN_BASE_GONE not in prompt
    assert refs(git_dir) == {}
    assert not store.tasks(first.chat_id)[0].state.get("baseline_unavailable")


def test_a_continue_whose_baseline_is_gone_says_its_review_is_incomplete(llm, registry, project, store):
    # Not an empty folder: git knows the empty tree without storing it, so that baseline is never gone.
    (project / "README.md").write_text("first\n", encoding="utf-8")
    first = stopped_task(llm, registry, project, store)
    [a] = store.tasks(first.chat_id)
    remove_tree(direct.snapshot_dir(project.resolve()))  # deleted between the runs
    (project / "README.md").write_text("second\n", encoding="utf-8")
    llm.add_tool_calls([("Write", {"file_path": "extra.py", "content": "# extra.py\n"})])
    events = []
    finished_task(llm, registry, project, store, chat_id=first.chat_id, continues=a.id, events=events)
    review = next(e for e in events if e["type"] == "review")
    assert review["clean"] and "no longer recorded" in review["incomplete"], review
    assert store.tasks(first.chat_id)[-1].success


def test_no_compaction_while_a_task_runs_in_the_folder(project, store, tmp_path):
    git_dir = direct.take(project).git_dir
    bloat(git_dir, direct.LOOSE_LIMIT + 1, tmp_path)
    chat = store.new_chat(project)
    running = store.add_task(chat, "running here", "test", project)  # owned by this live process
    assert snapshot_bases(store, project.resolve()) is None
    snapshot = direct.take(project, keep=lambda: snapshot_bases(store, project.resolve()))
    assert snapshot.compacted is None and direct.loose_objects(git_dir) > direct.LOOSE_LIMIT

    store.finish_task(running, success=True, result="done", reason="finished")
    snapshot = direct.take(project, keep=lambda: snapshot_bases(store, project.resolve()))
    assert snapshot.compacted is not None and snapshot.compacted[1] < snapshot.compacted[0]


# ----- deleting, through the server --------------------------------------------------------------------


@pytest.fixture
def client(llm, registry, tmp_path):
    registry.save()
    store = Store(tmp_path / "ui.db")
    with TestClient(create_app(TOKEN, store=store, static_dir=None)) as c:
        c.store = store
        yield c
    store.close()


def test_a_folders_snapshot_goes_with_its_last_chat(client, llm, registry, project):
    store = client.store
    chats = []
    for _ in range(2):
        llm.add_tool_calls([("Write", {"file_path": "note.md", "content": "note\n"})])
        llm.add_tool_calls([("finish", {"success": True, "summary": "wrote it"})])
        session = ChatSession(registry, project, store=store, model_commit_messages=False)
        session.run("write a note")
        chats.append(session.chat_id)
    git_dir = direct.snapshot_dir(project.resolve())
    assert git_dir.is_dir()

    assert client.delete(f"/api/chats/{chats[0]}", headers=AUTH).status_code == 200
    assert git_dir.is_dir()  # the other chat still uses it
    assert client.delete(f"/api/chats/{chats[1]}", headers=AUTH).status_code == 200
    assert not git_dir.exists() and not git_dir.with_name(git_dir.name + ".lock").exists()


def test_orphan_snapshots_are_listed_and_deleted_once_confirmed(client, llm, registry, tmp_path):
    store = client.store
    kept, gone, chatless = tmp_path / "kept", tmp_path / "gone", tmp_path / "chatless"
    for folder in (kept, gone, chatless):
        folder.mkdir()
        direct.take(folder)
    # A directory from before take recorded its folder, matched through the folder list.
    (direct.snapshot_dir(chatless.resolve()) / direct.FOLDER_FILE).unlink()
    store.open_folder(chatless)
    # One that matches nothing Familiar knows.
    unknown = home_dir() / direct.SNAPSHOT_DIR / "00000000deadbeef"
    unknown.mkdir()
    (unknown / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    # A gone folder that still has a chat: its snapshot goes with that chat, so it is not listed twice.
    with_chat = tmp_path / "with-chat"
    with_chat.mkdir()
    direct.take(with_chat)
    store.new_chat(with_chat)


    for folder in (gone, chatless, with_chat):
        assert remove_tree(folder)
    listed = {entry["key"]: entry for entry in client.get("/api/orphaned-snapshots", headers=AUTH).json()}
    key = lambda folder: direct.snapshot_dir(folder.resolve()).name  # noqa: E731
    assert set(listed) == {key(gone), key(chatless), unknown.name}
    assert listed[key(gone)]["folder"] == str(gone.resolve()) and listed[key(gone)]["reason"] == "gone"
    assert listed[key(chatless)]["folder"] == str(chatless.resolve())  # matched by its hash
    assert listed[unknown.name]["reason"] == "unknown" and listed[key(gone)]["size"] > 0
    assert cleanup.snapshot_dirs(store) and key(kept) not in listed

    # Asking for one in use, or for a path, deletes nothing of it: each is checked again.
    asked = [key(gone), key(chatless), unknown.name, key(kept), key(with_chat), "..", "../snapshots"]
    result = client.post("/api/orphaned-snapshots/delete", json={"keys": asked}, headers=AUTH).json()
    assert result["snapshots"] == 3 and result["bytes"] > 0
    left = {path.name for path in (home_dir() / direct.SNAPSHOT_DIR).iterdir() if path.is_dir()}
    assert left == {key(kept), key(with_chat)}
    assert client.get("/api/orphaned-snapshots", headers=AUTH).json() == []


@pytest.mark.skipif(not hasattr(Path, "drive") or not Path.cwd().drive, reason="drive letters are a Windows thing")
def test_a_folder_on_a_missing_drive_is_unreachable_not_gone(store):
    drive = next(f"{letter}:\\" for letter in "QRSTUVWXYZ" if not Path(f"{letter}:\\").exists())
    git_dir = home_dir() / direct.SNAPSHOT_DIR / "0123456789abcdef"
    git_dir.mkdir(parents=True)
    (git_dir / direct.FOLDER_FILE).write_text(drive + "projects\app", encoding="utf-8")
    [entry] = cleanup.orphan_snapshots(store)
    assert (entry.key, entry.reason) == (git_dir.name, "unreachable")
