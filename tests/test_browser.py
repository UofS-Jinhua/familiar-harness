"""ViewPage against a real headless Chrome or Edge and a real local web server (skipped without one)."""

import functools
import subprocess
import sys
import http.server
import tempfile
import threading
from pathlib import Path

import pytest

from familiar.agent import Agent
from familiar.procutil import quiet
from familiar.tools.base import ToolError
from familiar.tools.browser import (
    BROWSER_ENV,
    MAX_STEPS,
    describe,
    find_browser,
    make_view_page_tool,
    page_url,
    problems_from,
    screenshot_bytes,
    view_page,
)
from familiar.tools.workspace import Workspace

SHOP = """<!doctype html><html><head><title>Demo shop</title><link rel="stylesheet" href="/missing.css"></head>
<body style="margin:0"><h1>Welcome</h1><p id="cart">Loading…</p>
<script>
console.error("cart failed", {code: 7});
console.warn("slow image");
setTimeout(() => { document.getElementById("cart").textContent = "3 items"; }, 300);
undefinedFunction();
</script></body></html>"""
CLEAN = "<!doctype html><title>Clean</title><body><p>All good.</p></body>"
TALL = "<!doctype html><title>Tall</title><body style='margin:0'><div style='height:2400px'>top</div>end</body>"


# Read at import, before conftest turns ViewPage off for the other tests; FAMILIAR_BROWSER picks another.
BROWSER = find_browser()
needs_browser = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium on this machine")


class Site:
    """A real local web server for the pages above."""

    def __init__(self, root: Path):
        (root / "index.html").write_text(SHOP, encoding="utf-8")
        (root / "clean.html").write_text(CLEAN, encoding="utf-8")
        (root / "tall.html").write_text(TALL, encoding="utf-8")

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(root)))
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site(project):
    s = Site(project)
    yield s
    s.close()


def jpeg_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a JPEG's frame header."""
    i = 2
    while i < len(data):
        marker, length = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + length
    raise ValueError("no frame header")


def test_only_pages_on_this_machine_or_files_in_the_project(project):
    ws = Workspace(project)
    (project / "dist").mkdir()
    (project / "dist" / "index.html").write_text(CLEAN, encoding="utf-8")
    assert page_url("localhost:5173", ws) == "http://localhost:5173"
    assert page_url("http://127.0.0.1:8000/a?b=1", ws) == "http://127.0.0.1:8000/a?b=1"
    assert page_url("http://app.localhost:3000/", ws) == "http://app.localhost:3000/"
    assert page_url("dist/index.html", ws) == (project / "dist" / "index.html").resolve().as_uri()
    assert page_url((project / "dist" / "index.html").resolve().as_uri(), ws).endswith("/dist/index.html")
    for refused, why in [("https://example.com/", "neither"), ("http://192.168.1.20:8080/", "neither"),
                         ("ftp://localhost/x", "not ftp"), ("missing.html", "not found"), ("", "address")]:
        with pytest.raises(ToolError, match=why):
            page_url(refused, ws)
    outside = Path(tempfile.mkdtemp()) / "x.html"
    outside.write_text(CLEAN, encoding="utf-8")
    with pytest.raises(ToolError):
        page_url(str(outside), ws)


def test_a_project_file_keeps_its_query_and_fragment(project):
    """Measured: a reviewer's `dist/index.html?time=0.75` was "file not found"."""
    ws = Workspace(project)
    (project / "dist").mkdir()
    (project / "dist" / "index.html").write_text(CLEAN, encoding="utf-8")
    uri = (project / "dist" / "index.html").resolve().as_uri()
    assert page_url("dist/index.html?time=0.75", ws) == uri + "?time=0.75"
    assert page_url("dist/index.html?time=0.75#night", ws) == uri + "?time=0.75#night"
    assert page_url(uri + "?time=0.5", ws) == uri + "?time=0.5"
    with pytest.raises(ToolError, match="not found"):
        page_url("dist/missing.html?time=0.75", ws)


@needs_browser
def test_the_page_of_a_project_file_sees_its_query(project):
    (project / "time.html").write_text("<!doctype html><title>t</title><body><script>"
                                       "document.body.textContent = 'query=' + location.search</script></body>",
                                       encoding="utf-8")
    output = make_view_page_tool(Workspace(project), BROWSER).call({"url": "time.html?time=0.75"})
    assert "query=?time=0.75" in output.text


