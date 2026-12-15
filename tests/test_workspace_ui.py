"""Workspace navigation in the shipped UI, against a real server and Chromium (offline)."""

import base64
from contextlib import closing, contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlsplit

import httpx
import pytest
from PIL import Image
from websockets.sync.client import connect

from familiar import processes
from familiar.config import chat_dir
from familiar.procutil import kill_tree, new_group
from familiar.server.desktop import free_port
from familiar.store import Store
from familiar.tools.browser import _Cdp, _shut_down, _sockets, find_browser, problems_from

BROWSER = find_browser()
pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
# Chromium refuses HTTP on these ports, even when bind(host, 0) gives one to a local test server.
# https://raw.githubusercontent.com/chromium/chromium/main/net/base/port_util.cc (kRestrictedPorts)
RESTRICTED_PORTS = {
    0, 1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79, 87, 95,
    101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123, 135, 137, 139, 143, 161, 179,
    389, 427, 465, 512, 513, 514, 515, 526, 530, 531, 532, 540, 548, 554, 556, 563, 587, 601,
    636, 989, 990, 993, 995, 1719, 1720, 1723, 2049, 3659, 4045, 5060, 5061, 6000, 6566,
    6665, 6666, 6667, 6668, 6669, 6697, 10080,
}


class Page:
    def __init__(self, cdp):
        self.cdp = cdp

    def js(self, expression):
        result = self.cdp.call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                     "awaitPromise": True})
        assert "exceptionDetails" not in result, result
        return result.get("result", {}).get("value")

    def wait(self, expression):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.js(expression):
                return
            time.sleep(0.05)
        raise AssertionError(f"UI did not reach {expression}: {self.js('document.body.innerText')}")

    def click(self, selector):
        self.wait(f"!!document.querySelector({json.dumps(selector)})")
        self.js(f"document.querySelector({json.dumps(selector)}).click()")

    def workspace(self, name):
        self.click(f'.workspace-switch button[title^="{name}:"]')
        self.wait(f"document.querySelector('.workspace-switch .selected')?.innerText === {json.dumps(name)}")

    def shot(self, name, width=1280, theme="light", settle=0.0):
        self.cdp.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": 800,
                                                            "deviceScaleFactor": 1, "mobile": False})
        self.js(f"document.documentElement.dataset.theme = {json.dumps(theme)}")
        self.js("document.fonts.ready")
        # Let responsive layout and the next paint finish before measuring and taking the shot.
        self.js("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        time.sleep(settle)  # e.g. the home wallpaper, redrawn a moment after a resize
        assert self.js("document.querySelector('.main').getBoundingClientRect().right <= innerWidth + 1")
        assert self.js("[...document.querySelectorAll('.workspace-switch button')].every(b => "
                       "b.scrollWidth <= b.clientWidth + 1)")
        root = os.environ.get("FAMILIAR_UI_SCREENSHOTS")
        if root:
            path = Path(root)
            path.mkdir(parents=True, exist_ok=True)
            data = self.cdp.call("Page.captureScreenshot", {"format": "png"})["data"]
            (path / f"{name}-{theme}-{width}.png").write_bytes(base64.b64decode(data))


@contextmanager
def browser_page(url):
    profile = Path(tempfile.mkdtemp(prefix="fam-workspace-browser-"))
    args = [BROWSER, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
            "--disable-background-networking", "--disable-component-update", "about:blank"]
    if sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() == 0:
        args.insert(1, "--no-sandbox")
    process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **new_group())
    sockets = []
    try:
        sockets = _sockets(profile, process)
        with connect(sockets[0], max_size=None) as socket:
            cdp = _Cdp(socket)
            for domain in ("Page", "Runtime", "Network"):
                cdp.call(f"{domain}.enable")
            cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 800,
                                                            "deviceScaleFactor": 1, "mobile": False})
            cdp.call("Page.navigate", {"url": url})
            page = Page(cdp)
            page.wait("!!document.querySelector('.workspace-switch')")
            yield page
            assert problems_from(cdp.events) == []
    finally:
        _shut_down(process, profile, sockets[1] if sockets else "")


@contextmanager
def ui_server(root):
    log = root / f"ui-{time.time_ns()}.log"
    port = free_port("127.0.0.1")
    while port in RESTRICTED_PORTS:
        port = free_port("127.0.0.1")
    with log.open("w", encoding="utf-8") as output:
        process = subprocess.Popen([sys.executable, "-c", "from familiar.cli.main import main; main()", "ui", "--browser", "--no-open",
                                    "--port", str(port)], stdout=output, stderr=output, **new_group())
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                text = log.read_text(encoding="utf-8")
                found = re.search(r"Familiar UI: (http://\S+)", text)
                if found:
                    yield found.group(1)
                    return
                assert process.poll() is None, text
                time.sleep(0.05)
            raise AssertionError("fam ui failed to start: " + log.read_text(encoding="utf-8"))
        finally:
            kill_tree(process)


@pytest.fixture
def history(registry, project):
    registry.save()
    store = Store()
    for root, prefix, count in [(project, "Project history", 7), (chat_dir(), "Chat history", 2)]:
        for index in range(count):
            chat = store.new_chat(root, f"{prefix} {index}")
            if root == chat_dir():
                (root / chat).mkdir()
            task = store.add_task(chat, f"{prefix} question {index}", "test", root)
            store.record_event(task, {"type": "finish", "success": True, "summary": f"{prefix} answer {index}",
                                      "steps": 1, "total_tokens": 64, "elapsed": 0.5, "cost": 0})
            store.finish_task(task, success=True, result=f"{prefix} answer {index}", reason="done")
    store.open_folder(project)
    store.save_settings({"theme": "light"})
    yield store
    store.close()


