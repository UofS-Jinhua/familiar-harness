"""The conversation pane in the shipped bundle (docs/ui-plan.md U2, U5, U6, U7), against a real server, a scripted
model and Chromium (offline)."""

import json
import threading
import time
from contextlib import closing

import pytest

from familiar.config import chat_dir
from familiar.store import Store
from test_workspace_ui import BROWSER, browser_page, put_settings, server_settings, ui_server, wait_setting

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")

STEPS = "document.querySelectorAll('.main .step').length"
TOGGLE = ".main .task:last-of-type .task-steps-toggle"


def stored_task(store, root, title, events, success=True, reason="finished"):
    """A finished task recorded the way the agent records one: its events, then how it ended."""
    chat = store.new_chat(root, title)
    if root == chat_dir():
        (root / chat).mkdir(parents=True, exist_ok=True)
    task = store.add_task(chat, f"{title} question", "test", root)
    for event in events:
        store.record_event(task, event)
    store.finish_task(task, success=success, result="", reason=reason)
    return chat


def worked(answer, success=True, reason="finished"):
    """One step with thinking and a tool call, then the finish."""
    return [
        {"type": "task_start", "model": "test", "context_limit": 8192, "thinking": True, "mode": "chat"},
        {"type": "step_start", "step": 1},
        {"type": "assistant", "text": "", "reasoning": "Thinking it over carefully."},
        {"type": "tool_call", "id": "c1", "name": "Glob", "args": {"pattern": "*.md"}},
        {"type": "tool_result", "id": "c1", "name": "Glob", "output": "notes.md", "is_error": False, "elapsed": 0.1},
        {"type": "finish", "success": success, "summary": answer, "reason": reason, "steps": 1, "total_tokens": 64,
         "elapsed": 3.0, "cost": 0},
    ]