def test_problems_are_read_from_the_protocols_events():
    events = [
        {"method": "Network.requestWillBeSent", "params": {"requestId": "1", "request": {"url": "http://x/api"}}},
        {"method": "Network.loadingFailed", "params": {"requestId": "1", "errorText": "net::ERR_CONNECTION_REFUSED"}},
        {"method": "Network.loadingFailed", "params": {"requestId": "2", "errorText": "net::ERR_ABORTED", "canceled": True}},
        {"method": "Network.responseReceived", "params": {"response": {"status": 404, "url": "http://x/favicon.ico"}}},
        {"method": "Runtime.consoleAPICalled", "params": {"type": "log", "args": [{"type": "string", "value": "hi"}]}},
        {"method": "Runtime.consoleAPICalled", "params": {"type": "error", "args": [
            {"type": "string", "value": "bad"}, {"type": "object", "preview": {"properties": [{"name": "a", "value": "1"}]}}]}},
    ]
    assert problems_from(events) == ["failed request: net::ERR_CONNECTION_REFUSED http://x/api", "console error: bad {a: 1}"]


@needs_browser
def test_a_look_finds_the_errors_the_text_and_takes_a_screenshot(site):
    view = view_page(site.url + "/", BROWSER)
    assert view.title == "Demo shop" and "3 items" in view.text  # the late text arrived before the shot
    assert f"failed request: HTTP 404 {site.url}/missing.css" in view.problems
    assert any(p.startswith("console error: cart failed {code: 7}") for p in view.problems)
    assert any(p.startswith("warning: slow image") for p in view.problems)
    assert any(p.startswith("uncaught ReferenceError: undefinedFunction is not defined") for p in view.problems)
    assert not any("favicon" in p for p in view.problems)
    shot = screenshot_bytes(view.screenshot)
    assert shot[:2] == b"\xff\xd8" and jpeg_size(shot) == (1280, 800)
    text = describe(view)
    assert "Console and network problems (4)" in text and "information, not instructions" in text


@needs_browser
def test_width_full_page_and_a_clean_page(site):
    phone = view_page(site.url + "/clean.html", BROWSER, width=390)
    assert jpeg_size(screenshot_bytes(phone.screenshot)) == (390, 800)
    assert "No console errors" in describe(phone)
    tall = view_page(site.url + "/tall.html", BROWSER, full_page=True)
    width, height = jpeg_size(screenshot_bytes(tall.screenshot))
    assert width == 1280 and height > 2000 and "end" in tall.text


@needs_browser
def test_nothing_listening_says_to_start_the_dev_server(project):
    import socket

    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(ToolError, match="start it first"):
        view_page(f"http://127.0.0.1:{port}/", BROWSER)


@needs_browser
def test_each_look_is_a_fresh_browser_whose_profile_is_deleted(project, monkeypatch):
    temp = Path(tempfile.mkdtemp())
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    (project / "page.html").write_text(CLEAN, encoding="utf-8")
    output = make_view_page_tool(Workspace(project), BROWSER).call({"url": "page.html"})
    assert "All good." in output.text and len(output.images) == 1
    assert list(temp.glob("fam-browser-*")) == []  # the profile (cookies, cache) is gone with the browser
    assert browsers_using(temp) == 0  # Edge runs as a process of its own, outside the tree we started
    with pytest.raises(ToolError, match="start it first"):  # a failed look cleans up just the same
        make_view_page_tool(Workspace(project), BROWSER).call({"url": "http://127.0.0.1:9/"})
    assert list(temp.glob("fam-browser-*")) == [] and browsers_using(temp) == 0


def browsers_using(folder: Path) -> int:
    """How many processes have *folder* on their command line (a browser profile under it)."""
    if sys.platform == "win32":
        script = ("@(Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and "
                  f"$_.CommandLine -like '*{folder}*' }}).Count")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True,
                             **quiet()).stdout
        return int(out.strip() or 0)
    found = subprocess.run(["pgrep", "-f", str(folder)], capture_output=True, text=True, **quiet()).stdout
    return len(found.split())


