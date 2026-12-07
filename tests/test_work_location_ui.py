"""The new session's place in the shipped bundle (H30): the three choices, the confirmation, and a task run
from the page whose commit holds only its own file while the user's staged file stays staged."""

import json
import subprocess
import time
from contextlib import closing

import pytest
from test_memory_settings_ui import set_value
from test_workspace_ui import BROWSER, browser_page, ui_server
from test_work_location import repo, sh  # noqa: F401  (the repository fixture)

from familiar.procutil import quiet
from familiar.store import Store
from familiar.worktree import direct

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
PICKER = ".chat-header .location-picker"
# The chosen place: the segmented control's checked option.
CHOSEN = f"document.querySelector('{PICKER} [aria-checked=true]')?.dataset.value"


def pick(page, value):
    page.click(f"{PICKER} [data-value={json.dumps(value)}]")


def test_choosing_a_commit_per_task_asks_once_and_commits_only_the_tasks_files(llm, registry, repo, tmp_path):  # noqa: F811
    registry.save()
    (repo / "notes.txt").write_text("my own notes\n", encoding="utf-8")
    sh("add", "notes.txt", cwd=repo)
    with closing(Store()) as store:
        store.open_folder(repo)
        store.save_settings({"workspace_area": "projects", "projects_dir": str(repo), "language": "zh-Hans"})
    llm.add_tool_calls([("Write", {"file_path": "util.py", "content": "def f():\n    return 1\n"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "added util.py"})])
    llm.add_text("feat: add util.py")

    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.click(f'[aria-label="在 {repo.name} 中新建会话"]')
        page.wait(f"{CHOSEN} === 'branch'")
        options = page.js(f"[...document.querySelectorAll('{PICKER} button')].map(o => [o.textContent, o.title])")
        assert options == [["独立分支", "在独立分支上工作：审阅更改后再合并"], ["提交到 main", "在当前分支 main 上工作，每个任务提交一次"],
                           ["直接改 main", "在当前分支 main 上工作，不提交"]]

        # No commits on the user's branch without a yes; cancelling leaves everything as it was.
        pick(page, "commit")
        page.wait("!!document.querySelector('.confirm-dialog')")
        assert page.js("document.querySelector('.confirm-dialog').innerText.includes('每个任务都提交到 main')")
        page.shot("location-confirm", theme="dark")
        page.js("[...document.querySelectorAll('.confirm-dialog button')].find(b => b.textContent.trim() === '取消').click()")
        page.wait("!document.querySelector('.confirm-dialog')")
        assert page.js(CHOSEN) == "branch"
        assert direct.location(repo) == "branch"

        pick(page, "folder")  # no question for this one
        page.wait(f"{CHOSEN} === 'folder'")
        assert direct.location(repo) == "folder" and page.js("!document.querySelector('.confirm-dialog')")

        pick(page, "commit")
        page.wait("!!document.querySelector('.confirm-dialog button.primary')")
        page.js("document.querySelector('.confirm-dialog button.primary').click()")
        page.wait(f"{CHOSEN} === 'commit'")
        assert direct.location(repo) == "commit"
        assert page.js("document.querySelector('.welcome').innerText.includes('每个任务的更改将提交到 main')")

        set_value(page, ".composer textarea", "add util.py")
        page.click(".composer-actions button.primary")
        page.wait("document.querySelector('.main')?.innerText.includes('added util.py')"
                  " && document.querySelector('.chat-header .where')?.innerText.includes('在文件夹中')")
        assert page.js("document.querySelector('.task-work-place').innerText") == (
            "在当前分支 main 上直接工作 · 有改动时提交到这个分支")
        deadline = time.monotonic() + 15  # the result shows once the task has ended, its commit made
        while "feat: add util.py" not in sh("log", "--format=%s", "main", cwd=repo) and time.monotonic() < deadline:
            time.sleep(0.1)

    log = sh("log", "--format=%s", "main", cwd=repo).splitlines()
    assert log[0] == "feat: add util.py" and len(log) == 2
    assert sh("show", "--name-only", "--format=", "main", cwd=repo).split() == ["util.py"]
    assert sh("diff", "--cached", "--name-only", cwd=repo).split() == ["notes.txt"]
    # Remembered for the repository: a new page starts the next session the same way.
    assert subprocess.run(["git", "config", "--get", direct.DIRECT_KEY], cwd=repo, capture_output=True,
                          text=True, **quiet()).stdout.strip() == "true"