def test_chat_folds_steps_examples_fill_the_box_and_projects_stay_open(registry, llm, project, tmp_path):
    registry.save()
    store = Store()
    stored_task(store, chat_dir(), "Folded", worked("Folded answer"))
    stored_task(store, chat_dir(), "Broken", worked("Gave up", success=False, reason="max_steps"), success=False,
                reason="max_steps")
    stored_task(store, project, "Project", worked("Project answer"))
    store.open_folder(project)
    store.save_settings({"workspace_area": "chat", "theme": "dark", "language": "en"})
    store.close()
    # The task run from the page: it asks first (and runs meanwhile), then writes a piece and answers.
    llm.add_tool_calls([("AskUser", {"question": "Which continent first?", "options": ["Asia", "Africa"]})])
    llm.add_tool_calls([("Write", {"file_path": "notes.md", "content": "# Notes\n\nAsia is the largest."})])
    llm.add_text("Here are the **populations**.", reasoning="Let me lay this out.")
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1,
                                                            "mobile": False})
        page.workspace("Chat")
        page.click(".new-chat-top")
        page.wait("!!document.querySelector('.chat-example')")

        # U6: an example goes into the box, as a draft; nothing starts.
        first = page.js("document.querySelector('.chat-example').innerText.trim()")
        page.click(".chat-example")
        page.wait(f"document.querySelector('.composer textarea').value === {json.dumps(first)}")
        page.wait("document.activeElement === document.querySelector('.composer textarea')")
        time.sleep(0.3)
        assert page.js("!document.querySelector('.main .task')")

        # U2: the box's buttons are one row under the text, attach on the left, run on the right.
        assert page.js("""(() => {
            const text = document.querySelector('.composer textarea').getBoundingClientRect();
            const [attach, run] = [...document.querySelectorAll('.composer-actions button')].map(b => b.getBoundingClientRect());
            return attach.top >= text.bottom && run.top >= text.bottom && attach.right < run.left
                && Math.abs(attach.top - run.top) < 2 || JSON.stringify([text, attach, run]);
        })()""") is True

        # U7, running: the folded task says what it is doing; a question waiting opens it.
        page.click(".composer-actions button.primary")
        page.wait("!!document.querySelector('.modal.question')")
        page.wait(f"document.querySelector('{TOGGLE}.live')?.innerText.length > 0")
        page.js("[...document.querySelectorAll('.modal.question button')].find(b => b.innerText === 'Asia').click()")

        # Finished: the message, what it made and a Markdown bubble, with details available on demand.
        page.wait("document.querySelector('.main .bubble.assistant strong')?.innerText === 'populations'"
                  " && !!document.querySelector('.main .assistant-row .copy-button')")
        page.wait(f"{STEPS} === 0")
        assert page.js("!document.querySelector('.main .finish-title')")
        assert page.js("document.querySelector('.main .assistant-row .copy-button').title") == "Copy reply (Markdown)"
        assert page.js("!document.querySelector('.main .thinking') && !document.querySelector('.main .task-meta')")
        assert page.js("document.querySelector('.main .task:last-of-type .document-card')?.innerText.includes('Asia is the largest')")
        assert page.js(f"document.querySelector('{TOGGLE}').getAttribute('aria-expanded')") == "false"
        assert page.js(f"/^3 steps · /.test(document.querySelector('{TOGGLE}').innerText.trim())")
        page.shot("chat-folded", width=1440, theme="dark")
        page.click(TOGGLE)
        page.wait(f"{STEPS} === 3 && !!document.querySelector('.main .thinking')")
        assert page.js("document.querySelectorAll('.main .bubble.assistant').length === 1"
                       " && !document.querySelector('.main .finish-title')"
                       " && ![...document.querySelectorAll('.main .step .assistant-text')]"
                       ".some(reply => reply.innerText.includes('Here are the populations.'))")
        page.click(TOGGLE)
        page.wait(f"{STEPS} === 0")
        page.shot("chat-folded-narrow", width=800, theme="light")

        # A stored chat answer folds the same way; a task that did not finish opens by itself.
        page.js("[...document.querySelectorAll('.chat-row')].find(r => r.innerText.includes('Folded')).click()")
        page.wait("document.querySelector('.main .bubble.assistant')?.innerText === 'Folded answer'")
        assert page.js(STEPS) == 0
        page.js("[...document.querySelectorAll('.chat-row')].find(r => r.innerText.includes('Broken')).click()")
        page.wait("document.querySelector('.main .finish.failed')?.innerText.includes('Gave up')")
        page.wait(f"{STEPS} === 1 && document.querySelector('{TOGGLE}').getAttribute('aria-expanded') === 'true'")

        # A project session shows its steps as before: nothing folded, no toggle.
        page.workspace("Projects")
        page.js("[...document.querySelectorAll('.chat-row[role=treeitem]')].find(r => r.innerText.includes('Project')).click()")
        page.wait("document.querySelector('.main .finish.ok')?.innerText.includes('Project answer')")
        assert page.js("document.querySelector('.main .finish-title').innerText.trim()") == "Answer"
        assert page.js(f"{STEPS} === 1 && !!document.querySelector('.main .thinking') && !document.querySelector('.task-steps-toggle')"
                       " && !document.querySelector('.task.compact')")


