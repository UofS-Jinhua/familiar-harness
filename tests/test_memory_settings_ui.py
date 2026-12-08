"""The memory settings page in the shipped bundle, against real files, HTTP and Chromium."""

import json
from contextlib import closing
from urllib.parse import urlsplit

import pytest
from websockets.sync.client import connect
from test_approval_ui import wait_for
from test_memory import commit_file, item, memory_repo, said_unchecked  # noqa: F401
from test_memory_ui import open_chat
from test_workspace_ui import BROWSER, browser_page, ui_server

from familiar.agent import ChatSession
from familiar.memory import add_memory, memory_path, read_memory, read_user_memory, remember, user_memory_path
from familiar.store import Store

pytestmark = [pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium"),
              pytest.mark.usefixtures("facts_wait_for_keep")]  # the Keep flow for facts and pointers
USER = ".memory-file:nth-of-type(1)"
PROJECT = ".memory-file:nth-of-type(2)"
PREF = PROJECT + ' .memory-row[data-type="preference"]'


def open_memory_settings(page, en):
    page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
    label = "Memory" if en else "记忆"
    page.wait(f"[...document.querySelectorAll('.settings-tab')].some(b => b.textContent.trim() === {json.dumps(label)})")
    page.js(f"[...document.querySelectorAll('.settings-tab')].find(b => b.textContent.trim() === {json.dumps(label)}).click()")
    page.wait("!!document.querySelector('.memory-settings')")


def set_value(page, selector, value):
    page.js(f"(() => {{ const el = document.querySelector({json.dumps(selector)}); "
            f"Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value').set.call(el, {json.dumps(value)}); "
            "el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', {bubbles:true})); })()")


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_memory_settings_edit_delete_local_move_add_and_chat(llm, registry, memory_repo, tmp_path, language):
    en = language == "en"
    project = memory_repo
    registry.save()
    remember(project, [item("Python developer", "user", "all")])
    add_memory(project, [item("Tests run with Makefile"), item("See other.txt", "pointer")])
    commit_file(project, "Makefile")
    llm.add_tool_calls([("finish", {"success": True, "summary": "Ready", "remember": [item("Run checks first", "preference")]})])
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False)
        assert chat.run("Inspect project").success
        notes = "\n## 手写说明\nPreserve this paragraph.\n\n"
        with memory_path(project).open("a", encoding="utf-8") as stream:
            stream.write(notes)
        store.open_folder(project)
        store.save_settings({"theme": "light", "language": language, "workspace_area": "projects"})
        with ui_server(tmp_path) as url, browser_page(url) as page:
            open_chat(page)
            open_memory_settings(page, en)
            page.wait("document.querySelectorAll('.memory-file').length === 2")
            page.wait("document.querySelectorAll('.memory-stale').length === 1")
            assert ("All projects and Chat" if en else "所有项目和 Chat 共用") in page.js(f"document.querySelector('{USER} h3').textContent")
            assert project.name in page.js(f"document.querySelector('{PROJECT} h3').textContent")
            assert "手写说明" not in page.js("document.querySelector('.memory-settings').textContent")
            assert page.js(f"document.querySelectorAll('{USER} .memory-add option').length") == 2
            assert page.js(f"document.querySelectorAll('{PROJECT} .memory-add option').length") == 4
            assert page.js("[...document.querySelectorAll('.memory-group h4')].map(e => e.textContent)") == (
                ["About you", "Preference", "Fact", "Pointer"] if en else ["用户画像", "偏好", "事实", "位置"])
            assert page.js("[...document.querySelectorAll('.memory-row time')].every(e => /\\d{4}-\\d{2}-\\d{2}/.test(e.textContent))")
            # This browser has no local-launch capability; file-manager actions stay hidden.
            assert page.js("document.querySelectorAll('.memory-settings .reveal-button').length") == 0
            page.shot(f"memory-settings-{language}")
            page.shot(f"memory-settings-narrow-{language}", width=390)
            assert page.js("document.querySelector('.settings-page').scrollWidth <= document.querySelector('.settings-page').clientWidth + 1")
            page.shot(f"memory-settings-wide-{language}")
            page.click(PREF + " .memory-row-actions > button:first-of-type")
            set_value(page, PREF + " input", "Run pytest first")
            page.click(PREF + " .memory-row-edit .primary")
            page.wait(f"document.querySelector({json.dumps(PREF + ' .memory-row-text')})?.textContent === 'Run pytest first'")
            assert next(entry for entry in read_memory(project) if entry["type"] == "preference")["text"] == "Run pytest first"
            page.click(PREF + ' [role="switch"]')
            page.wait(f"document.querySelector({json.dumps(PREF + ' [role=switch]')}).getAttribute('aria-checked') === 'true'")
            assert next(entry for entry in read_memory(project) if entry["type"] == "preference")["local_only"]
            page.click(PREF + " .memory-row-actions > button:nth-of-type(2)")
            moved = USER + ' .memory-row[data-type="preference"]'
            page.wait(f"!!document.querySelector({json.dumps(moved)}) && !document.querySelector({json.dumps(PREF)})")
            assert next(entry for entry in read_user_memory() if entry["type"] == "preference")["local_only"]
            page.click(moved + " .memory-row-actions > button:nth-of-type(2)")
            page.wait(f"!!document.querySelector({json.dumps(PREF)})")
            page.click(PREF + " .memory-row-actions > button:last-child")
            page.wait("!!document.querySelector('.memory-delete-confirm')")
            assert any(entry["type"] == "preference" for entry in read_memory(project))
            page.click(".memory-delete-confirm button:last-child")
            page.wait("!document.querySelector('.memory-delete-confirm')")
            page.click(PREF + " .memory-row-actions > button:last-child")
            page.click(".memory-delete-confirm button:first-child")
            page.wait(f"!document.querySelector({json.dumps(PREF)})")
            assert not any(entry["type"] == "preference" for entry in read_memory(project))
            set_value(page, PROJECT + " .memory-add select", "pointer")
            set_value(page, PROJECT + " .memory-add input", "Docs: other.txt")
            page.click(PROJECT + " .memory-add .primary")
            page.wait("document.querySelector('.memory-settings').textContent.includes('Docs: other.txt')")
            assert read_memory(project)[-1]["type"] == "pointer"
            assert "files: other.txt" in memory_path(project).read_text(encoding="utf-8")
            set_value(page, PROJECT + " .memory-add input", "Docs: other.txt")
            page.click(PROJECT + " .memory-add .primary")
            duplicate = "Already there" if en else "已经有了"
            page.wait(f"document.querySelector('.memory-add-message')?.textContent === {json.dumps(duplicate)}")
            assert sum(entry["text"] == "Docs: other.txt" for entry in read_memory(project)) == 1
            set_value(page, PROJECT + " .memory-add select", "user")
            set_value(page, PROJECT + " .memory-add input", "Also writes SQL")
            page.js(f"document.querySelector('{PROJECT} .memory-add').requestSubmit()")
            page.wait(f"document.querySelector('{USER}').textContent.includes('Also writes SQL')")
            assert read_user_memory()[-1]["type"] == "user"
            assert notes in memory_path(project).read_text(encoding="utf-8")
            page.js("document.querySelector('.settings-dialog').dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles:true}))")
            page.wait("!document.querySelector('.settings-dialog')")
            # Hand edits appear the next time this page opens.
            with user_memory_path().open("a", encoding="utf-8") as stream:
                stream.write("- [preference] Hand edited outside the app\n")
            open_memory_settings(page, en)
            page.wait("document.querySelector('.memory-settings').textContent.includes('Hand edited outside the app')")
            page.js("document.querySelector('.settings-dialog').dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles:true}))")
            page.wait("!document.querySelector('.settings-dialog')")
            page.click(".workspace-switch button:first-child")
            page.wait(f"document.querySelector('.workspace-switch .selected').innerText === {json.dumps('Chat' if en else '聊天')}")
            open_memory_settings(page, en)
            page.wait("document.querySelectorAll('.memory-file').length === 1")
            assert page.js("document.querySelectorAll('.memory-row-actions > button').length") == 6  # edit/delete for three entries