def test_existing_folder_chat_records_the_new_commit_preference(llm, registry, repo, tmp_path):  # noqa: F811
    registry.save()
    with closing(Store()) as store:
        store.open_folder(repo)
        store.save_settings({"workspace_area": "projects", "projects_dir": str(repo), "language": "zh-Hans"})
    direct.set_location(repo, "folder")
    llm.add_tool_calls([("finish", {"success": True, "summary": "First task done"})])
    llm.add_text("Folder session")
    llm.add_tool_calls([("finish", {"success": True, "summary": "Second task done"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "Branch task done"})])
    llm.add_text("Branch session")

    with ui_server(tmp_path) as url, browser_page(url) as page:
        new = f'[aria-label="在 {repo.name} 中新建会话"]'
        folder = "在文件夹里直接工作 · 本次不自动提交"
        committing = "在当前分支 main 上直接工作 · 有改动时提交到这个分支"
        locations = "[...document.querySelectorAll('.task-work-place')].map(e => e.innerText)"
        page.click(new)
        page.wait(f"{CHOSEN} === 'folder'")
        set_value(page, ".composer textarea", "Inspect the folder")
        page.click(".composer-actions button.primary")
        row = "[...document.querySelectorAll('.chat-row')].find(e => e.innerText.includes('Folder session'))"
        page.wait(f"!!{row}")
        assert page.js(locations) == [folder]

        page.click(new)
        page.wait(f"{CHOSEN} === 'folder'")
        pick(page, "commit")
        page.click(".confirm-dialog button.primary")
        page.wait(f"{CHOSEN} === 'commit'")
        page.js(f"{row}.click()")
        page.wait(f"JSON.stringify({locations}) === JSON.stringify([{json.dumps(folder)}])")
        set_value(page, ".composer textarea", "Inspect the folder again")
        page.click(".composer-actions button.primary")
        page.wait("document.querySelectorAll('.main .finish').length === 2")
        assert page.js(locations) == [folder, committing]
        page.shot("recorded-work-places")

        page.click(new)
        page.wait(f"{CHOSEN} === 'commit'")
        pick(page, "branch")
        page.wait(f"{CHOSEN} === 'branch'")
        # While the other session's task is still ending, the new session's box waits for it: it never sends its
        # text to that task as an interjection.
        if page.js("!!document.querySelector('.composer textarea').disabled"):
            assert page.js("document.querySelector('.composer textarea').placeholder").startswith("另一个任务正在运行")
        page.wait("!document.querySelector('.composer textarea').disabled")
        set_value(page, ".composer textarea", "Inspect on a branch")
        page.click(".composer-actions button.primary")
        page.wait("document.querySelector('.main .finish')?.innerText.includes('Branch task done')")
        [where] = page.js(locations)
        assert where.startswith("在分支 la/") and where.endswith(" 上工作 · 有改动时提交到这个分支")


def test_the_base_branch_is_picked_from_a_list_that_filters_and_answers_keys(llm, registry, repo, tmp_path):  # noqa: F811
    """A new branch's base: a pill opening a list (current branch first and marked, filtered as typed, arrows and
    Enter pick), and the empty page says which branch the session starts from."""
    registry.save()
    for name in ("develop", "docs/readme", "feature/login", "feature/monitor", "fix/focus", "release/1.4"):
        sh("branch", name, cwd=repo)
    with closing(Store()) as store:
        store.open_folder(repo)
        store.save_settings({"workspace_area": "projects", "projects_dir": str(repo), "language": "en"})
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.click(f'[aria-label="New session in {repo.name}"]')
        page.wait(f"{CHOSEN} === 'branch'")
        page.click(".chat-header button.base-pick")
        names = "[...document.querySelectorAll('.branch-option')].map(o => o.innerText.trim())"
        page.wait(f"{names}.length === 7")
        assert page.js(names)[0].startswith("main") and "current" in page.js(names)[0]
        assert page.js("document.querySelector('.branch-option[aria-selected=true]').innerText").startswith("main")
        page.wait("document.activeElement === document.querySelector('.branch-search input')")
        page.cdp.call("Input.insertText", {"text": "feat"})
        page.wait(f"JSON.stringify({names}) === JSON.stringify(['feature/login', 'feature/monitor'])")
        for key, code in (("ArrowDown", 40), ("Enter", 13)):
            for kind in ("keyDown", "keyUp"):
                page.cdp.call("Input.dispatchKeyEvent", {"type": kind, "key": key, "code": key, "windowsVirtualKeyCode": code})
        page.wait("!document.querySelector('.branch-pop')")
        assert page.js("document.querySelector('.base-pick .base-name').innerText") == "feature/monitor"
        page.wait("document.querySelector('.welcome strong')?.innerText === 'feature/monitor'")
        # A click outside closes the list without changing the choice.
        page.click(".chat-header button.base-pick")
        page.wait("!!document.querySelector('.branch-pop')")
        page.js("document.querySelector('.welcome').dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))")
        page.wait("!document.querySelector('.branch-pop')")
        assert page.js("document.querySelector('.base-pick .base-name').innerText") == "feature/monitor"
