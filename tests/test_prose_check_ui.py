"""Persisted prose notices in both shipped UI languages, including refresh replay."""

import json
from contextlib import closing

import pytest
from test_workspace_ui import BROWSER, browser_page, ui_server

from familiar.agent.prose_check import KINDS
from familiar.store import Store

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")


@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_prose_timeline_replay(registry, project, tmp_path, language):
    registry.save()
    with closing(Store()) as store:
        store.save_settings({"language": language, "theme": "light"})
        store.open_folder(project)
        chat = store.new_chat(project, "Prose check")
        task = store.add_task(chat, "Write chapter 3", "test", project)
        counts = dict.fromkeys(KINDS, 0)
        counts.update({"stock": 2, "cross-chapter": 1})
        store.record_event(task, {"type": "prose", "work": "book", "chapter": 3, "round": "check",
                                  "counts": counts, "reported": 3})
        store.record_event(task, {"type": "prose", "work": "book", "chapter": 3, "round": "revision",
                                  "counts": {**counts, "stock": 0}, "reported": 0})
        store.record_event(task, {"type": "prose", "work": "book", "chapter": 4, "round": "check",
                                  "counts": dict.fromkeys(KINDS, 0), "reported": 0})
        store.record_event(task, {"type": "finish", "success": True, "summary": "Done", "reason": "finished",
                                  "steps": 3, "sessions": 1, "total_tokens": 100, "elapsed": 1})
        store.finish_task(task, success=True, result="Done", reason="finished")
        with ui_server(tmp_path) as url, browser_page(url) as page:
            for replay in range(2):
                page.wait("document.querySelectorAll('.chat-row').length > 0")
                page.click(".chat-row")
                text = "prose ch3: 2 stock, 1 cross-chapter"
                page.wait(f"document.querySelector('.main').innerText.includes({json.dumps(text)})")
                main = page.js("document.querySelector('.main').innerText")
                assert "prose ch3 after revision: 1 cross-chapter" in main
                assert "prose ch4" not in main
                if replay == 0:
                    page.cdp.call("Page.reload")
            page.shot(f"prose-replay-{language}")