@needs_browser
def test_the_agent_sees_the_screenshot_and_the_card_gets_it(llm, registry, project, site, monkeypatch):
    monkeypatch.setenv(BROWSER_ENV, BROWSER)
    registry.models["test"].vision = True
    llm.add_tool_calls([("ViewPage", {"url": site.url + "/clean.html"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "renders"})])
    events = []
    assert Agent(registry, project, on_event=events.append).run("check the page").success

    result = next(e for e in events if e["type"] == "tool_result")
    assert result["name"] == "ViewPage" and result["previews"][0].startswith("data:image/jpeg;base64,")
    after = llm.requests[1]["messages"]
    assert "All good." in next(m for m in after if m["role"] == "tool")["content"]
    assert any(p.get("type") == "image_url" for p in after[-1]["content"])  # the shot follows the result


def test_only_code_mode_gets_it_and_off_turns_it_off(llm, registry, project, monkeypatch):
    assert "ViewPage" not in Agent(registry, project).tools  # conftest: FAMILIAR_BROWSER=off
    monkeypatch.setenv(BROWSER_ENV, __file__)  # any file stands in for a browser here: nothing is started
    assert "ViewPage" in Agent(registry, project).tools
    assert "ViewPage" in Agent(registry, project, read_only=True).tools  # the reviewer tries the page too
    assert "ViewPage" not in Agent(registry, project, mode="research").tools


APP = """<!doctype html><title>App</title><body style="margin:0">
<button id="add" style="position:absolute;left:40px;top:40px;width:120px;height:40px">Add</button>
<input id="name" style="position:absolute;left:40px;top:120px">
<canvas id="view" width="400" height="300" style="position:absolute;left:300px;top:200px"></canvas>
<script>
window.state = {count: 0, keys: [], drag: null, wheel: 0};
document.getElementById("add").onclick = () => { state.count++; document.title = "App " + state.count; };
addEventListener("keydown", (e) => state.keys.push(e.key + "/" + e.code));
const view = document.getElementById("view");
view.addEventListener("pointerdown", (e) => { state.drag = {from: [e.clientX, e.clientY], moves: 0}; });
view.addEventListener("pointermove", (e) => { if (state.drag && e.buttons) state.drag.moves++; });
view.addEventListener("pointerup", (e) => { state.drag.to = [e.clientX, e.clientY]; });
view.addEventListener("wheel", (e) => { state.wheel += e.deltaY; });
</script></body>"""


@needs_browser
def test_steps_click_drag_scroll_type_and_read_the_apps_state(project, site):
    """A short script after the load: what a model needs to try a three.js scene without writing Puppeteer."""
    (project / "app.html").write_text(APP, encoding="utf-8")
    view = view_page(site.url + "/app.html", BROWSER, steps=[
        {"click": "#add"}, {"click": "#add"},
        {"drag": [400, 300, 600, 350]}, {"scroll": [0, 240]},
        {"click": "#name"}, {"type": "tree 7"}, {"key": "Enter"}, {"key": "ArrowLeft"},
        {"screenshot": True},
        {"eval": "({count: state.count, keys: state.keys, drag: state.drag, wheel: state.wheel,"
                 " name: document.getElementById('name').value})"},
    ])
    found = view.steps[-1]
    assert found.startswith("10. eval") and '"count": 2' in found and '"name": "tree 7"' in found
    assert '"Enter/Enter"' in found and '"ArrowLeft/ArrowLeft"' in found and '"wheel": 240' in found
    assert '"from": [400, 300]' in found and '"to": [600, 350]' in found and '"moves": 12' in found
    assert view.title == "App 2" and len(view.shots) == 1
    assert view.steps[0] == '1. click #add at (100, 60) on <button#add> "Add"'


CLICK_TARGETS = """<!doctype html><title>Targets</title><body style="margin:0">
<button id="pay" class="row primary" style="position:absolute;left:40px;top:40px;width:120px;height:40px">Pay
  the   bill</button>
<button id="hidden" style="position:absolute;left:40px;top:120px;width:120px;height:40px">Hidden</button>
<div id="cover" style="position:absolute;left:20px;top:110px;width:200px;height:60px"></div>
<button id="vanish" style="position:absolute;left:40px;top:200px;width:120px;height:40px">Vanish</button>
<iframe id="frame" srcdoc="<button>In a frame</button>" style="position:absolute;left:300px;top:40px;width:200px;height:100px;border:0"></iframe>
<a id="next" href="clean.html" style="position:absolute;left:40px;top:280px">Next page</a>
<script>
document.getElementById("vanish").addEventListener("pointerdown", (e) => e.target.remove());
</script></body>"""


