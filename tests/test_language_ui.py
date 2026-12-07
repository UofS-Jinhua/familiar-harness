"""The Chinese interface has no English left in what it shows (docs/ui-plan.md U1), and the English one keeps its
words: the home page, a new session, a replayed task with thinking, a tool call and a review, the settings and an
empty chat, against a real server and Chromium (offline)."""

import json

import pytest

from familiar.store import Store
from test_workspace_ui import BROWSER, browser_page, ui_server

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")

# Each was English in the Chinese interface before U1; each shows on one of the pages visited below.
WORDS = [
    "New session", "works directly in this folder", "Initialize Git", "8.2K window", "effort on", "sees images",
    "Step 1", "Thought", "Answer · recorded checks pass", "reviewed the change and found no problems", "hands off at",
    "Holiday regions", "Manage regions", "Explain how a heat pump works",
    "How many tool calls one task may make", "Top of the chat",
    "Working on branch la/replayed · changes are committed to it",
    "2 runs in this chain, $0.50 in all",
]

# Everything a reader meets: the text on the page and what its controls say on hover or to a screen reader.
SEEN = """(() => [document.body.innerText,
    ...[...document.querySelectorAll('[title], [aria-label], [placeholder]')].flatMap(e =>
        [e.getAttribute('title'), e.getAttribute('aria-label'), e.getAttribute('placeholder')])
].filter(Boolean).join('\\n'))()"""


def replayed(store, project):
    chat = store.new_chat(project, "Replayed")
    earlier = store.add_task(chat, "Replayed question", "test", project)
    store.finish_task(earlier, success=False, result="", reason="max_steps", cost=0.25)
    task = store.add_task(chat, "Replayed question", "test", project, continues=earlier)
    store.record_event(task, {"type": "task_record", "task_id": task, "chat_id": chat, "continues": earlier,
                              "work_place": {"kind": "branch", "where": "la/replayed", "commits": "chat-branch"}})
    events = [
        {"type": "task_start", "model": "test", "provider": "scripted", "local": True, "context_limit": 8192,
         "thinking": True, "vision": True, "mode": "code"},
        {"type": "step_start", "step": 1},
        {"type": "assistant", "text": "", "reasoning": "Weighing the options."},
        {"type": "tool_call", "id": "c1", "name": "Glob", "args": {"pattern": "*.py"}},
        {"type": "tool_result", "id": "c1", "name": "Glob", "output": "a.py", "is_error": False, "elapsed": 0.1},
        {"type": "usage", "step": 1, "context_tokens": 2000, "context_limit": 8192, "handoff_at": 6000,
         "prompt_tokens": 1900, "completion_tokens": 100, "total_tokens": 2000, "cost": 0},
        {"type": "review", "model": "rev", "clean": True, "round": 1},
        {"type": "finish", "success": True, "summary": "All done.", "reason": "finished", "steps": 1,
         "total_tokens": 2000, "elapsed": 4.0, "cost": 0, "verdict": "verified"},
    ]
    # Enough steps that the chat scrolls and shows its scroll buttons.
    for _ in range(6):
        for event in events:
            store.record_event(task, event)
    store.finish_task(task, success=True, result="All done.", reason="finished", cost=0.25)


@pytest.mark.parametrize("language", ["zh-Hans", "en"])
def test_interface_language(registry, project, tmp_path, language):
    registry.save()
    store = Store()
    replayed(store, project)
    store.open_folder(project)
    store.save_settings({"workspace_area": "projects", "language": language, "devices_visible": False})
    store.close()
    seen = []
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 600, "deviceScaleFactor": 1,
                                                            "mobile": False})
        page.wait(f"document.documentElement.lang === {json.dumps(language)}")
        page.wait("!!document.querySelector('.home-hero') && !!document.querySelector('.sidebar .new-chat-top')")
        seen.append(page.js(SEEN))
        page.click(".sidebar .new-chat-top")  # a new session in the project
        page.wait("!!document.querySelector('.chat-header .crumb')")
        seen.append(page.js(SEEN))
        row = "[...document.querySelectorAll('.sidebar .chat-row')].find(r => r.innerText.includes('Replayed'))"
        page.wait(f"!!{row}")
        page.js(f"{row}.click()")
        page.wait("!!document.querySelector('.main .finish') && !!document.querySelector('.scroll-nav')")
        assert page.js("document.querySelectorAll('.task-work-place').length") == 1
        # The task has six finishes (as a review's fix pass leaves more than one): the total is on the last only.
        assert page.js("document.querySelectorAll('.main .finish').length") == 6
        assert page.js("document.querySelectorAll('.chain-total').length") == 1
        assert page.js("!![...document.querySelectorAll('.main .finish')].at(-1).querySelector('.chain-total')")
        seen.append(page.js(SEEN))
        page.js("window.dispatchEvent(new KeyboardEvent('keydown', { key: ',', ctrlKey: true }))")
        page.wait("!!document.querySelector('.settings-dialog')")
        seen.append(page.js(SEEN))
        page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        page.wait("!document.querySelector('.settings-dialog')")
        page.click(".workspace-switch button")  # Chat, with no chat chosen
        page.wait("!!document.querySelector('.chat-example')")
        seen.append(page.js(SEEN))
    text = "\n".join(seen).lower()
    found = [word for word in WORDS if word.lower() in text]
    if language == "en":
        assert found == WORDS
    else:
        assert found == []
        assert "在分支 la/replayed 上工作 · 有改动时提交到这个分支" in text
        assert "这条任务链共 2 次，合计 $0.50" in text