def test_workspace_roundtrip_history_and_restart(history, project, tmp_path):
    before = [(c.id, c.work_dir, c.title, c.task_count) for c in history.list_chats(limit=100)]
    with ui_server(tmp_path) as url:
        with browser_page(url) as page:
            page.wait("document.querySelector('.view-title h2')?.innerText === 'PROJECTS'")
            # Chat and Projects are the activity bar's top icons, not a segment at the top of the side bar.
            assert page.js("document.querySelectorAll('.activity-bar .workspace-switch .activity').length") == 2
            assert page.js("!document.querySelector('.sidebar .workspace-switch')")
            page.wait("document.querySelectorAll('.chat-row[role=treeitem]').length === 5")
            page.click(".more-chats")
            page.wait("document.querySelectorAll('.chat-row[role=treeitem]').length === 7")
            page.click(".chat-row[role=treeitem]")
            page.wait("document.querySelector('.main').innerText.includes('Project history answer')")
            page.click(".composer textarea")
            page.js("document.querySelector('.composer textarea').focus()")
            page.cdp.call("Input.insertText", {"text": "Unsent project draft"})
            page.wait("document.querySelector('.composer textarea').value === 'Unsent project draft'")
            attachment = tmp_path / "draft.txt"
            attachment.write_text("Draft attachment", encoding="utf-8")
            document = page.cdp.call("DOM.getDocument")["root"]["nodeId"]
            node = page.cdp.call("DOM.querySelector", {"nodeId": document, "selector": '.composer input[type="file"]'})["nodeId"]
            page.cdp.call("DOM.setFileInputFiles", {"nodeId": node, "files": [str(attachment)]})
            page.wait("!!document.querySelector('.pending-attachments .doc-name')")
            for theme in ("light", "dark"):
                page.shot("projects", theme=theme)
                page.shot("projects", width=390, theme=theme)
            page.workspace("Chat")
            page.wait("document.querySelectorAll('.chat-row[role=listitem]').length === 2")
            page.click(".chat-row[role=listitem]")
            page.wait("document.querySelector('.main').innerText.includes('Chat history answer')")
            assert page.js("document.querySelector('.composer textarea').value") == ""
            assert not page.js("document.querySelector('.pending-attachments')")
            page.click(".composer textarea")
            page.js("document.querySelector('.composer textarea').focus()")
            page.cdp.call("Input.insertText", {"text": "Unsent Chat draft"})
            page.wait("document.querySelector('.composer textarea').value === 'Unsent Chat draft'")
            assert not page.js("document.querySelector('.main').innerText.includes('Project history answer')")
            for theme in ("light", "dark"):
                page.shot("chat", theme=theme)
                page.shot("chat", width=390, theme=theme)
            page.workspace("Projects")
            page.wait("document.querySelector('.main').innerText.includes('Project history answer')")
            assert page.js("document.querySelector('.composer textarea').value") == "Unsent project draft"
            assert page.js("document.querySelector('.pending-attachments .doc-name').innerText") == "draft.txt"
            page.workspace("Chat")
            page.wait("document.querySelector('.main').innerText.includes('Chat history answer')")
            assert page.js("document.querySelector('.composer textarea').value") == "Unsent Chat draft"
            page.click('.activity[title^="Explorer"]')
            page.workspace("Projects")
            page.wait("document.querySelector('.view-title h2')?.innerText === 'PROJECTS'")
            page.workspace("Chat")
            # A fresh profile and a restarted server must read the server's selection, not localStorage.
            token = urlsplit(url).fragment.removeprefix("token=")
            settings_url = url.split("/#")[0] + "/api/settings"
            with httpx.Client(headers={"Authorization": f"Bearer {token}"}) as client:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if client.get(settings_url).json().get("workspace_area") == "chat":
                        break
                    time.sleep(0.05)
                assert client.get(settings_url).json()["workspace_area"] == "chat"
    with ui_server(tmp_path) as url:
        with browser_page(url) as page:
            page.wait("document.querySelector('.workspace-switch .selected')?.innerText === 'Chat'")
            page.wait("document.querySelectorAll('.chat-row[role=listitem]').length === 2")
            page.workspace("Projects")
            page.wait("document.querySelectorAll('.chat-row[role=treeitem]').length === 5")
        with browser_page(url + "&dir=" + quote(str(project))) as page:
            page.wait("document.querySelector('.workspace-switch .selected')?.innerText === 'Projects'")
        with browser_page(url) as page:
            page.wait("document.querySelector('.workspace-switch .selected')?.innerText === 'Projects'")
    assert before == [(c.id, c.work_dir, c.title, c.task_count) for c in history.list_chats(limit=100)]


def test_switch_with_no_project_and_legacy_chat_setting(registry, tmp_path):
    registry.save()
    store = Store()
    store.save_settings({"sidebar_view": "chat"})
    store.close()
    with ui_server(tmp_path) as url:
        with browser_page(url) as page:
            page.wait("document.querySelector('.workspace-switch .selected')?.innerText === 'Chat'")
            page.workspace("Projects")
            page.wait("document.querySelector('.view-empty')?.innerText.includes('No projects yet')")
            assert "Open Folder" in page.js("document.querySelector('.main').innerText")
            page.workspace("Chat")
            page.wait("document.querySelector('.main').innerText.includes('What shall we talk about?')")


def test_area_icons_hide_the_side_bar_and_the_monitor_opens_from_the_title_bar(history, project, tmp_path):
    chat = history.new_chat(project, "Measured session")
    task = history.add_task(chat, "Measured question", "test", project)
    history.record_event(task, {"type": "usage", "step": 1, "model": "local-model", "local": True, "prompt_tokens": 2000,
                                "completion_tokens": 100, "total_tokens": 2100, "tokens_per_second": 42.0, "ttft": 0.8,
                                "context_tokens": 2100, "context_limit": 8000, "handoff_at": 6000})
    history.record_event(task, {"type": "finish", "success": True, "summary": "Measured answer", "steps": 1,
                                "total_tokens": 2100, "elapsed": 0.5, "cost": 0})
    history.finish_task(task, success=True, result="Measured answer", reason="done")
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.wait("document.querySelector('.view-title h2')?.innerText === 'PROJECTS'")
        # The monitor left the side bar: no activity icon for it.
        assert page.js("!document.querySelector('.activity[title^=\"Monitor\"]')")

        # The window opens on the home page: a click on the area leaves it and keeps the side bar.
        page.wait("!!document.querySelector('.home-hero')")
        page.click('.workspace-switch button[title^="Projects:"]')
        page.wait("!document.querySelector('.home-hero')")
        assert page.js("!!document.querySelector('.sidebar')")
        # A click on the area whose list is shown hides the side bar, and the server keeps that.
        page.click('.workspace-switch button[title^="Projects:"]')
        page.wait("!document.querySelector('.sidebar')")
        assert page.js("document.querySelector('.workspace-switch .selected')?.innerText") == "Projects"
        deadline = time.monotonic() + 5
        while not server_settings(url).get("sidebar_hidden"):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        page.click('.workspace-switch button[title^="Projects:"]')
        page.wait("document.querySelector('.view-title h2')?.innerText === 'PROJECTS'")
        # From a tool view it brings the list back rather than hiding.
        page.click('.activity[title^="Explorer"]')
        page.wait("!!document.querySelector('.explorer-split, .view-empty')")
        page.click('.workspace-switch button[title^="Projects:"]')
        page.wait("document.querySelector('.view-title h2')?.innerText === 'PROJECTS'")

        # The open session's last task in the capsule; its panel opens under it and Escape closes it.
        page.js("[...document.querySelectorAll('.chat-row[role=treeitem]')].find(r => r.innerText.includes('Measured session')).click()")
        page.wait("document.querySelector('.mon-capsule .mon-slot.speed')?.textContent === '42tok/s'")
        assert page.js("document.querySelector('.mon-capsule .mon-slot.context').textContent") == "26%"
        assert "0.8s" in page.js("document.querySelector('.mon-capsule').title")
        page.click(".mon-capsule")
        page.wait("document.querySelectorAll('.mon-popover [role=tab]').length === 2")
        page.wait("document.querySelector('.mon-popover').innerText.includes('2.1K')")
        box = page.js("(() => { const r = document.querySelector('.mon-popover').getBoundingClientRect(); return [r.left, r.right, r.bottom]; })()")
        assert box[0] >= 0 and box[1] <= 1280 and box[2] <= 800, box
        page.js("document.querySelectorAll('.mon-popover [role=tab]')[1].click()")
        page.wait("document.querySelector('.mon-popover [aria-checked=true]')?.innerText === '7 days'")
        page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
        page.wait("!document.querySelector('.mon-popover')")