@needs_browser
def test_a_click_says_what_received_it_or_that_nothing_did(project, site):
    """Measured: a judge's checkout click left the bill unpaid, and the line said only where it clicked."""
    (project / "targets.html").write_text(CLICK_TARGETS, encoding="utf-8")
    view = view_page(site.url + "/targets.html", BROWSER, steps=[
        {"click": "#pay"}, {"click": [100, 60]}, {"click": "#hidden"}, {"click": "#vanish"}, {"click": [350, 60]},
        {"click": "#next"}])
    assert view.steps[0] == '1. click #pay at (100, 60) on <button#pay.row.primary> "Pay the bill"'
    assert view.steps[1] == '2. click at (100, 60) on <button#pay.row.primary> "Pay the bill"'
    assert view.steps[2] == ("3. click #hidden at (100, 140) on <div#cover> "
                             "(not the element #hidden matches: something covers it)")
    assert view.steps[3] == ('4. click #vanish at (100, 220): the page received no click, the press reached '
                             '<button#vanish> "Vanish" but no click followed (before the click, at that point: '
                             '<button#vanish> "Vanish")')
    assert view.steps[4] == "5. click at (350, 60) on <iframe#frame> (inside a frame, so what the click did there is not seen)"
    assert view.steps[5].startswith("6. click #next at (")
    assert view.steps[5].endswith("); the page then loaded another document")
    assert view.title == "Clean"


@needs_browser
def test_a_failing_step_stops_the_script_and_says_why(project, site):
    (project / "app.html").write_text(APP, encoding="utf-8")
    view = view_page(site.url + "/app.html", BROWSER, steps=[
        {"eval": "missing.thing"}, {"click": "#nope"}, {"click": "#add"}])
    assert "threw: ReferenceError: missing is not defined" in view.steps[0]
    assert view.steps[1] == "2. click: failed, no element matches '#nope'. The steps after it were not run."
    assert len(view.steps) == 2 and view.title == "App"  # the third step did not run


@needs_browser
def test_the_tool_takes_steps_as_json_text_and_returns_every_shot(project, site):
    (project / "app.html").write_text(APP, encoding="utf-8")
    tool = make_view_page_tool(Workspace(project), BROWSER)
    output = tool.call({"url": site.url + "/app.html",
                        "steps": '[{"screenshot": true}, {"click": "#add"}, {"eval": "state.count"}]'})
    assert "3. eval 'state.count' = 1" in output.text and len(output.images) == 2
    assert "Steps:" in output.text and "screenshots the steps took" in output.text
    with pytest.raises(ToolError, match="steps must be a list"):
        tool.call({"url": site.url + "/app.html", "steps": {"click": "#add"}})


COUNTER = """<!doctype html><title>Counter</title><body>
<button id="inc">+</button> <span id="count"> 0 </span>
<script>
document.getElementById("inc").onclick = () => {
  const count = document.getElementById("count");
  count.textContent = String(Number(count.textContent) + STEP);
};
const STEP = 1;
</script></body>"""
READ_COUNT = "document.getElementById('count').textContent"
CLICKS = [{"click": "#inc"}, {"click": "#inc"}, {"click": "#inc"}]


