"""Chat history privacy setting in the shipped English and Chinese UI."""

from contextlib import closing
import json

import pytest
from test_workspace_ui import BROWSER, browser_page, ui_server

from familiar.store import Store

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_chat_history_setting_and_explanation_persist(registry, tmp_path, language):
    registry.save()
    en = language == "en"
    label = "Chat can search previous Chat conversations" if en else "Chat 可以搜索以前的 Chat 对话"
    detail = ("Chat history is more private than project tasks. When enabled, the model searches it when needed."
              if en else "闲聊的历史比项目任务更私人，打开后模型在需要时会自己查。")
    selector = f'.settings-dialog [role="switch"][aria-label="{label}"]'
    with closing(Store()) as store:
        store.save_settings({"language": language, "theme": "light"})
        with ui_server(tmp_path) as url, browser_page(url) as page:
            def open_settings():
                page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
                page.wait(f"!!document.querySelector({json.dumps(selector)})")
                page.js(f"document.querySelector({json.dumps(selector)}).scrollIntoView({{block:'center'}})")

            open_settings()
            assert page.js(f"document.querySelector({json.dumps(selector)}).getAttribute('aria-checked')") == "false"
            assert detail in page.js(f"document.querySelector({json.dumps(selector)}).closest('.setting-row').innerText")
            page.click(selector)
            page.wait(f"document.querySelector({json.dumps(selector)}).getAttribute('aria-checked') === 'true'")
            page.wait("fetch('/api/settings', {headers: {Authorization:'Bearer '+sessionStorage.getItem('la-token')}})"
                      ".then(r=>r.json()).then(s=>s.chat_history_search === true)")
            page.shot(f"search-history-settings-{language}")
            page.cdp.call("Page.reload")
            page.wait("!!document.querySelector('.workspace-switch')")
            open_settings()
            assert page.js(f"document.querySelector({json.dumps(selector)}).getAttribute('aria-checked')") == "true"
            page.click(selector)
            page.wait("fetch('/api/settings', {headers: {Authorization:'Bearer '+sessionStorage.getItem('la-token')}})"
                      ".then(r=>r.json()).then(s=>s.chat_history_search === false)")