def server_settings(url):
    token = urlsplit(url).fragment.removeprefix("token=")
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}) as client:
        return client.get(url.split("/#")[0] + "/api/settings").json()


def put_settings(url, values):
    token = urlsplit(url).fragment.removeprefix("token=")
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}) as client:
        client.put(url.split("/#")[0] + "/api/settings", json=values).raise_for_status()


# The paper scene shows one stage, drawn for the size on show (its live canvas spans it plus the margins):
# no redraw is due and nothing is fading.
SCENE_SETTLED = """(() => {
    const scene = document.querySelector('.paper-scene');
    const stages = scene?.querySelectorAll('.paper-stage') ?? [];
    const live = scene?.querySelector('canvas.paper-live');
    const r = scene?.getBoundingClientRect();
    // (Styles keep three decimals.)
    return stages.length === 1 && !!live && Math.abs(parseFloat(live.style.width) - r.width - 52) < 0.01
        && Math.abs(parseFloat(live.style.height) - r.height - 52) < 0.01;
})()"""


def wait_setting(url, key, value):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and server_settings(url).get(key) != value:
        time.sleep(0.05)
    assert server_settings(url).get(key) == value


def test_continue_shows_recorded_chain_cost_and_the_current_limit(llm, registry, project, tmp_path):
    registry.models["test"].price_input = 2500.0  # Each scripted 100-token prompt costs $0.25.
    registry.save()
    with closing(Store()) as store:
        store.open_folder(project)
        chat_id = store.new_chat(project, "Cost chain")
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": "en",
                             "max_steps": 1, "max_cost": 1})
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text("## Next\nFinish reporting what is in the folder.")
    llm.add_tool_calls([("finish", {"success": True, "summary": "All checked"})])

    with ui_server(tmp_path) as url, browser_page(url) as page:
        row = "[...document.querySelectorAll('.chat-row')].find(r => r.innerText.includes('Cost chain'))"
        page.wait(f"!!{row}")
        page.js(f"{row}.click()")
        page.click(".composer textarea")
        page.js("document.querySelector('.composer textarea').focus()")
        page.cdp.call("Input.insertText", {"text": "Check the folder"})
        page.wait("document.querySelector('.composer textarea').value === 'Check the folder'")
        page.click(".composer-actions button.primary")
        shown = "document.querySelector('.continue-cost')?.innerText"
        page.wait(f"{shown} === 'This chain has spent $0.50 · this Continue may spend $1.00'")

        for limit, label in ((0, "no limit"), (2, "$2.00")):
            page.js("[...document.querySelectorAll('.statusbar .status-item')].find(e => e.querySelector('.codicon-credit-card')).click()")
            page.wait("!!document.querySelector('.quick-box')")
            page.js("document.querySelector('.quick-box').select()")
            page.cdp.call("Input.insertText", {"text": str(limit)})
            page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter",
                                                      "windowsVirtualKeyCode": 13})
            page.wait(f"{shown} === 'This chain has spent $0.50 · this Continue may spend {label}'")
            wait_setting(url, "max_cost", limit)
        page.shot("continue-cost-before")
        page.click(".retry-row button.primary")
        page.wait("document.querySelector('.finish .chain-total')?.innerText === '2 runs in this chain, $0.75 in all'")
        page.shot("continue-cost-after")

    with closing(Store()) as store:
        first, resumed = store.tasks(chat_id)
        assert resumed.continues == first.id
        assert (first.cost, resumed.cost) == (0.5, 0.25)
        start = next(event for event in store.events(resumed.id) if event["type"] == "task_start")
        assert start["max_cost"] == 2