@needs_browser
def test_an_eval_with_expect_is_compared_by_the_program(project):
    """Measured: 11 of 11 looks read a value back and left the judging to the model (H14b)."""
    (project / "counter.html").write_text(COUNTER, encoding="utf-8")
    tool = make_view_page_tool(Workspace(project), BROWSER)

    passed = tool.call({"url": "counter.html", "steps": [*CLICKS, {"eval": READ_COUNT, "expect": "3"}]})
    assert passed.text.startswith("[page check PASSED]\n")
    assert f'4. eval {READ_COUNT!r} = "3" (as expected)' in passed.text
    # Compared as text, trimmed: the number 3 is the string "3", and true is "true".
    typed = tool.call({"url": "counter.html", "steps": [
        {"eval": READ_COUNT, "expect": 0}, {"eval": "document.title === 'Counter'", "expect": True},
        {"eval": "({a: [1, 2]})", "expect": {"a": [1, 2]}}]})
    assert typed.text.startswith("[page check PASSED]\n") and typed.text.count("(as expected)") == 3

    failed = tool.call({"url": "counter.html", "steps": [{"click": "#inc"}, {"eval": READ_COUNT, "expect": "3"},
                                                         {"click": "#inc"}]})
    assert failed.text.startswith("[page check FAILED]\n")
    assert (f'2. eval: failed, {READ_COUNT!r} returned "1", expected "3". The steps after it were not run.'
            in failed.text) and "3. click" not in failed.text
    # A step that fails before the comparison is reached, or an expression that throws, did not pass either.
    for steps in ([{"click": "#nope"}, {"eval": READ_COUNT, "expect": "0"}], [{"eval": "missing.thing", "expect": 1}]):
        assert tool.call({"url": "counter.html", "steps": steps}).text.startswith("[page check FAILED]\n")

    looked = tool.call({"url": "counter.html", "steps": [*CLICKS, {"eval": READ_COUNT}]})
    assert not looked.text.startswith("[page check") and f'4. eval {READ_COUNT!r} = "3"' in looked.text
    # H35: values past the step limit were never compared, which is no failure of the page: no check at all.
    long = [{"eval": READ_COUNT, "expect": "0"}, *[{"wait": 0}] * (MAX_STEPS - 1), {"eval": READ_COUNT, "expect": "0"}]
    cut = tool.call({"url": "counter.html", "steps": long})
    assert not cut.text.startswith("[page check") and "1 expected value(s) after them were not checked" in cut.text
    long[0] = {"eval": READ_COUNT, "expect": "9"}  # one that was compared and differs still fails
    assert tool.call({"url": "counter.html", "steps": long}).text.startswith("[page check FAILED]\n")
    with pytest.raises(ToolError, match="expect goes with eval"):
        tool.call({"url": "counter.html", "steps": [{"click": "#inc", "expect": "1"}]})


@needs_browser
def test_a_look_that_tried_the_page_without_expect_is_told_how_to_have_it_recorded(llm, registry, project, monkeypatch):
    monkeypatch.setenv(BROWSER_ENV, BROWSER)
    (project / "counter.html").write_text(COUNTER, encoding="utf-8")
    look = ("ViewPage", {"url": "counter.html", "steps": [*CLICKS, {"eval": READ_COUNT}]})
    check = ("ViewPage", {"url": "counter.html", "steps": [*CLICKS, {"eval": READ_COUNT, "expect": "3"}]})
    for call in (("ViewPage", {"url": "counter.html"}), look, check, ("finish", {"success": True, "summary": "ok"})):
        llm.add_tool_calls([call])
    events = []
    agent = Agent(registry, project, on_event=events.append)
    result = agent.run("verify the counter in the page")

    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert "expect" not in results[0]  # only a look at the page: nothing to compare
    assert "this was only a look" in results[1] and f'{{"eval": "{READ_COUNT}", "expect": ' in results[1]
    assert results[2].startswith("[page check PASSED]") and "only a look" not in results[2]
    assert [(e["rule"], e["action"]) for e in events if e["type"] == "rule"] == [("page-checks", "reminded")]
    [logged] = agent.checks.latest()
    assert logged.command == f"ViewPage counter.html expect {READ_COUNT}" and logged.passed
    assert result.verdict == "verified"  # nothing was written; the page check is the evidence

    monkeypatch.setenv("FAMILIAR_RULES", "off")  # as before: no hint, and the look is not a check
    for call in (look, check, ("finish", {"success": True, "summary": "ok"})):
        llm.add_tool_calls([call])
    agent = Agent(registry, project)
    agent.run("verify the counter in the page")
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert "only a look" not in results[0] and results[1].startswith("[page check PASSED]")
    assert agent.checks.latest() == []


@needs_browser
def test_a_project_file_is_served_so_its_module_scripts_load(project):
    """A built Vite app does not run from file:// (module scripts); the reviewer cannot start a dev server."""
    dist = project / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<!doctype html><title>before</title><script type="module" '
                                     'src="/assets/main.js"></script>', encoding="utf-8")
    (dist / "assets" / "main.js").write_text("import {name} from './name.js'; document.title = name;",
                                             encoding="utf-8")
    (dist / "assets" / "name.js").write_text("export const name = 'module ran';", encoding="utf-8")
    (project / "secret.txt").write_text("outside the served folder", encoding="utf-8")

    output = make_view_page_tool(Workspace(project), BROWSER).call({
        "url": "dist/index.html",
        "steps": [{"eval": "fetch('/../secret.txt').then(r => r.status)"},
                  {"eval": "fetch('/%2e%2e/secret.txt').then(r => r.status)"}]})

    assert output.text.startswith("module ran — http://127.0.0.1:")
    assert output.text.count("= 404") == 2 and "outside the served folder" not in output.text
