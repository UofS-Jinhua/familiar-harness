"""Saved items and typed Keep proposals in the shipped UI, using real files and Chromium."""

import json
import time
from contextlib import closing

import pytest
from conftest import rules_except
from test_workspace_ui import BROWSER, browser_page, ui_server

from familiar.agent import ChatSession
from familiar.config import chat_dir
from familiar.memory import add_memory, change_memory, memory_path, read_memory, read_user_memory, remember
from familiar.store import Store

pytestmark = [pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium"),
              pytest.mark.usefixtures("facts_wait_for_keep")]  # the Keep flow for facts and pointers


@pytest.fixture(autouse=True)
def said_unchecked(monkeypatch):
    """These tests store memories; whether the user said them is tests/test_memory_said.py's (H32)."""
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("memory-said"))


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_memory_replace_remove_confirm_undo_keep_and_refresh(llm, registry, project, tmp_path, language):
    registry.save()
    preferences = [{"type": "preference", "text": text, "scope": "project"}
                   for text in ("Use print", "Old preference", "Run tests first")]
    facts = [{"type": "fact", "text": text, "scope": "project"}
             for text in ("Old build command", "Obsolete fact", "Current fact", "Missing fact")]
    remember(project, preferences)
    add_memory(project, facts)
    before = memory_path(project).read_bytes()
    for proposals in ([{"replaces": "Use print", "text": "Use logging"},
                       {"replaces": "Old preference", "text": ""},
                       {"replaces": "Run tests first", "text": "Run tests first"}],
                      [{"replaces": "Old build command", "text": "New build command"},
                       {"replaces": "Obsolete fact", "text": ""},
                       {"replaces": "Current fact", "text": "Current fact"}],
                      [{"replaces": "Missing fact", "text": "New missing fact"}]):
        llm.add_tool_calls([("finish", {"success": True, "summary": "Checked", "remember": proposals})])
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False)
        for n in range(3):
            assert chat.run(f"Inspect {n}").success
        change_memory(project, facts[-1], None)
        store.open_folder(project)
        store.save_settings({"theme": "light", "language": language, "workspace_area": "projects"})
        with ui_server(tmp_path) as url, browser_page(url) as page:
            open_chat(page)
            page.wait("document.querySelectorAll('.remembered-item .memory-line button').length === 5")
            page.wait("document.querySelectorAll('.memory-proposal input').length === 3")
            words = page.js("document.querySelector('.main').innerText")
            labels = ("Replaced", "Removed", "Confirmed", "Replace", "Remove", "Confirm", "Original entry is no longer in the file") \
                if language == "en" else ("已替换", "已删除", "已核对", "替换", "删除", "核对", "原条目已不在")
            assert all(label in words for label in labels)
            assert "Use print → Use logging" in words and "Old build command → New build command" in words
            page.js("document.querySelector('.memory-remembered').scrollIntoView({block:'start'})")
            page.shot(f"memory-replace-{language}")
            for selector, remaining in ((".remembered-item:nth-of-type(1)", 3),
                                        (".remembered-item:nth-of-type(2)", 2),
                                        (".remembered-item:nth-of-type(3)", 0)):
                page.click(selector + " .memory-line button:first-child")
                page.wait(f"document.querySelectorAll('.remembered-item .memory-line button').length === {remaining}")
            assert memory_path(project).read_bytes() == before.replace(
                next(line for line in before.splitlines(keepends=True) if b"Missing fact" in line), b"")
            page.cdp.call("Page.reload")
            open_chat(page)
            page.wait("document.querySelectorAll('.remembered-item .memory-line button').length === 0")
            page.wait("document.querySelectorAll('.memory-proposal input').length === 3")
            page.js("document.querySelector('.memory-proposal').scrollIntoView({block:'start'})")
            page.shot(f"memory-replace-proposals-{language}")
            page.click(".memory-proposal .primary")
            page.wait("document.querySelectorAll('.memory-proposal input').length === 0")
            entries = read_memory(project)
            assert any(entry["text"] == "New build command" for entry in entries)
            assert not any(entry["text"] == "Obsolete fact" for entry in entries)
            assert any(entry["text"] == "Current fact" for entry in entries)
            page.cdp.call("Page.reload")
            open_chat(page)
            page.wait("document.querySelectorAll('.memory-proposal').length === 2")
            page.wait("document.querySelectorAll('.memory-proposal input').length === 0")
            assert page.js("document.querySelectorAll('.memory-proposal .primary').length") == 0
            assert labels[-1] in page.js("document.querySelector('.main').innerText")


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_chat_remember_privacy_project_scope_and_cloud_setting(llm, registry, project, tmp_path, language):
    en = language == "en"
    registry.save()
    preference = {"type": "preference", "text": "Keep replies short", "scope": "project"}
    llm.add_tool_calls([("Remember", preference)])
    llm.add_text("I will keep replies short.")
    llm.add_tool_calls([("finish", {"success": True, "summary": "Checked", "remember": [
        {"type": "preference", "text": "Run pytest first", "scope": "project"},
        {"type": "user", "text": "Python developer", "scope": "all"},
    ]})])
    with closing(Store()) as store:
        chat = ChatSession(registry, chat_dir(), store=store)
        chat.run("Remember to keep replies short")
        project_chat = ChatSession(registry, project, store=store, isolate=False)
        project_chat.run("Inspect")
        store.open_folder(project)
        store.save_settings({"theme": "light", "language": language, "workspace_area": "chat"})
        with ui_server(tmp_path) as url, browser_page(url) as page:
            open_chat(page, "listitem")
            toggle = '.memory-controls [role="switch"]'
            page.wait(f"document.querySelector({json.dumps(toggle)})?.getAttribute('aria-checked') === 'false'")
            assert page.js("document.querySelectorAll('.memory-controls select').length") == 0
            assert page.js("document.querySelector('.memory-remembered').previousElementSibling.textContent.includes('I will keep replies short')")
            page.click(toggle)
            page.wait(f"document.querySelector({json.dumps(toggle)}).getAttribute('aria-checked') === 'true'")
            assert read_user_memory()[0]["local_only"]
            page.cdp.call("Page.reload")
            open_chat(page, "listitem")
            page.wait(f"document.querySelector({json.dumps(toggle)})?.getAttribute('aria-checked') === 'true'")
            page.shot(f"user-memory-chat-{language}")
            # Chat keeps the same undo/edit controls under the answer.
            page.click('.memory-line button:last-child')
            page.js("document.querySelector('.memory-edit input').select()")
            page.cdp.call("Input.insertText", {"text": "Use brief replies"})
            page.click('.memory-edit .primary')
            page.wait("document.querySelector('.memory-line') && document.querySelector('.memory-line').textContent.includes('Use brief replies')")
            assert read_user_memory()[0]["local_only"]
            page.click('.memory-line button:first-child')
            page.wait("document.querySelectorAll('.memory-controls').length === 0")
            assert not any(entry["text"] == "Use brief replies" for entry in read_user_memory())
            page.click('.workspace-switch button:nth-child(2)')
            page.wait(f"document.querySelector('.workspace-switch .selected').innerText === {'Projects' if en else '项目'!r}")
            open_chat(page)
            scope = '.memory-controls select'
            page.wait(f"document.querySelector({json.dumps(scope)})?.value === 'project'")
            assert page.js("document.querySelectorAll('.memory-controls select').length") == 1  # user cannot change scope
            page.click(toggle)
            page.wait(f"document.querySelector({json.dumps(toggle)}).getAttribute('aria-checked') === 'true'")
            page.js(f"const s = document.querySelector({json.dumps(scope)}); const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set; setter.call(s, 'all'); s.dispatchEvent(new Event('change', {{bubbles:true}}))")
            page.wait(f"document.querySelector({json.dumps(scope)}).value === 'all'")
            page.wait("!document.querySelector('.remembered-item .tone-error')")
            page.cdp.call("Page.reload")
            open_chat(page)
            page.wait(f"document.querySelector({json.dumps(scope)})?.value === 'all'")
            assert not read_memory(project)
            moved = next(entry for entry in read_user_memory() if entry["text"] == "Run pytest first")
            assert moved["local_only"] and moved["scope"] == "all"
            page.shot(f"user-memory-project-{language}")
            page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
            label = "Cloud models also use my memory" if en else "云端模型也使用我的记忆"
            setting = f'.settings-dialog [role="switch"][aria-label="{label}"]'
            page.wait(f"document.querySelector({json.dumps(setting)})?.getAttribute('aria-checked') === 'true'")
            detail = page.js(f"document.querySelector({json.dumps(setting)}).closest('.setting-row').innerText")
            assert ("Project memory is unaffected" if en else "项目记忆不受影响") in detail
            page.js(f"document.querySelector({json.dumps(setting)}).scrollIntoView({{block:'center'}})")
            page.click(setting)
            page.wait(f"document.querySelector({json.dumps(setting)}).getAttribute('aria-checked') === 'false'")
            page.wait("fetch('/api/settings', {headers: {Authorization:'Bearer '+sessionStorage.getItem('la-token')}}).then(r=>r.json()).then(s=>s.memory_to_cloud === false)")
            page.shot(f"user-memory-settings-{language}")