def test_home_page_explorer_sessions_and_general_settings(history, project, tmp_path):
    chat = history.list_chats(project, limit=1)[0]
    # What a task's command left running: a labelled process of the newest session, as Bash would leave it.
    # Tagged, so this test finds its own row even with other Familiars' processes listed (tests run side by side).
    marker = f"home-{os.getpid()}"
    script = f"import time; time.sleep(600)  # {marker}"
    leftover = subprocess.Popen([sys.executable, "-c", script],
                                env={**os.environ, **processes.labels("t-home", chat.id, str(project))},
                                **new_group())
    try:
        with ui_server(tmp_path) as url:
            with browser_page(url) as page:
                # The window opens on the home page, with the default ink sketch across its bottom.
                page.wait("!!document.querySelector('.home.scene-sketch .home-hero')")
                assert page.js("document.querySelector('.activity-bar [aria-label=Home]').getAttribute('aria-pressed')") == "true"
                page.wait("""(() => {
                    const el = document.querySelector('.home .sketch-scene');
                    if (!el) return false;
                    const s = getComputedStyle(el);
                    return (s.maskImage || s.webkitMaskImage || '').includes('home-sketch');
                })()""")
                # Its ink changes with the theme, and View hides the cards while keeping the sketch.
                ink_colors = {}
                for theme in ("light", "dark"):
                    put_settings(url, {"theme": theme})
                    page.wait(f"document.documentElement.dataset.theme === '{theme}'")
                    ink_colors[theme] = page.js("getComputedStyle(document.querySelector('.home .sketch-scene')).backgroundColor")
                assert ink_colors["light"] != ink_colors["dark"], ink_colors
                page.click(".home-hero-actions .home-chip")
                page.wait("document.querySelector('.home').classList.contains('panels-hidden') && !!document.querySelector('.home .sketch-scene')")
                page.click(".home-hero-actions .home-chip")
                page.wait("!document.querySelector('.home').classList.contains('panels-hidden')")

                # Switching to Paper-cut brings up the animated paper scene across the bottom.
                put_settings(url, {"home_scene": "paper"})
                page.wait("document.querySelectorAll('.paper-scene canvas').length >= 9")
                page.wait(SCENE_SETTLED)
                # Drawn, with nothing behind it: corners of the scene where no paper is stay transparent.
                assert page.js("""(() => {
                    const layers = [...document.querySelectorAll('.paper-scene .paper-layer:not(.paper-mist) canvas')];
                    const painted = layers.filter(c => {
                        const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                        for (let i = 3; i < d.length; i += 4 * 101) if (d[i] > 0) return true;
                        return false;
                    }).length;
                    const top = layers[layers.length - 1].getContext('2d').getImageData(0, 0, 1, 1).data[3];
                    return painted >= 6 && top === 0;
                })()""")
                # The live layer moves, and holds still when the system asks for reduced motion.
                # (Reading a canvas back can be off by one here and there, so small differences do not count.)
                page.wait(SCENE_SETTLED)
                # The page can still change size as it loads, and the scene is then drawn again: measure the live
                # canvas of the stage on show, again if that stage was replaced meanwhile.
                changed = """new Promise(resolve => {
                    const shown = () => document.querySelector('.paper-scene .paper-stage:last-child canvas.paper-live');
                    const grab = (c) => c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                    const measure = (tries) => {
                        const c = shown();
                        const first = grab(c);
                        setTimeout(() => {
                            if (shown() !== c && tries < 4) return measure(tries + 1);
                            const next = grab(c);
                            let moved = 0;
                            for (let i = 0; i < first.length; i++) if (Math.abs(first[i] - next[i]) > 8) moved++;
                            resolve(moved > 50);
                        }, 900);
                    };
                    measure(0);
                })"""
                assert page.js(changed)
                page.cdp.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
                page.wait("document.querySelector('.paper-scene').classList.contains('still')")
                page.js("new Promise(resolve => setTimeout(resolve, 300))")
                assert not page.js(changed)
                page.cdp.call("Emulation.setEmulatedMedia", {"features": []})
                page.js("new Promise(resolve => setTimeout(resolve, 200))")
                # Clicks play with it: real mouse clicks at the garden pond (its koi), the gate's lanterns and the
                # grove. Design units map onto the scene as paperScene.ts's fit() does.
                for name, (x, y), touched in [("koi", (-700, 684), "koi"), ("lanterns", (176, 390), "lanterns"),
                                              ("grove", (560, 420), "grove")]:
                    point = page.js(f"""(() => {{
                        const r = document.querySelector('.paper-scene').getBoundingClientRect();
                        const s = Math.min(r.height / 560, r.width / (r.width >= 900 ? 1500 : 820));
                        return {{ x: r.left + r.width / 2 + (150 + {x}) * s, y: r.bottom - (700 - {y}) * s }};
                    }})()""")
                    for action in ("mousePressed", "mouseReleased"):
                        page.cdp.call("Input.dispatchMouseEvent", {"type": action, **point, "button": "left", "clickCount": 1})
                    page.wait(f"document.querySelector('.paper-scene').dataset.touched === '{touched}'")
                    if name == "lanterns":
                        assert page.js("document.querySelector('.paper-scene').dataset.lanterns") == "out"
                # Nothing runs here, so no card says so (the greeting does). Where to start is in the side bar, so the
                # home page shows it only while the bar is hidden.
                assert page.js("!document.getElementById('home-running') && !document.querySelector('.home-start')")
                page.click("[aria-label='Toggle Primary Side Bar']")
                page.wait("document.querySelector('.home-start')?.innerText.includes('New session')")
                page.click("[aria-label='Toggle Primary Side Bar']")
                page.wait("!document.querySelector('.home-start')")
                recent_count = "document.querySelectorAll('#home-recent-list .home-row').length"
                recent_toggle = "[aria-controls=home-recent-list]"
                # Three before "Expand" (U9), eight after it, then "More…" for the rest (nine sessions here).
                page.wait(f"{recent_count} === 3")
                page.click(recent_toggle)
                page.wait(f"{recent_count} === 8")
                page.click("[aria-label='Toggle Primary Side Bar']")
                page.wait("!document.querySelector('.sidebar')")
                page.click("#home-recent-list .more")
                page.wait("document.querySelector('.sidebar .view-title h2')?.innerText === 'PROJECTS'")
                assert page.js("!!document.querySelector('.home')")
                page.click(recent_toggle)
                page.wait(f"{recent_count} === 3")
                # Other Familiars on this computer may have processes of their own listed too: find this one's row.
                mine = f"[...document.querySelectorAll('.home-row.process')].find(r => r.innerText.includes('{marker}'))"
                # (The list loads again every few seconds: ask in one go.)
                page.wait(f"!!{mine}?.querySelector('.home-row-title').innerText.startsWith('python')")
                for theme in ("light", "dark"):
                    # Through the server, as another window or the tray would: the wallpaper follows the setting.
                    put_settings(url, {"theme": theme})
                    page.wait(f"document.documentElement.dataset.theme === '{theme}'")
                    page.shot("home", theme=theme, settle=0.4)
                    page.click("[aria-label='Toggle Primary Side Bar']")
                    page.shot("home", width=390, theme=theme, settle=0.4)
                    page.click("[aria-label='Toggle Primary Side Bar']")
                # The process row opens the session that started it; the house icon comes back.
                page.js(f"{mine}.querySelector('.home-row-text').click()")
                page.wait("!document.querySelector('.home')")
                page.wait("document.querySelector('.main').innerText.includes('Project history answer 6')")
                page.click(".activity-bar [aria-label=Home]")
                page.wait("!!document.querySelector('.home')")
                page.click(recent_toggle)
                page.wait(f"{recent_count} === 8")
                page.js("[...document.querySelectorAll('#home-recent-list .home-row')]"
                        ".find(r => r.innerText.includes('Project history 6')).click()")
                page.wait("document.querySelector('.main').innerText.includes('Project history answer 6')")
                assert not page.js("!!document.querySelector('.home')")
                page.click(".titlebar [aria-label=Home]")
                page.wait("!!document.querySelector('.home')")
                # Stopping it from the home page asks first, then the row goes.
                page.wait(f"!!{mine}")  # the list loads again each time the home page opens
                page.js(f"{mine}.querySelector('button[aria-label^=\"Stop\"]').click()")
                page.wait("!!document.querySelector('.confirm-dialog')")
                page.js("[...document.querySelectorAll('.confirm-dialog button')].find(b => b.innerText.trim() === 'Stop').click()")
                page.wait(f"!{mine}")
                leftover.wait(timeout=15)

                # The Explorer lists the project's sessions above its files.
                page.click('.activity[title^="Explorer"]')
                page.wait("document.querySelector('.sessions-section .section-name')?.textContent === "
                          f"{json.dumps('Sessions · ' + project.name)}")
                page.wait("document.querySelectorAll('.sessions-body .chat-row[role=treeitem]').length === 5")
                assert page.js("!!document.querySelector('.explorer-split .tree')")
                page.js("[...document.querySelectorAll('.sessions-body .chat-row[role=treeitem]')]"
                        ".find(r => r.innerText.includes('Project history 3')).click()")
                page.wait("document.querySelector('.main').innerText.includes('Project history answer 3')")
                assert page.js("!!document.querySelector('.explorer-split .tree')")
                page.click(".sessions-section .section-head")
                page.wait("!document.querySelector('.sessions-body')")
                wait_setting(url, "explorer_sessions_folded", True)
                page.click(".sessions-section .section-head")
                page.wait("!!document.querySelector('.sessions-body')")
                # And the Projects tree reaches a project's files in one click.
                page.workspace("Projects")
                page.click(f'[aria-label="Show the files of {project.name}"]')
                page.wait("!!document.querySelector('.explorer-split .tree')")

                # Ctrl+, opens Settings on General; each setting there is one click and reaches the server.
                page.js("window.dispatchEvent(new KeyboardEvent('keydown', { key: ',', ctrlKey: true }))")
                page.wait("document.querySelector('.settings-tab.active')?.innerText.trim() === 'General'")
                page.js("[...document.querySelectorAll('[aria-label=\"Home wallpaper\"] button')].find(b => b.innerText === 'Still').click()")
                wait_setting(url, "home_wallpaper", "still")
                page.js("[...document.querySelectorAll('[aria-label=Mode] button')].find(b => b.innerText.trim() === 'Research').click()")
                wait_setting(url, "agent_mode", "research")
                page.click("button[role=switch][aria-label=Review]")
                wait_setting(url, "review", True)
                page.js("""(() => {
                    const input = document.querySelector('input[aria-label="Step limit"]');
                    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, '42');
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
                })()""")
                wait_setting(url, "max_steps", 42)
                assert page.js("!!document.querySelector('button[role=switch][aria-label=\"Share with my other devices\"]')")
                # Escape closes Settings with nothing clicked in it first (U4): it takes the focus when it opens.
                page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
                page.wait("!document.querySelector('.settings-dialog')")
                page.js("window.dispatchEvent(new KeyboardEvent('keydown', { key: ',', ctrlKey: true }))")
                page.wait("document.querySelector('.settings-tab.active')?.innerText.trim() === 'General'")
                # Sketch hides the paper animation setting and clears home_scene back to the default.
                page.js("[...document.querySelectorAll('[aria-label=\"Home background\"] button')].find(b => b.innerText === 'Sketch').click()")
                wait_setting(url, "home_scene", None)
                page.wait("!document.querySelector('[aria-label=\"Home wallpaper\"]')")
                # Custom instead: blank until a picture is chosen, and no animation setting to go with it.
                page.js("[...document.querySelectorAll('[aria-label=\"Home background\"] button')].find(b => b.innerText === 'Custom').click()")
                wait_setting(url, "home_scene", "custom")
                page.wait("!document.querySelector('[aria-label=\"Home wallpaper\"]')"
                          " && document.querySelector('.background-tile.on')?.innerText.trim() === 'Blank'")
                # Two pictures: each upload is shown at once and goes first; a thumbnail picks one again.
                document = page.cdp.call("DOM.getDocument")["root"]["nodeId"]
                node = page.cdp.call("DOM.querySelector", {"nodeId": document, "selector": '.settings-dialog input[type="file"]'})["nodeId"]
                for shade in (40, 200):
                    picture = tmp_path / f"background-{shade}.png"
                    Image.new("RGB", (32, 20), (shade, shade, shade)).save(picture)
                    page.cdp.call("DOM.setFileInputFiles", {"nodeId": node, "files": [str(picture)]})
                    page.wait(f"document.querySelectorAll('.background-item').length === {1 if shade == 40 else 2}")
                names = server_settings(url)["home_backgrounds"]
                assert server_settings(url)["home_background"] == names[0] and len(names) == 2
                page.click("[aria-label='Picture 2']")
                wait_setting(url, "home_background", names[1])
                page.wait("document.querySelector('[aria-label=\"Picture 1\"]').classList.contains('on')")
                page.wait("[...document.querySelectorAll('.background-thumb')].filter(t => t.style.backgroundImage.startsWith('url(\"blob:')).length === 2")
                page.click(".settings-dialog [aria-label=Close]")
                page.click(".activity-bar [aria-label=Home]")
                page.wait("document.querySelector('.home-picture')?.style.backgroundImage.startsWith('url(\"blob:')")
                # Blank keeps the pictures for later.
                page.js("window.dispatchEvent(new KeyboardEvent('keydown', { key: ',', ctrlKey: true }))")
                page.wait("!!document.querySelector('.background-picker')")
                page.click(".background-picker .background-tile:not([aria-label])")
                wait_setting(url, "home_background", None)
                assert len(server_settings(url)["home_backgrounds"]) == 2
                page.click(".settings-dialog [aria-label=Close]")
                page.wait("!!document.querySelector('.home.no-wallpaper') && !document.querySelector('.home-picture')"
                          " && !document.querySelector('.paper-scene') && !document.querySelector('.sketch-scene')")
                # The title bar's button flips the theme.
                theme = server_settings(url).get("theme")
                page.click(".titlebar [aria-label^='Switch to the']")
                wait_setting(url, "theme", "light" if theme == "dark" else "dark")
    finally:
        if leftover.poll() is None:
            kill_tree(leftover)


