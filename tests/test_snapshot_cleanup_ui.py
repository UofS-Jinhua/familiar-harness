"""The clean-up dialog lists the private snapshots of deleted folders and deletes the ticked ones (H28)."""

from contextlib import closing

import pytest

from familiar.config import home_dir
from familiar.fsutil import remove_tree
from familiar.store import Store
from familiar.worktree import direct
from tests.test_workspace_ui import BROWSER, browser_page, ui_server

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")

ROWS = "[...document.querySelectorAll('.cleanup-dialog .cleanup-snapshot')]"


def test_the_dialog_deletes_the_ticked_snapshots(registry, project, tmp_path):
    registry.save()
    gone = tmp_path / "old-shop"
    gone.mkdir()
    git_dir = direct.take(gone).git_dir
    assert remove_tree(gone)
    with closing(Store()) as store:
        store.open_folder(project)
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": "zh-Hans"})
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.click(".folder-button")
        page.wait("[...document.querySelectorAll('.project-list .menu-item')].some(b => b.innerText.includes('清理已删除文件夹的会话（1）'))")
        page.js("[...document.querySelectorAll('.project-list .menu-item')].find(b => b.innerText.includes('清理')).click()")
        page.wait(f"{ROWS}.length === 1")
        assert page.js(f"{ROWS}[0].innerText.includes({str(gone.resolve())!r})")
        assert page.js(f"{ROWS}[0].innerText.includes('文件夹已不存在')")
        assert page.js(f"{ROWS}[0].querySelector('input').checked")
        page.shot("cleanup-snapshots", theme="dark")
        page.js("[...document.querySelectorAll('.cleanup-dialog .modal-actions button')].pop().click()")
        page.wait("!document.querySelector('.cleanup-dialog')")
    assert not git_dir.exists()
    assert {p.name for p in (home_dir() / direct.SNAPSHOT_DIR).iterdir() if p.is_dir()} == set()
