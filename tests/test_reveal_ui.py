"""Every reveal entry in the shipped UI, through real HTTP and a recording file manager."""

from contextlib import contextmanager
import json
import re
import subprocess
import sys
import time

import pytest

from familiar.config import chat_dir
from familiar.procutil import kill_tree, new_group
from familiar.server.desktop import free_port
from familiar.store import Store

from test_reveal import expected, recorder  # noqa: F401
from test_workspace_ui import BROWSER, browser_page

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")


@contextmanager
def reveal_server(root):
    port = free_port("127.0.0.1")
    log = root / "server.log"
    script = (
        "from familiar.server.app import create_app; import uvicorn; "
        "app = create_app('reveal-ui-test'); "
        f"print('URL http://127.0.0.1:{port}/#token=reveal-ui-test&local=' + app.state.local_token, flush=True); "
        f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='warning')"
    )
    with log.open("w", encoding="utf-8") as output:
        process = subprocess.Popen([sys.executable, "-c", script], stdout=output, stderr=output, **new_group())
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                found = re.search(r"URL (http://\S+)", log.read_text(encoding="utf-8"))
                if found:
                    # The browser waits for the page while uvicorn finishes binding.
                    import httpx

                    try:
                        if httpx.get(found[1].split("#")[0], timeout=1, trust_env=False).status_code == 200:
                            yield found[1]
                            return
                    except httpx.HTTPError:
                        pass
                assert process.poll() is None, log.read_text(encoding="utf-8")
                time.sleep(0.05)
            raise AssertionError("Reveal UI server did not start")
        finally:
            kill_tree(process)


def seed_tools(store, root, chat, mode):
    root.mkdir(parents=True, exist_ok=True)
    (root / "result.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60">'
                                    '<rect width="80" height="60" fill="teal"/></svg>', encoding="utf-8")
    (root / "notes.md").write_text("# Saved document\n", encoding="utf-8")
    task = store.add_task(chat, "Create a document and two pictures", "test", root, mode=mode)
    events = [{"type": "task_start", "work_dir": str(root), "mode": mode, "model": "test"}]
    for index, (name, args, files) in enumerate([
        ("Write", {"file_path": "notes.md", "content": "# Saved document\n"}, []),
        ("Chart", {"title": "Result"}, ["result.svg"]),
        ("GenerateImage", {"prompt": "An icon"}, ["result.svg"]),
    ]):
        events += [{"type": "step_start", "step": index + 1},
                   {"type": "tool_call", "id": str(index), "name": name, "args": args},
                   {"type": "tool_result", "id": str(index), "name": name, "output": "Saved", "files": files}]
    events.append({"type": "finish", "summary": "Files saved", "success": True, "steps": 3,
                   "total_tokens": 64, "elapsed": 1.0, "cost": 0})
    for event in events:
        store.record_event(task, event)
    store.finish_task(task, success=True, result="Files saved", reason="done")


def palette(page, query):
    page.click(".command-center")
    # The command centre opens QuickInput, whose DOM input uses the native setter through CDP input.
    page.wait("!!document.querySelector('.quick-input input')")
    page.cdp.call("Input.insertText", {"text": ">" + query})
    page.wait(f"document.querySelector('.quick-input')?.innerText.includes({json.dumps(query)})")


def test_reveal_entries_and_forwarded_ui(registry, project, tmp_path, recorder):
    registry.save()
    store = Store()
    store.open_folder(project)
    store.save_settings({"theme": "light", "workspace_area": "projects", "projects_dir": str(project)})
    session = store.new_chat(project, "Project files")
    seed_tools(store, project, session, "code")
    chat = store.new_chat(chat_dir(), "Chat files")
    seed_tools(store, chat_dir() / chat, chat, "chat")
    store.close()
    log = recorder[0]

    def clicked(page, selector, target):
        if log.exists():
            log.unlink()
        page.click(selector)
        page.wait("!document.querySelector('.reveal-menu')")
        deadline = time.monotonic() + 5
        while not log.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert log.exists(), page.js("document.body.innerText")
        args = json.loads(log.read_text(encoding="utf-8"))
        assert args == expected(target.resolve()), args

    with reveal_server(tmp_path) as url:
        with browser_page(url) as page:
            page.wait("!!document.querySelector('[aria-label=\"Project actions\"]')")
            page.click('[aria-label="Project actions"]')
            page.wait("!!document.querySelector('.reveal-menu [role=menuitem]')")
            page.shot("reveal-project-menu")
            clicked(page, ".reveal-menu button", project)
            page.click('.chat-row[role="treeitem"]')
            page.wait("document.querySelectorAll('.saved-picture .reveal-button').length === 2")
            clicked(page, ".tool-head-row .reveal-button", project / "notes.md")
            clicked(page, ".saved-picture .reveal-button", project / "result.svg")
            page.click('.activity[title^="Explorer"]')
            page.wait("!!document.querySelector('.tree-row[title=\"notes.md\"]')")
            page.js("document.querySelector('.tree-row[title=\"notes.md\"]').dispatchEvent("
                    "new MouseEvent('contextmenu', {bubbles:true, clientX:150, clientY:200}))")
            page.shot("reveal-file-menu", theme="dark")
            clicked(page, ".reveal-menu button", project / "notes.md")
            page.click('.tree-row[title="notes.md"]')
            palette(page, "File: Reveal Active File")
            clicked(page, ".quick-input .quick-row", project / "notes.md")
            palette(page, "File: Reveal Project Folder")
            clicked(page, ".quick-input .quick-row", project)
            page.workspace("Chat")
            page.click('.chat-row[role="listitem"]')
            page.wait("!!document.querySelector('.document-card .reveal-button')")
            clicked(page, ".view-actions .reveal-button", chat_dir() / chat)
            clicked(page, ".document-card .reveal-button", chat_dir() / chat / "notes.md")
            page.shot("reveal-chat-files")
        # An SSH-forwardable/printed URL has no local capability, even though its source is loopback.
        with browser_page(url.split("&local=")[0]) as page:
            page.wait("document.querySelector('.view-title h2')?.innerText === 'CHAT'")
            page.click('.chat-row[role="listitem"]')
            page.wait("!!document.querySelector('.document-card')")
            assert not page.js("document.querySelector('.reveal-button, [aria-label=\"Project actions\"]')")
            palette(page, "File:")
            assert "Reveal" not in page.js("document.querySelector('.quick-input').innerText")