def test_first_render_uses_saved_language_and_theme_before_settings_request(history, tmp_path):
    history.save_settings({"language": "zh-Hans", "theme": "light", "workspace_area": "chat"})
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
            localStorage.removeItem("fam-settings");
            const fetchNormally = window.fetch.bind(window);
            let allowSettings;
            const settingsGate = new Promise(resolve => { allowSettings = resolve; });
            window.allowSettings = allowSettings;
            window.fetch = async (input, options) => {
                if (new URL(input, location.href).pathname === "/api/settings" &&
                    (!options?.method || options.method === "GET")) await settingsGate;
                return fetchNormally(input, options);
            };
            const observer = new MutationObserver(() => {
                const selected = document.querySelector(".workspace-switch");
                if (!selected) return;
                window.firstAppearance = [document.documentElement.lang, document.documentElement.dataset.theme,
                    getComputedStyle(document.body).backgroundColor, selected.textContent];
                observer.disconnect();
            });
            observer.observe(document, {childList: true, subtree: true});
        """})
        page.cdp.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "dark"}]})
        page.cdp.call("Page.reload")
        page.wait("!!window.firstAppearance")
        first = page.js("window.firstAppearance")
        assert first[:3] == ["zh-Hans", "light", "rgb(246, 241, 231)"]
        assert "聊天" in first[3]
        page.js("window.allowSettings()")

        # The system choice must also win over a prior explicit theme and follow live changes.
        history.save_settings({"theme": None})
        page.cdp.call("Page.reload")
        page.wait("!!window.firstAppearance && window.firstAppearance[1] === undefined")
        assert page.js("window.firstAppearance[2]") == "rgb(31, 31, 31)"
        page.js("window.allowSettings()")
        page.cdp.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "light"}]})
        page.wait("getComputedStyle(document.body).backgroundColor === 'rgb(246, 241, 231)'")


def test_home_almanac_and_regional_holidays(history, tmp_path):
    history.save_settings({"workspace_area": "chat", "devices_visible": False})
    with ui_server(tmp_path) as url, browser_page(url) as page:
        # Use the same local calendar date in every time zone, including the day it changes.
        page.cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
            window.calendarTestDate = [2026, 7, 3, 14];
            const BrowserDate = Date;
            window.Date = class extends BrowserDate {
                constructor(...args) { super(...(args.length ? args : window.calendarTestDate)); }
            };
        """})
        page.cdp.call("Network.setBlockedURLs", {"urls": ["https://*"]})
        page.cdp.call("Page.reload")
        page.wait("document.querySelector('.home-hero h1')?.textContent === 'Good afternoon'")
        # English: one date row (date, weekday, each region's day), no almanac, no empty column (U8).
        page.wait("document.querySelector('.home-date time')?.textContent === 'Monday, August 3, 2026'")
        assert page.js("!document.querySelector('.home-almanac') && !document.querySelector('.home-lunar')")
        assert page.js("document.querySelector('.home-date .home-holiday-list .work')?.textContent") == "Workday"
        page.click(".home-hero [aria-label=Settings]")
        page.js("[...document.querySelectorAll('[aria-label=Language] button')].find(b => b.textContent === '简体中文').click()")
        wait_setting(url, "language", "zh-Hans")
        page.wait("document.documentElement.lang === 'zh-Hans' && document.querySelector('.settings-tab.active')?.textContent.trim() === '常规'")
        assert page.js("document.querySelector('.workspace-switch .selected span').textContent === '聊天'")
        page.click(".settings-dialog [aria-label=关闭]")
        page.wait("document.querySelector('.home-date time')?.dateTime === '2026-08-03'")
        assert page.js("document.querySelector('.home-hero h1').textContent") == "午后清和"
        assert page.js("document.querySelector('.home-zodiac').textContent") == "勾陈 · 黑道日"
        assert page.js("!!document.querySelector('.home-date .home-zodiac')")
        assert page.js("document.querySelector('.home-date .home-lunar').textContent").startswith("农历")
        assert page.js("document.querySelectorAll('.home-almanac-list dd:first-of-type span').length") == 22
        assert page.js("document.querySelector('.home-holiday-list dt').textContent") == "中国大陆"
        assert page.js("document.querySelector('.home-holiday-list .work').textContent") == "工作日"

        # Managing the regions lives in Settings now; the date row only shows the result (U8).
        page.click(".home-hero [aria-label=设置]")
        page.click(".home-holiday-manage")
        picker = ".holiday-country-picker input[role=combobox]"
        page.click(".holiday-country-toggle")
        page.wait("!!document.querySelector('[role=option][data-country=JP]')")
        page.cdp.call("Input.insertText", {"text": "zzzz"})
        page.wait("document.querySelector('.holiday-country-picker [role=status]')?.textContent === '没有匹配的国家'")
        page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "windowsVirtualKeyCode": 27})
        page.wait("!!document.querySelector('.holiday-dialog[open]') && !document.querySelector('.holiday-country-list')")
        page.click(".holiday-country-toggle")
        page.click("[role=option][data-country=JP]")
        assert page.js("!document.querySelector('.holiday-region-add select')")
        for value in ("加", "can"):
            page.js(f"document.querySelector('{picker}').select()")
            page.cdp.call("Input.insertText", {"text": value})
            page.wait("!!document.querySelector('[role=option][data-country=CA]') && "
                      "!document.querySelector('[role=option][data-country=JP]')")
        page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "ArrowDown", "windowsVirtualKeyCode": 40})
        page.wait("document.querySelector('[role=option][aria-selected=true]')?.dataset.country === 'CA'")
        page.shot("home-country-combobox", width=1280)
        page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "windowsVirtualKeyCode": 13})
        page.wait("!!document.querySelector('.holiday-region-add option[value=SK]')")
        assert page.js(f"document.querySelector('{picker}').value === '加拿大'")
        page.js("""(() => {
            const field = document.querySelector('.holiday-region-add select');
            field.value = 'SK';
            field.dispatchEvent(new Event('change', { bubbles: true }));
        })()""")
        page.click(".holiday-region-add button.primary")
        wait_setting(url, "home_holiday_regions", ["CN", "CA-SK"])
        assert page.js("!document.querySelector('.holiday-region-remove').innerText.trim()")
        for province, expected in (("ON", "CA-ON"), ("SK", "CA-SK")):
            page.click(".holiday-region-row button[aria-expanded]")
            page.js(f"""(() => {{
                const field = document.querySelector('.holiday-region-edit select');
                field.value = '{province}';
                field.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }})()""")
            page.click(".holiday-region-edit button.primary")
            wait_setting(url, "home_holiday_regions", ["CN", expected])
        page.shot("home-holiday-regions", width=1280)
        page.click(".holiday-dialog .holiday-close")
        page.wait("!document.querySelector('.holiday-dialog') && !!document.querySelector('.settings-dialog')")
        page.click(".settings-dialog [aria-label=关闭]")
        page.wait("document.querySelector('.home-holiday-list .holiday')?.textContent === 'Saskatchewan Day'")
        page.cdp.call("Page.reload")
        page.wait("document.querySelector('.home-holiday-list .holiday')?.textContent === 'Saskatchewan Day'")

        for theme in ("light", "dark"):
            put_settings(url, {"theme": theme})
            page.wait(f"document.documentElement.dataset.theme === '{theme}'")
            page.shot("home-calendar-zh", width=1440, theme=theme)
            # Today sits right of the greeting, the date row on top, the almanac under it across the whole section;
            # 宜 and 忌 take two lines at most each at 1440 wide (U8's acceptance).
            assert page.js("""(() => {
                const [welcome, today, date, list] = ['.home-welcome', '.home-today', '.home-date', '.home-almanac-list']
                    .map(s => document.querySelector(s).getBoundingClientRect());
                const line = parseFloat(getComputedStyle(document.querySelector('.home-almanac-list dd')).lineHeight);
                const rows = [...document.querySelectorAll('.home-almanac-list dd')].map(d => d.getBoundingClientRect().height / line);
                return welcome.right <= today.left && welcome.top === today.top && list.top >= date.bottom
                    && rows.every(r => r < 2.5);
            })()""")
            assert page.js("""getComputedStyle(document.querySelector('.home-almanac')).fontFamily ===
                getComputedStyle(document.querySelector('.home-hero h1')).fontFamily""")
            page.click("[aria-label=切换主侧栏]")
            page.shot("home-calendar-zh", width=390, theme=theme)
            assert page.js("""[...document.querySelectorAll('.home-hero, .home-almanac-list dd, .home-holiday-list dd')]
                .every(element => element.scrollWidth <= element.clientWidth + 1)""")
            page.click("[aria-label=切换主侧栏]")

        def show_date(month, day):
            page.js(f"window.calendarTestDate = [2026, {month - 1}, {day}, 0]; window.dispatchEvent(new Event('focus'))")
            page.wait(f"document.querySelector('.home-date time')?.dateTime === '2026-{month:02d}-{day:02d}'")

        badge_color = "getComputedStyle(document.querySelector('.home-zodiac')).backgroundColor"
        black_day_color = page.js(badge_color)
        work_color = page.js("getComputedStyle(document.querySelector('.home-holiday-list .work')).backgroundColor")
        show_date(8, 19)
        assert page.js("document.querySelector('.home-date strong').textContent") == "七夕节"
        assert "黄道日" in page.js("document.querySelector('.home-zodiac').textContent")
        assert page.js(badge_color) != black_day_color
        assert "Saskatchewan Day" not in page.js("document.querySelector('.home-holiday-list').textContent")
        show_date(8, 22)
        assert page.js("document.querySelector('.home-holiday-list .rest').textContent") == "周末休息"
        assert page.js("getComputedStyle(document.querySelector('.home-holiday-list .rest')).backgroundColor") != work_color
        page.js("""(() => {
            window.calendarTestDate = [2026, 8, 24, 23, 59, 59, 750];
            window.dispatchEvent(new Event('focus'));
            setTimeout(() => { window.calendarTestDate = [2026, 8, 25, 0]; }, 100);
        })()""")
        page.wait("document.querySelector('.home-date time')?.dateTime === '2026-09-25'")
        assert page.js("document.querySelector('.home-holiday-list .holiday').textContent") == "中秋节 · 放假"
        show_date(10, 10)
        assert page.js("document.querySelector('.home-holiday-list .makeup').textContent") == "调休上班"
        page.click(".home-hero [aria-label=设置]")
        page.js("[...document.querySelectorAll('[aria-label=语言] button')].find(b => b.textContent === 'English').click()")
        wait_setting(url, "language", "en")
        page.click(".settings-dialog [aria-label=Close]")
        assert page.js("!document.querySelector('.home-almanac') && document.documentElement.lang === 'en'")
        assert page.js("!!document.querySelector('.home-today')")
        page.wait("[...document.querySelectorAll('.home-holiday-list dt')].some(e => e.textContent === 'Canada · Saskatchewan')")
        page.js("window.calendarTestDate = [2026, 7, 3, 14]; window.dispatchEvent(new Event('focus'))")
        page.wait("document.querySelector('.home-hero h1')?.textContent === 'Good afternoon'")
        page.shot("home-calendar-en", width=1440, theme="dark", settle=0.5)
        page.click(".home-hero [aria-label=Settings]")
        page.click(".home-holiday-manage")
        page.click(".holiday-region-list li:last-child .holiday-region-remove")
        wait_setting(url, "home_holiday_regions", ["CN"])
        page.click(".holiday-close")
        page.click(".settings-dialog [aria-label=Close]")
        page.wait("!document.querySelector('.settings-dialog')")
        page.click("[aria-label='Toggle Primary Side Bar']")
        page.wait("!document.querySelector('.sidebar')")
        page.click("[aria-controls=home-recent-list]")
        page.click("#home-recent-list .more")
        page.wait("document.querySelector('.sidebar .view-title h2')?.innerText === 'CHAT'")


