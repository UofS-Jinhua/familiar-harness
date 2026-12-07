"""Saved editorial events and the three-way setting in the shipped bilingual UI."""

import json
from contextlib import closing

import pytest
from test_workspace_ui import BROWSER, browser_page, ui_server

from familiar.store import Store

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_chapter_review_setting_and_replay(registry, project, tmp_path, language):
    registry.save()
    en = language == "en"
    label = "Chapter review" if en else "章节编辑审查"
    selector = f'.settings-dialog [role="radiogroup"][aria-label="{label}"]'
    with closing(Store()) as store:
        store.save_settings({"language": language, "theme": "light"})
        store.open_folder(project)
        chat = store.new_chat(project, "Editorial replay")
        task = store.add_task(chat, "Write a chapter", "test", project)
        store.record_event(task, {"type": "chapter_review", "chapter": 3, "work": ".", "model": "test",
                                  "facts": {"count": 1, "findings": []},
                                  "prose": {"count": 4, "findings": []}, "cost": .001})
        store.finish_task(task, success=True, result="Done", reason="finished")
        with ui_server(tmp_path) as url, browser_page(url) as page:
            page.wait("document.querySelectorAll('.chat-row').length > 0")
            page.click(".chat-row")
            text = "review ch3: 1 fact, 4 prose" if en else "第 3 章审查：1 处事实，4 处文风"
            page.wait(f"document.querySelector('.main').innerText.includes({json.dumps(text)})")
            page.shot(f"chapter-review-replay-{language}")
            page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
            page.wait(f"!!document.querySelector({json.dumps(selector)})")
            page.js(f"document.querySelector({json.dumps(selector)}).scrollIntoView({{block:'center'}})")
            assert page.js(f"document.querySelector({json.dumps(selector)}).children[1].getAttribute('aria-checked')") == "true"
            page.shot(f"chapter-review-settings-{language}")
            page.click(selector + ' button:nth-child(3)')
            page.wait("fetch('/api/settings', {headers: {Authorization:'Bearer '+sessionStorage.getItem('la-token')}})"
                      ".then(r=>r.json()).then(s=>s.chapter_review === 'on')")
            page.cdp.call("Page.reload")
            page.wait("!!document.querySelector('.workspace-switch')")
            page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
            page.wait(f"document.querySelector({json.dumps(selector)})?.children[2].getAttribute('aria-checked') === 'true'")
            page.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 800,
                                                                 "deviceScaleFactor": 1, "mobile": False})
            page.js(f"document.querySelector({json.dumps(selector)}).scrollIntoView({{block:'center'}})")
            page.shot(f"chapter-review-narrow-{language}", width=390)
            page.click(selector + ' button:nth-child(1)')
            page.wait("fetch('/api/settings', {headers: {Authorization:'Bearer '+sessionStorage.getItem('la-token')}})"
                      ".then(r=>r.json()).then(s=>s.chapter_review === 'off')")