def test_open_memory_page_refreshes_on_remembered_and_task_end(llm, registry, project, tmp_path):
    registry.save()
    llm.add_tool_calls([("finish", {"success": True, "summary": "Ready", "remember": [item("Initial preference", "preference")]})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "Done", "remember": [
        item("Arrived while settings open", "preference"), item("Kept later", "fact")
    ]})])
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False)
        assert chat.run("Prepare").success
        store.open_folder(project)
        store.save_settings({"theme": "light", "language": "en", "workspace_area": "projects"})
        with ui_server(tmp_path) as url, browser_page(url) as page:
            open_chat(page)
            open_memory_settings(page, True)
            page.wait("document.querySelectorAll('.memory-file').length === 2")
            parts = urlsplit(url)
            token = parts.fragment.removeprefix("token=")
            with connect(f"ws://{parts.netloc}/ws?token={token}", max_size=None) as ws:
                ws.recv()
                ws.send(json.dumps({"type": "run", "work_dir": str(project), "chat_id": chat.chat_id, "task": "Remember", "isolate": False}))
                wait_for(ws, "task_finished")
            page.wait("document.querySelector('.memory-settings').textContent.includes('Arrived while settings open')")
            page.js("document.querySelector('.settings-dialog').dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true}))")
            page.wait("!document.querySelector('.settings-dialog')")
            page.wait("!!document.querySelector('.memory-proposal .primary')")
            # Keep is initiated underneath the open Settings page: its normal handler refreshes it.
            open_memory_settings(page, True)
            page.wait("document.querySelectorAll('.memory-file').length === 2")
            page.click(".memory-proposal .primary")
            page.wait("document.querySelector('.memory-settings').textContent.includes('Kept later')")
            assert any(entry["text"] == "Kept later" for entry in read_memory(project))


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_disabled_memory_page_has_no_actions(registry, project, tmp_path, monkeypatch, language):
    registry.save()
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    with closing(Store()) as store:
        store.open_folder(project)
        store.save_settings({"language": language})
        with ui_server(tmp_path) as url, browser_page(url) as page:
            page.wait(f"document.documentElement.lang === {json.dumps(language)}")
            open_memory_settings(page, language == "en")
            label = "Memory types are disabled" if language == "en" else "记忆分类已关闭"
            page.wait(f"document.querySelector('.memory-settings').textContent.trim() === {json.dumps(label)}")
            assert page.js("document.querySelectorAll('.memory-settings button, .memory-settings input, .memory-settings select').length") == 0


def test_memory_page_without_an_open_project(registry, tmp_path):
    registry.save()
    with closing(Store()) as store:
        store.save_settings({"language": "en"})
        with ui_server(tmp_path) as url, browser_page(url) as page:
            page.wait("!!document.querySelector('.home')")
            open_memory_settings(page, True)
            page.wait("document.querySelectorAll('.memory-file').length === 1")
            assert page.js("document.querySelectorAll('.memory-add option').length") == 2