def test_conversation_keeps_its_width_beside_the_editor(registry, project, tmp_path):
    registry.save()
    store = Store()
    store.open_folder(project)
    store.save_settings({"workspace_area": "projects", "editor_width": 3000, "language": "zh-Hans"})
    store.close()
    with ui_server(tmp_path) as url, browser_page(url) as page:
        for width in (1440, 1280):
            page.cdp.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": 900, "deviceScaleFactor": 1,
                                                                "mobile": False})
            page.click(f'[aria-label="在 {project.name} 中新建会话"]')
            page.wait("!!document.querySelector('.composer textarea')")
            if not page.js("!!document.querySelector('.editor-part')"):
                page.click("[aria-label=切换编辑器]")
            page.wait("!!document.querySelector('.editor-part')")
            page.js("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            # Even with the editor asked to take the whole window, the conversation keeps 420px (U2), and the empty
            # box shows its hint without a scroll bar.
            sizes = page.js("""(() => {
                const box = document.querySelector('.composer textarea');
                return { main: document.querySelector('.main').getBoundingClientRect().width,
                         fits: box.scrollHeight <= box.clientHeight + 1, page: document.documentElement.scrollWidth };
            })()""")
            assert sizes["main"] >= 419.5 and sizes["fits"] and sizes["page"] <= width, (width, sizes)
        # A narrow window gives way rather than scrolling sideways.
        page.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 800, "height": 600, "deviceScaleFactor": 1,
                                                            "mobile": False})
        page.js("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        assert page.js("document.documentElement.scrollWidth <= innerWidth && document.querySelector('.main').getBoundingClientRect().right <= innerWidth + 1")


def test_folder_picker_takes_a_typed_path_and_offers_recent_projects(registry, project, tmp_path):
    registry.save()
    (project / "alpha").mkdir()
    (project / "beta").mkdir()
    store = Store()
    store.open_folder(project)
    store.save_settings({"workspace_area": "projects", "language": "en"})
    store.close()
    with ui_server(tmp_path) as url, browser_page(url) as page:
        # Once the project is open (opening it closes any folder picker), ask for another folder from the side bar.
        page.wait("!!document.querySelector('.sidebar .new-chat-top')")
        page.click('.sidebar [title="Open Folder…"]')
        page.wait("!!document.querySelector('.folder-picker')")
        # The project is offered among the recent ones. The recent list comes from a request of its own, which may
        # answer after the folder's listing: measured, a full run read it while it was still empty.
        page.wait("document.querySelectorAll('.folder-picker .entries .folder-entry').length > 0")
        page.wait("document.querySelectorAll('.recent-entry').length > 0")
        assert page.js("[...document.querySelectorAll('.recent-entry')].map(b => b.title)") == [str(project)]

        def go(path):
            page.js(f"""(() => {{
                const input = document.querySelector('.folder-picker input.current-path');
                Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, {json.dumps(path)});
                input.dispatchEvent(new Event('input', {{ bubbles: true }}));
                input.form.requestSubmit();
            }})()""")

        go(str(project))
        page.wait("[...document.querySelectorAll('.folder-picker .entries .folder-entry')].map(b => b.innerText.trim()).join() === 'alpha,beta'")
        missing = str(project / "no-such-folder")
        go(missing)
        page.wait("!!document.querySelector('.folder-picker [role=alert]')")
        assert page.js("!!document.querySelector('.folder-picker')")
        # (The refused request is the point here, not a fault of the page.)
        page.cdp.events[:] = [e for e in page.cdp.events if "no-such-folder" not in json.dumps(e)]
        # The list stays where it was; Escape closes the picker.
        assert page.js("document.querySelectorAll('.folder-picker .entries .folder-entry').length") == 2
        page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        page.wait("!document.querySelector('.folder-picker')")


def test_a_new_session_opened_while_a_task_runs_does_not_talk_to_that_task(llm, registry, project, tmp_path):
    """The blank page of a new session is not where the running task is: its box waits for the task instead of
    sending what is typed there to it as an interjection (a steer that reached a finishing task was lost)."""
    registry.save()
    with closing(Store()) as store:
        store.open_folder(project)
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": "en"})
    answer = threading.Event()
    llm.add_tool_calls([("finish", {"success": True, "summary": "Slow task done"})], hold=answer)
    llm.add_text("Slow session")
    box = "document.querySelector('.composer textarea')"
    try:
        with ui_server(tmp_path) as url, browser_page(url) as page:
            page.click(".sidebar .new-chat-top")
            page.wait(f"!!{box} && !{box}.disabled")
            page.js(f"{box}.focus()")
            page.cdp.call("Input.insertText", {"text": "a slow task"})
            page.click(".composer-actions button.primary")
            page.wait("!!document.querySelector('.composer-actions button.danger')")  # running, in its own chat

            page.click(".sidebar .new-chat-top")
            page.wait(f"{box}.disabled && {box}.placeholder.startsWith('Another task is running')")
            assert page.js("!document.querySelector('.composer-actions button.danger')")

            answer.set()
            page.wait(f"!{box}.disabled")
    finally:
        answer.set()