def test_scene_follows_the_side_bar_and_sits_behind_empty_pages(history, project, tmp_path):
    with ui_server(tmp_path) as url:
        with browser_page(url) as page:
            # Default Sketch scene also sits behind empty session and Chat pages, and vanishes once a session has tasks.
            page.wait("!!document.querySelector('.home.scene-sketch .sketch-scene')")
            page.workspace("Projects")
            page.click(f'[aria-label="New session in {project.name}"]')
            page.wait("!!document.querySelector('.transcript-frame.with-backdrop .sketch-scene')")
            page.wait("[...document.querySelectorAll('.chat-row[role=treeitem]')].some(r => r.innerText.includes('Project history 4'))")
            page.js("[...document.querySelectorAll('.chat-row[role=treeitem]')]"
                    ".find(r => r.innerText.includes('Project history 4')).click()")
            page.wait("document.querySelector('.main').innerText.includes('Project history answer 4')")
            assert not page.js("!!document.querySelector('.sketch-scene') || !!document.querySelector('.paper-scene')")
            page.workspace("Chat")
            page.wait("!!document.querySelector('.transcript-frame.with-backdrop .sketch-scene')")
            page.click(".activity-bar [aria-label=Home]")
            page.wait("!!document.querySelector('.home.scene-sketch')")

            # The stored settings have arrived (the theme and Paper-cut scene with them, drawn again for it).
            put_settings(url, {"theme": "light", "home_scene": "paper"})
            page.wait("document.documentElement.dataset.theme === 'light'")
            page.wait("document.querySelectorAll('.home .paper-stage canvas').length >= 9")
            page.wait(SCENE_SETTLED)
            page.js("new Promise(resolve => setTimeout(resolve, 300))")
            page.wait(SCENE_SETTLED)
            # Closing the side bar widens the page. In every frame after that, the scene on top stays where the new
            # size puts it (paperScene.ts's fit()): first the scene on show, stretched to it, then the one drawn
            # for it, fading in. Two points of the scene are checked, against what each stage was drawn for (its
            # live canvas spans that size plus the margins) and the transform it has now.
            follows = page.js("""new Promise(resolve => {
                const scene = document.querySelector('.paper-scene');
                const fit = (w, h) => {
                    const s = Math.min(h / 610, w / (w >= 900 ? 1500 : 820));
                    return { s, ox: w / 2 + 150 * s, oy: h - 700 * s };
                };
                const before = scene.getBoundingClientRect().width;
                let seen = before, changed = 0, checked = 0, stretched = 0, worst = 0;
                const look = (now) => {
                    const r = scene.getBoundingClientRect();
                    if (r.width !== before && !changed) changed = now;
                    // Size observers run after this callback: check a size once the scene has had a frame with it.
                    if (r.width === seen) {
                        const top = scene.lastElementChild;
                        const live = top.querySelector('canvas.paper-live');
                        const drawn = fit(parseFloat(live.style.width) - 52, parseFloat(live.style.height) - 52);
                        const t = getComputedStyle(top).transform;
                        if (t !== 'none') stretched++;
                        const m = new DOMMatrix(t === 'none' ? undefined : t);
                        const want = fit(r.width, r.height);
                        for (const [x, y] of [[-800, 600], [500, 650]]) {
                            const p = m.transformPoint(new DOMPoint(drawn.ox + x * drawn.s, drawn.oy + y * drawn.s));
                            worst = Math.max(worst, Math.abs(p.x - want.ox - x * want.s), Math.abs(p.y - want.oy - y * want.s));
                        }
                        checked++;
                    }
                    seen = r.width;
                    if (changed && now - changed > 900) return resolve({ checked, stretched, worst });
                    requestAnimationFrame(look);
                };
                requestAnimationFrame(look);
                setTimeout(() => resolve({ timeout: true, checked, worst, sidebar: !!document.querySelector('.sidebar') }), 10000);
                document.querySelector("[aria-label='Toggle Primary Side Bar']").click();
            })""")
            assert not follows.get("timeout") and follows["checked"] >= 5 and follows["stretched"] >= 1, follows
            assert follows["worst"] < 1.5, follows
            page.wait("document.querySelectorAll('.paper-scene .paper-stage').length === 1"
                      " && document.querySelector('.paper-scene .paper-stage').style.transform === ''")

            def side_bar(open):
                # Each click is saved on the server: wait for that before the next one.
                page.click("[aria-label='Toggle Primary Side Bar']")
                page.wait("!!document.querySelector('.sidebar')" if open else "!document.querySelector('.sidebar')")
                deadline = time.monotonic() + 5
                while bool(server_settings(url).get("sidebar_hidden")) == open:
                    assert time.monotonic() < deadline
                    time.sleep(0.05)

            deadline = time.monotonic() + 5
            while not server_settings(url).get("sidebar_hidden"):
                assert time.monotonic() < deadline
                time.sleep(0.05)

            side_bar(True)

            # A new session in a project: the scene below the hints, which stay above it and readable.
            def below_the_hints():
                measure = """(() => {
                    const frame = document.querySelector('.transcript-frame.with-backdrop');
                    const scene = frame?.querySelector('.paper-scene');
                    const hints = frame?.querySelector('.welcome');
                    const clouds = scene?.querySelector('.paper-stage:last-child .paper-mist canvas');
                    if (!clouds || scene.querySelectorAll('canvas').length < 9) return null;
                    const s = scene.getBoundingClientRect(), h = hints.getBoundingClientRect();
                    const pixels = clouds.getContext('2d').getImageData(0, 0, clouds.width, clouds.height).data;
                    const first = pixels.findIndex((value, index) => index % 4 === 3 && value > 48);
                    const c = clouds.getBoundingClientRect();
                    const cloudTop = c.top + Math.floor(first / (clouds.width * 4)) * c.height / clouds.height;
                    const under = document.elementFromPoint(s.left + s.width / 2, s.bottom - 10);
                    return { hints: h.bottom, scene: s.top, cloudTop, hasClouds: first >= 0,
                             mask: getComputedStyle(scene.parentElement).maskImage, through: !!under?.closest('.paper-scene') };
                })()"""
                deadline = time.monotonic() + 15
                while True:
                    m = page.js(measure)
                    if (m and m["hasClouds"] and m["cloudTop"] > m["scene"] and m["hints"] <= m["cloudTop"]
                            and "to right" in m["mask"] and "to bottom" not in m["mask"] and m["through"]):
                        return
                    assert time.monotonic() < deadline, m
                    time.sleep(0.05)
            page.workspace("Projects")
            page.click(f'[aria-label="New session in {project.name}"]')
            page.wait("document.querySelector('.main').innerText.includes('What should the agent do?')")
            page.wait("!document.querySelector('.home')")
            below_the_hints()
            for theme in ("light", "dark"):
                put_settings(url, {"theme": theme})
                page.wait(f"document.documentElement.dataset.theme === '{theme}'")
                page.shot("new-session", theme=theme, settle=0.8)
                below_the_hints()
                side_bar(False)
                page.shot("new-session", width=390, theme=theme, settle=0.8)
                below_the_hints()
                side_bar(True)
            # A session with tasks has no scene behind it.
            page.js("[...document.querySelectorAll('.chat-row[role=treeitem]')]"
                    ".find(r => r.innerText.includes('Project history 4')).click()")
            page.wait("document.querySelector('.main').innerText.includes('Project history answer 4')")
            assert not page.js("!!document.querySelector('.paper-scene')")
            # Chat with no chat chosen: the same scene below its hints.
            page.workspace("Chat")
            page.wait("document.querySelector('.main').innerText.includes('What shall we talk about?')")
            page.shot("new-chat", theme="dark", settle=0.8)
            below_the_hints()
            # The painted moonlight reaches above the scene box, fading without a seam at the old edge.
            points = page.js("""(() => {
                const scene = document.querySelector('.paper-scene').getBoundingClientRect();
                const scale = Math.min(scene.height / 610, scene.width / (scene.width >= 900 ? 1500 : 820));
                const x = Math.round(scene.left + scene.width / 2 - 240 * scale);
                const y = Math.round(scene.top);
                return [[x, y - 8], [x, y - 1], [x, y + 1],
                        [Math.round(scene.left - 12), Math.round(scene.bottom - 56)],
                        [Math.round(scene.left + 60), Math.round(scene.bottom + 4)]];
            })()""")
            def backdrop_pixels():
                screenshot = page.cdp.call("Page.captureScreenshot", {"format": "png"})["data"]
                with Image.open(BytesIO(base64.b64decode(screenshot))) as shot:
                    return [shot.getpixel(tuple(point)) for point in points]

            lit = backdrop_pixels()
            # A custom background in Settings: no scene on the empty pages either.
            put_settings(url, {"home_scene": "custom"})
            page.wait("!document.querySelector('.paper-scene') && !document.querySelector('.with-backdrop')")
            unlit = backdrop_pixels()
            assert lit[0][0] >= unlit[0][0] + 6 and abs(lit[1][0] - lit[2][0]) <= 3, (lit, unlit)
            assert lit[3:] == unlit[3:], (lit, unlit)  # the sidebar and composer stay outside the painting
