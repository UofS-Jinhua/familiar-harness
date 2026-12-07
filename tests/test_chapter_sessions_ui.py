"""The writing session setting and saved chapter progress in both shipped UI languages."""

import json
from contextlib import closing

import pytest
from test_workspace_ui import BROWSER, browser_page, ui_server

from familiar.store import Store

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_chapter_setting_defaults_off_persists_and_replays_progress(registry, project, tmp_path, language):
    registry.save()
    en = language == "en"
    label = "Start a new session after each chapter" if en else "每章完成后开启新会话"
    detail = ("Write mode uses a fresh continuation package after a new chapter and its summary are saved. Requires outline.md."
              if en else "写作模式保存新章节和摘要后，用新的续写包开启会话。需要 outline.md。")
    selector = f'.settings-dialog [role="switch"][aria-label="{label}"]'
    with closing(Store()) as store:
        store.save_settings({"language": language, "theme": "light"})
        store.open_folder(project)
        chat = store.new_chat(project, "Chapter replay")
        task = store.add_task(chat, "Write two chapters", "test", project)
        for event in ({"type": "step_start", "step": 1},
                      {"type": "usage", "step": 1, "context_tokens": 100, "context_limit": 8192,
                       "chapters": {"written": 2, "total": 4}},
                      {"type": "chapter_session", "chapter": 2, "total": 4, "session": 3}):
            store.record_event(task, event)
        store.finish_task(task, success=True, result="Done", reason="finished")
        with ui_server(tmp_path) as url, browser_page(url) as page:
            page.wait("document.querySelectorAll('.chat-row').length > 0")
            page.click(".chat-row")
            progress = "chapters 2/4" if en else "章节 2/4"
            transition = "chapter 2/4 complete" if en else "第 2/4 章完成"
            page.wait(f"document.querySelector('.main').innerText.includes({json.dumps(transition)})")
            assert progress in page.js("document.querySelector('.main').innerText")
            page.shot(f"chapter-replay-{language}")

            def open_settings():
                page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
                page.wait(f"!!document.querySelector({json.dumps(selector)})")
                page.js(f"document.querySelector({json.dumps(selector)}).scrollIntoView({{block:'center'}})")

            open_settings()
            assert page.js(f"document.querySelector({json.dumps(selector)}).getAttribute('aria-checked')") == "false"
            assert detail in page.js(f"document.querySelector({json.dumps(selector)}).closest('.setting-row').innerText")
            page.shot(f"chapter-settings-off-{language}")
            page.click(selector)
            page.wait("fetch('/api/settings', {headers: {Authorization:'Bearer '+sessionStorage.getItem('la-token')}})"
                      ".then(r=>r.json()).then(s=>s.chapter_sessions === true)")
            page.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 800,
                                                                 "deviceScaleFactor": 1, "mobile": False})
            page.js(f"document.querySelector({json.dumps(selector)}).scrollIntoView({{block:'center'}})")
            page.shot(f"chapter-settings-on-{language}", width=390)
            page.cdp.call("Page.reload")
            page.wait("!!document.querySelector('.workspace-switch')")
            open_settings()
            assert page.js(f"document.querySelector({json.dumps(selector)}).getAttribute('aria-checked')") == "true"
            page.click(selector)
            page.wait("fetch('/api/settings', {headers: {Authorization:'Bearer '+sessionStorage.getItem('la-token')}})"
                      ".then(r=>r.json()).then(s=>s.chapter_sessions === false)")