def open_chat(page, role="treeitem"):
    """Click the chat until its transcript shows: a click while the page is still loading can be undone."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        page.click(f".chat-row[role={role}]")
        settle = time.monotonic() + 2
        while time.monotonic() < settle:
            if page.js("!!document.querySelector('.memory-remembered')"):
                return
            time.sleep(0.05)
    raise AssertionError(f"the chat did not open: {page.js('document.body.innerText')}")


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_unattended_proposal_can_be_kept_after_closing_and_reopening(llm, registry, project, tmp_path, language):
    registry.save()
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "Checked"})])
    preference = {"type": "preference", "text": "Use logging for debugging", "scope": "project"}
    fact = {"type": "fact", "text": "The project has notes", "scope": "project"}
    llm.add_tool_calls([("finish", {"success": True, "summary": "Checked", "remember": [preference, fact]})])
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False, subtasks=False)
        chat.on_event = lambda event: chat.steer(preference["text"]) if event["type"] == "tool_call" \
            and event["name"] == "Glob" else None
        assert chat.run("Inspect the project").success
        assert read_memory(project) == [preference]
        store.open_folder(project)
        store.save_settings({"theme": "light", "language": language, "workspace_area": "projects"})
        with ui_server(tmp_path) as url:
            with browser_page(url) as page:
                open_chat(page)
                page.wait("document.querySelectorAll('.memory-proposal .primary').length === 1")
            with browser_page(url) as page:
                open_chat(page)
                page.wait("document.querySelectorAll('.memory-proposal .primary').length === 1")
                page.shot(f"memory-reopened-{language}")
                page.click(".memory-proposal .primary")
                page.wait("document.querySelectorAll('.memory-proposal input').length === 0")
                assert read_memory(project) == [preference, fact]
                page.shot(f"memory-kept-{language}")


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_remembered_undo_edit_refresh_and_typed_proposals(llm, registry, project, tmp_path, language):
    registry.save()
    preference = {"type": "preference", "text": "Run pytest -x first", "scope": "project"}
    user = {"type": "user", "text": "I mainly write Python", "scope": "all"}
    llm.add_tool_calls([("finish", {"success": True, "summary": "Small change completed", "remember": [
        preference, user, {"type": "pointer", "text": "Tests: pytest -x"},
    ]})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "Project checked", "remember": [
        {"type": "fact", "text": "The package has a CLI"},
    ]})])
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False)
        chat.run("Make a small change")
        chat.run("Check the project")
        store.open_folder(project)
        store.save_settings({"theme": "light", "language": language, "workspace_area": "projects"})
        with ui_server(tmp_path) as url, browser_page(url) as page:
            open_chat(page)
            page.wait("document.querySelectorAll('.remembered-item .memory-line button').length === 4")
            page.wait("document.querySelectorAll('.memory-proposal .primary').length === 2")
            words = page.js("document.querySelector('.main').innerText")
            if language == "en":
                assert "Saved" in words and "This project" in words and "All projects" in words
                assert "Waiting for you to keep" in words
                assert "Preference" in words and "About you" in words and "Pointer" in words and "Fact" in words
            else:
                assert "已保存" in words and "这个项目" in words and "所有项目" in words
                assert "待你确认" in words
                assert "偏好" in words and "用户画像" in words and "位置" in words and "事实" in words
            page.shot(f"memory-{language}")
            page.click(".remembered-item:nth-of-type(2) .memory-line button:last-child")
            page.click(".memory-edit input")
            page.js("document.querySelector('.memory-edit input').select()")
            edited = "I write Python and SQL"
            page.cdp.call("Input.insertText", {"text": edited})
            page.click(".memory-edit .primary")
            page.wait(f"document.querySelector('.memory-remembered').textContent.includes({json.dumps(edited)})")
            assert read_user_memory() == [{**user, "text": edited}]
            page.cdp.call("Page.reload")
            open_chat(page)
            page.wait(f"document.querySelector('.memory-remembered')?.textContent.includes({json.dumps(edited)})")
            page.wait("document.querySelectorAll('.remembered-item .memory-line button').length === 4")
            page.click(".remembered-item .memory-line button:first-child")
            page.wait("document.querySelectorAll('.remembered-item .memory-line button').length === 2")
            assert read_memory(project) == []
            page.cdp.call("Page.reload")
            open_chat(page)
            page.wait("document.querySelectorAll('.remembered-item .memory-line button').length === 2")
            assert page.js("document.querySelector('.memory-remembered').innerText").count(
                "Undone / not in the file" if language == "en" else "已撤销 / 不在文件里") == 1
            # A user can also remove the line in their editor; refresh must then offer no edit or undo.
            assert change_memory(project, {**user, "text": edited}, None)
            page.cdp.call("Page.reload")
            open_chat(page)
            page.wait("document.querySelector('.memory-remembered') && document.querySelectorAll('.remembered-item button').length === 0")
            # Keep retains pointer/fact types, rather than saving their labels as part of the text.
            page.wait("document.querySelectorAll('.memory-proposal .primary').length === 2")
            page.click(".memory-proposal .primary")
            page.wait("document.querySelectorAll('.memory-proposal .primary').length === 1")
            page.click(".memory-proposal .primary")
            page.wait("document.querySelectorAll('.memory-proposal input').length === 0")
            done = "Kept for this project" if language == "en" else "已为这个项目记住"
            assert done in page.js("document.querySelector('.main').innerText")
            assert {entry["type"] for entry in read_memory(project)} == {"fact", "pointer"}
