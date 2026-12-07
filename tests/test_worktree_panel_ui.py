"""Settings → Workspaces and snapshots in the shipped bundle (H29), against real repositories and Chromium.

Three sessions with worktrees in one repository and one in another: the panel groups them by project, lists
each with its facts, keeps one, merges another and discards the third; a folder no session owns and the
snapshot of a deleted folder are removed from the same page.
"""

import json
import time
from contextlib import closing

import pytest
from test_memory_settings_ui import set_value
from test_workspace_ui import BROWSER, browser_page, ui_server
from test_worktree_cleanup import age, chat_with_worktree, repo, sh  # noqa: F401  (the repository fixture)

from familiar.config import home_dir
from familiar.fsutil import remove_tree
from familiar.store import Store
from familiar.worktree import direct, git
from familiar.worktree import manager as wm

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
ROWS = "[...document.querySelectorAll('.worktree-row')]"
GROUPS = "[...document.querySelectorAll('.worktree-group')]"


def row(chat_id):
    return f"document.querySelector('.worktree-row[data-chat=\"{chat_id}\"]')"


def button(chat_id, label):
    return f"[...{row(chat_id)}.querySelectorAll('button')].find(b => b.textContent.trim() === {json.dumps(label)})"


def test_the_panel_handles_each_session_and_the_leftovers(llm, registry, repo, tmp_path):  # noqa: F811
    registry.save()
    with closing(Store()) as store:
        menu = chat_with_worktree(llm, registry, repo, store, "menu.py")
        orders = chat_with_worktree(llm, registry, repo, store, "orders.py")
        cart = chat_with_worktree(llm, registry, repo, store, "cart.py")
        (orders.worktree.path / "local.db").write_bytes(b"orders")
        (cart.worktree.path / "draft.md").write_text("draft\n", encoding="utf-8")
        age(store, menu.chat_id, 3)
        gone = chat_with_worktree(llm, registry, repo, store, "old.py")
        store.delete_chat(gone.chat_id)  # deleted outside Familiar: its folder is a stray now
        cafe = tmp_path / "cafe"
        cafe.mkdir()
        sh("init", "-q", "-b", "main", cwd=cafe)
        (cafe / "app.py").write_text("print('cafe')\n", encoding="utf-8")
        sh("add", ".", cwd=cafe)
        sh("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "init", cwd=cafe)
        coffee = chat_with_worktree(llm, registry, cafe, store, "coffee.py")  # the newest activity
        store.open_folder(repo)
        store.save_settings({"workspace_area": "projects", "projects_dir": str(repo), "language": "zh-Hans"})
    old = tmp_path / "old-project"
    old.mkdir()
    snapshot = direct.take(old).git_dir
    assert remove_tree(old)

    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
        page.wait("[...document.querySelectorAll('.settings-tab')].some(b => b.textContent.trim() === '工作区与快照')")
        page.js("[...document.querySelectorAll('.settings-tab')].find(b => b.textContent.trim() === '工作区与快照').click()")
        page.wait(f"{ROWS}.length === 4")
        # By project, the project with the newest activity first, and newest first in each; sizes arrive later.
        assert page.js(f"{GROUPS}.map(g => g.dataset.project)") == [str(cafe.resolve()), str(repo.resolve())]
        assert page.js(f"{GROUPS}.map(g => g.querySelector('.worktree-group-head strong').textContent)") == ["cafe", "shop"]
        assert page.js(f"{GROUPS}.map(g => [...g.querySelectorAll('.worktree-row')].map(r => r.dataset.chat))") == [
            [coffee.chat_id], [cart.chat_id, orders.chat_id, menu.chat_id]]
        page.wait(f"{ROWS}.every(r => !r.innerText.includes('计算中'))")
        assert page.js(f"{row(menu.chat_id)}.innerText.includes('闲置 3 天')")
        assert page.js(f"{row(cart.chat_id)}.innerText.includes('有未提交的改动')")
        assert page.js(f"{row(orders.chat_id)}.innerText.includes('local.db')")
        assert page.js(f"{row(cart.chat_id)}.innerText.includes('{cart.worktree.branch} 上 1 个提交')")
        assert page.js("document.querySelector('.worktree-days').value") == "14"
        assert page.js("document.querySelector('.worktree-stray').innerText").startswith(str(gone.worktree.path))
        assert page.js("document.querySelectorAll('.worktrees-panel .cleanup-snapshot').length") == 1
        page.shot("worktree-panel", theme="dark")

        page.js(f"{button(cart.chat_id, '保留')}.click()")
        page.wait(f"!{row(cart.chat_id)}")
        llm.add_text("feat: add the menu")  # the merge's commit message
        page.js(f"{button(menu.chat_id, '合并')}.click()")
        page.wait(f"!{row(menu.chat_id)}")
        page.js(f"{button(orders.chat_id, '丢弃')}.click()")
        page.wait("!!document.querySelector('.confirm-dialog button.danger-fill')")
        page.js("document.querySelector('.confirm-dialog button.danger-fill').click()")
        page.wait(f"{ROWS}.length === 1")
        assert page.js(f"{GROUPS}.map(g => g.dataset.project)") == [str(cafe.resolve())]  # shop's group is gone

        page.js("[...document.querySelectorAll('.worktree-section-actions button')][0].click()")  # the stray
        page.wait("!document.querySelector('.worktree-stray')")
        page.js("[...document.querySelectorAll('.worktree-section-actions button')][0].click()")  # the snapshot
        page.wait("!document.querySelector('.worktrees-panel .cleanup-snapshot')")

        set_value(page, ".worktree-days", "0")
        deadline = time.monotonic() + 10
        while Store().settings().get("worktree_auto_keep_days") != 0 and time.monotonic() < deadline:
            time.sleep(0.1)

    with closing(Store()) as store:
        assert store.settings()["worktree_auto_keep_days"] == 0
    assert git.branch_exists(repo, cart.worktree.branch) and not cart.worktree.path.exists()
    assert git.out("show", f"{cart.worktree.branch}:draft.md", cwd=repo) == "draft"
    assert not git.branch_exists(repo, menu.worktree.branch)  # merged
    assert git.out("show", "main:menu.py", cwd=repo) == "# menu.py"
    assert not git.branch_exists(repo, orders.worktree.branch) and not orders.worktree.path.exists()
    assert not gone.worktree.path.exists() and not snapshot.exists()
    assert coffee.worktree.path.exists()  # the other project was not touched
    # Left: the kept session's branch, and the branch of the session deleted outside Familiar (the user's call).
    assert {wt.chat_id for wt in wm.pending(repo)} == {cart.chat_id, gone.chat_id}
    assert not (home_dir() / direct.SNAPSHOT_DIR / snapshot.name).exists()
