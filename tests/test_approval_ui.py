"""Long command approvals in the shipped bundle, via real HTTP/WebSocket/Chromium."""

import base64
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from websockets.sync.client import connect

from familiar.store import Store
from test_workspace_ui import BROWSER, browser_page, ui_server

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")


def wait_for(ws, kind):
    for _ in range(500):
        event = json.loads(ws.recv(timeout=20))
        if event["type"] == kind:
            return event
    raise AssertionError(f"no {kind} event")


@pytest.mark.parametrize("width,height,theme,allow", [
    (1280, 800, "light", False), (1280, 800, "dark", True),
    (390, 400, "light", False), (390, 400, "dark", True),
    (800, 240, "dark", False),
])
def test_long_approval_keeps_buttons_visible_and_command_scrollable(
    registry, llm, project, tmp_path, width, height, theme, allow
):
    registry.save()
    store = Store()
    store.open_folder(project)
    store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "theme": theme})
    store.close()
    command = "printf approved > ../outside\n" + "# " + "long-line-" * 200 + "\n" + "# more data\n" * 300
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "Approval resolved"})])
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
        })
        parts = urlsplit(url)
        token = parts.fragment.removeprefix("token=")
        with connect(f"ws://{parts.netloc}/ws?token={token}", max_size=None) as ws:
            ws.recv()
            ws.send(json.dumps({"type": "run", "work_dir": str(project), "task": "Test approval"}))
            request = wait_for(ws, "approval_request")
            assert "../outside" in request["reason"] and "triggering command fragment:" in request["reason"]
            page.wait("!!document.querySelector('.modal.approval')")
            page.js("document.fonts.ready")
            page.js("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            metrics = page.js("""(() => {
                const dialog = document.querySelector('.modal.approval');
                const pre = dialog.querySelector('pre');
                const reason = dialog.querySelector('.approval-reason');
                const box = dialog.getBoundingClientRect();
                return {top:box.top, bottom:box.bottom, right:box.right,
                    scroll:pre.scrollHeight > pre.clientHeight, preHeight:pre.clientHeight,
                    wraps:pre.scrollWidth <= pre.clientWidth + 1,
                    reasonVisible:reason.clientHeight >= Math.min(reason.scrollHeight, innerHeight/4) - 1,
                    buttons:[...dialog.querySelectorAll('button')].map(b => {
                        const r = b.getBoundingClientRect();
                        return r.top >= box.top && r.bottom <= innerHeight &&
                            dialog.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2));
                    })};
            })()""")
            assert metrics["top"] >= 0 and metrics["bottom"] <= height and metrics["right"] <= width, metrics
            assert metrics["scroll"] and metrics["wraps"] and metrics["preHeight"] > 0, metrics
            assert metrics["reasonVisible"], metrics
            assert metrics["buttons"] == [True, True], metrics
            assert page.js("(() => {const p=document.querySelector('.approval pre'); p.scrollTop=p.scrollHeight; "
                           "return p.scrollTop > 0;})()")
            screenshots = os.environ.get("FAMILIAR_UI_SCREENSHOTS")
            if screenshots:
                path = Path(screenshots)
                path.mkdir(parents=True, exist_ok=True)
                data = page.cdp.call("Page.captureScreenshot", {"format": "png"})["data"]
                (path / f"approval-{width}-{height}-{theme}.png").write_bytes(base64.b64decode(data))
            selector = ".approval .primary" if allow else ".approval .danger"
            point = page.js(f"(() => {{const r=document.querySelector({json.dumps(selector)}).getBoundingClientRect(); "
                            "return {x:r.x+r.width/2, y:r.y+r.height/2};})()")
            for action in ("mousePressed", "mouseReleased"):
                page.cdp.call("Input.dispatchMouseEvent", {"type": action, **point, "button": "left", "clickCount": 1})
            wait_for(ws, "task_finished")
            page.wait("!document.querySelector('.modal.approval')")
    outside = tmp_path / "outside"
    assert outside.exists() == allow
    if allow:
        assert outside.read_text() == "approved"


@pytest.mark.parametrize("language,expected_title", [
    ("en", "Allow this global installation?"),
    ("zh-Hans", "允许全局安装软件或工具？"),
])
def test_global_install_approval_asks_every_time_and_localizes_title(
    registry, llm, project, tmp_path, language, expected_title
):
    registry.save()
    store = Store()
    store.open_folder(project)
    store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": language})
    store.close()
    # Both commands trigger global_install; `false && ...` short-circuits so allowing the first runs nothing
    # while proving end-to-end that an allowed global_install is NOT cached for the second one.
    llm.add_tool_calls([("Bash", {"command": "false && winget install jqlang.jq"})])
    llm.add_tool_calls([("Bash", {"command": "choco install ripgrep"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "Done"})])
    with ui_server(tmp_path) as url, browser_page(url) as page:
        parts = urlsplit(url)
        token = parts.fragment.removeprefix("token=")
        with connect(f"ws://{parts.netloc}/ws?token={token}", max_size=None) as ws:
            ws.recv()
            ws.send(json.dumps({"type": "run", "work_dir": str(project), "task": "Install tools"}))
            for expected_cmd, button in (
                ("false && winget install jqlang.jq", ".approval .primary"),
                ("choco install ripgrep", ".approval .danger"),
            ):
                request = wait_for(ws, "approval_request")
                assert request["kind"] == "global_install"
                assert request["command"] == expected_cmd
                page.wait("!!document.querySelector('.modal.approval')")
                title = page.js("document.querySelector('#approval-title')?.textContent?.trim()")
                assert title == expected_title
                page.click(button)
                page.wait("!document.querySelector('.modal.approval')")
            wait_for(ws, "task_finished")
