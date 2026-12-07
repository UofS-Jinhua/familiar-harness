"""Chat worktrees are listed, idle ones kept automatically, and strays cleaned up (H29).

A chat's worktree is a whole checkout, often with a virtualenv or ``node_modules`` in it, and it used to go
only when the user merged, kept or discarded. Now the panel lists them, a chat idle for longer than
``worktree_auto_keep_days`` is kept (its changes committed, the folder removed, the branch left) unless the
folder holds files the branch would not bring back, and folders no chat owns are offered for deletion.
Real repositories, real tasks through the scripted model, the real server.
"""

import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from familiar.agent import ChatSession
from familiar.server import create_app
from familiar.store import Store
from familiar.worktree import cleanup, git
from familiar.worktree import manager as wm

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
DAY = cleanup.DAY


def sh(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "shop"
    root.mkdir()
    sh("init", "-q", "-b", "main", cwd=root)
    sh("config", "user.email", "test@example.com", cwd=root)
    sh("config", "user.name", "Test", cwd=root)
    (root / ".gitignore").write_text("*.db\n.env\nnode_modules/\n", encoding="utf-8")
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    sh("add", ".", cwd=root)
    sh("commit", "-qm", "init", cwd=root)
    return root


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "worktrees.db")
    yield s
    s.close()


def chat_with_worktree(llm, registry, repo, store, name: str) -> ChatSession:
    """A chat whose one task wrote *name* on its branch."""
    llm.add_tool_calls([("Write", {"file_path": name, "content": f"# {name}\n"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": f"wrote {name}"})])
    session = ChatSession(registry, repo, store=store, model_commit_messages=False)
    session.run(f"write {name}")
    assert session.worktree is not None and (session.worktree.path / name).exists()
    return session


def age(store: Store, chat_id: str, days: float) -> None:
    """Move a chat's history *days* into the past (what two weeks without a task leaves)."""
    shift = days * DAY
    store._db.execute("UPDATE tasks SET created = created - ?, finished = finished - ? WHERE chat_id = ?",
                      (shift, shift, chat_id))
    store._db.execute("UPDATE chats SET created = created - ? WHERE id = ?", (shift, chat_id))


def not_busy(chat_id: str) -> bool:
    return False


def test_only_files_nothing_can_rebuild_count_as_local(repo, tmp_path):
    folder = tmp_path / "w"
    sh("worktree", "add", "-q", "-b", "side", str(folder), cwd=repo)
    (folder / "local.db").write_bytes(b"orders")
    (folder / ".env").write_text("KEY=1\n", encoding="utf-8")
    for junk in ("node_modules/lib/index.js", ".venv/Lib/site.py", "pkg/__pycache__/m.pyc", "dist/app.js",
                 "server.log", "notes.txt"):
        (folder / junk).parent.mkdir(parents=True, exist_ok=True)
        (folder / junk).write_text("x\n", encoding="utf-8")
    # notes.txt is neither ignored nor junk: keep commits it, so it is not "local".
    assert wm.local_only(folder) == [".env", "local.db"]


def test_an_idle_worktree_is_kept_and_comes_back_with_its_files(llm, registry, repo, store):
    idle = chat_with_worktree(llm, registry, repo, store, "menu.py")
    busy_one = chat_with_worktree(llm, registry, repo, store, "orders.py")
    recent = chat_with_worktree(llm, registry, repo, store, "cart.py")
    (idle.worktree.path / "draft.md").write_text("an uncommitted draft\n", encoding="utf-8")
    for session in (idle, busy_one):
        age(store, session.chat_id, 15)
    assert {r.chat_id: r.dirty for r in cleanup.worktree_rows(store, {})} == {
        recent.chat_id: False, busy_one.chat_id: False, idle.chat_id: True}

    done = cleanup.auto_keep(store, lambda chat_id: chat_id == busy_one.chat_id, days=14)
    assert [(d["chat_id"], d["status"]) for d in done] == [(idle.chat_id, "kept")]
    branch = idle.worktree.branch
    assert not idle.worktree.path.exists() and git.branch_exists(repo, branch)
    assert busy_one.worktree.path.exists() and recent.worktree.path.exists()
    # The draft went into the branch, so nothing was lost.
    assert sh("show", f"{branch}:draft.md", cwd=repo) == "an uncommitted draft\n"

    # The next task in the chat makes the worktree again, with the real contents.
    llm.add_tool_calls([("Read", {"file_path": "draft.md"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "read it"})])
    events = []
    back = ChatSession(registry, repo, store=store, chat_id=idle.chat_id, model_commit_messages=False,
                       on_event=events.append)
    back.run("read the draft")
    [made] = [e for e in events if e["type"] == "worktree"]
    assert made["restored"] and made["branch"] == branch
    assert (back.worktree.path / "draft.md").read_text(encoding="utf-8") == "an uncommitted draft\n"
    assert (back.worktree.path / "menu.py").read_text(encoding="utf-8") == "# menu.py\n"


def test_a_worktree_with_files_only_it_has_is_left_for_the_user(llm, registry, repo, store):
    session = chat_with_worktree(llm, registry, repo, store, "menu.py")
    data = session.worktree.path / "local.db"
    data.write_bytes(b"the only copy of the orders")
    age(store, session.chat_id, 15)
    [row] = cleanup.worktree_rows(store, {})
    assert row.local == ["local.db"]

    for day in (15, 16):  # checked again on later days: still left alone
        done = cleanup.auto_keep(store, not_busy, now=time.time() + (day - 15) * DAY, days=14)
        assert [(d["status"], d["local"]) for d in done] == [("local", ["local.db"])]
    assert data.read_bytes() == b"the only copy of the orders"


def test_the_setting_turns_it_off_and_sets_the_days(llm, registry, repo, store):
    session = chat_with_worktree(llm, registry, repo, store, "menu.py")
    age(store, session.chat_id, 10)
    assert cleanup.auto_keep_days(store) == 14
    assert cleanup.auto_keep(store, not_busy) == []  # 10 days < 14
    store.save_settings({cleanup.AUTO_KEEP_KEY: 0})
    assert cleanup.auto_keep(store, not_busy, now=time.time() + 100 * DAY) == []
    store.save_settings({cleanup.AUTO_KEEP_KEY: 7})
    assert [d["status"] for d in cleanup.auto_keep(store, not_busy)] == ["kept"]


def test_strays_are_listed_and_removed_once_confirmed(llm, registry, repo, store, tmp_path):
    kept = chat_with_worktree(llm, registry, repo, store, "menu.py")
    gone_chat = chat_with_worktree(llm, registry, repo, store, "orders.py")
    store.delete_chat(gone_chat.chat_id)  # deleted outside Familiar: its folder stays
    leftover = repo / wm.WORKTREE_DIR / "_merge-0123abcd"  # what a crashed merge leaves
    leftover.mkdir()
    (leftover / "file.txt").write_text("x\n", encoding="utf-8")
    stale = tmp_path / "elsewhere"
    sh("worktree", "add", "-q", "-b", "elsewhere", str(stale), cwd=repo)
    subprocess.run(["git", "-C", str(stale), "status"], capture_output=True)
    assert cleanup.remove_stray(store, str(repo), str(stale)) is False  # not stale yet: its folder is there
    from familiar.fsutil import remove_tree
    assert remove_tree(stale)

    found = {(Path(s.path).name, s.kind) for s in cleanup.stray_worktrees(store)}
    assert found == {(gone_chat.chat_id, "folder"), ("_merge-0123abcd", "folder"), ("elsewhere", "stale")}
    assert all(Path(s.path).name != kept.chat_id for s in cleanup.stray_worktrees(store))

    for kind in ("folder", "folder", "stale"):  # removing a folder prunes the stale entry too
        stray = next((s for s in cleanup.stray_worktrees(store) if s.kind == kind), None)
        assert stray is None or cleanup.remove_stray(store, str(stray.repo), str(stray.path))
    assert cleanup.stray_worktrees(store) == []
    assert not gone_chat.worktree.path.exists() and not leftover.exists()
    listed = sh("worktree", "list", "--porcelain", cwd=repo)
    assert "elsewhere" not in listed and gone_chat.chat_id not in listed
    assert kept.worktree.path.exists() and kept.chat_id in listed
    # Its branch is the user's to deal with (a chat deleted outside Familiar may still have work on it).
    assert git.branch_exists(repo, gone_chat.worktree.branch)
    # A path the panel never listed is refused.
    assert cleanup.remove_stray(store, str(repo), str(kept.worktree.path)) is False


# ----- through the server --------------------------------------------------------------------------------


def serve(store):
    return TestClient(create_app(TOKEN, store=store, static_dir=None))


def test_the_panel_lists_every_field_and_sizes_arrive(llm, registry, repo, store):
    registry.save()
    session = chat_with_worktree(llm, registry, repo, store, "menu.py")
    (session.worktree.path / "node_modules").mkdir()
    (session.worktree.path / "node_modules" / "big.js").write_bytes(b"x" * 50_000)
    with serve(store) as client:
        view = client.get("/api/worktrees", headers=AUTH).json()
        [row] = view["worktrees"]
        assert {k for k in row} == {"chat_id", "title", "project", "repo", "path", "branch", "base", "last", "ahead",
                                    "dirty", "local", "running", "size"}
        assert (row["chat_id"], row["title"], row["branch"], row["base"], row["ahead"], row["dirty"], row["running"]) \
            == (session.chat_id, "write menu.py", session.worktree.branch, "main", 1, False, "")
        assert view["auto_keep_days"] == 14 and view["strays"] == [] and view["snapshots"] == []
        deadline = time.monotonic() + 20
        while row["size"] is None and time.monotonic() < deadline:
            time.sleep(0.1)
            [row] = client.get("/api/worktrees", headers=AUTH).json()["worktrees"]
        assert row["size"] >= 50_000


def test_the_server_keeps_idle_worktrees_when_it_starts(llm, registry, repo, store):
    registry.save()
    session = chat_with_worktree(llm, registry, repo, store, "menu.py")
    age(store, session.chat_id, 15)
    with serve(store) as client:
        deadline = time.monotonic() + 20
        while session.worktree.path.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not session.worktree.path.exists()
        kept = client.get("/api/worktrees", headers=AUTH).json()
        assert kept["worktrees"] == []
        assert [(i["chat_id"], i["status"]) for i in kept["auto_kept"]["items"]] == [(session.chat_id, "kept")]
        assert client.post("/api/worktrees/auto-keep", headers=AUTH).json() == {"items": []}
    assert git.branch_exists(repo, session.worktree.branch)


def test_strays_go_through_the_server(llm, registry, repo, store):
    registry.save()
    gone_chat = chat_with_worktree(llm, registry, repo, store, "menu.py")
    store.delete_chat(gone_chat.chat_id)
    store.open_folder(repo)  # the project is still on the recent list
    with serve(store) as client:
        [stray] = client.get("/api/worktrees", headers=AUTH).json()["strays"]
        assert stray["kind"] == "folder" and Path(stray["path"]).name == gone_chat.chat_id
        asked = [stray, {"repo": str(repo), "path": str(repo / "app.py")}, {"repo": os.sep, "path": os.sep}]
        assert client.post("/api/worktrees/strays/delete", json={"items": asked}, headers=AUTH).json() == {"removed": 1}
    assert not gone_chat.worktree.path.exists() and (repo / "app.py").exists()
