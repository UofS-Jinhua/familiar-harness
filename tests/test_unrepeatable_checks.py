"""H35: a failed page check that says nothing about the files as they are leaves the task unverified, not failing.

Measured: both H25 acceptance runs ended `failing` with a correct app. One author reset its database, so the
program's replay of a page flow that registers `erin` and expects bill #1 met a duplicate account and bill #2;
the other stopped the server its failed page checks ran against, so they could not be run again at all.
"""

import functools
import http.server
import shlex
import socket
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from familiar.agent import Agent
from familiar.agent.checks import PAGE_FAILED, PAGE_PASSED, CheckLog
from familiar.agent.prompts import PAGE_GONE, PAGE_REPLAY
from familiar.tools.base import ToolError
from familiar.tools.browser import BROWSER_ENV, find_browser
from familiar.tools.workspace import Workspace

PYTHON = shlex.quote(Path(sys.executable).as_posix())

BROWSER = find_browser()  # read at import, before conftest turns ViewPage off
needs_browser = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium on this machine")
SERVED = {"url": "http://127.0.0.1:8765/", "steps": [{"eval": "document.title", "expect": "Shop"}]}
FILE = {"url": "index.html", "steps": [{"eval": "document.title", "expect": "Shop"}]}
FINISH = ("finish", {"success": True, "summary": "done"})


def page_log(answer):
    """A check log whose page tool answers *answer* (a string, or an exception to raise)."""
    log = CheckLog()

    def page(_args):
        if isinstance(answer, Exception):
            raise answer
        return answer
    log.page = page
    return log


def test_a_failure_on_older_files_whose_page_is_gone_is_not_failing(project):
    log = page_log(ToolError("nothing could be loaded from http://127.0.0.1:8765/"))
    check = log.observe("ViewPage", SERVED, PAGE_FAILED + "\nShop", False)
    assert log.verdict() == "failing" and log.failing() == [check]  # it failed on the files as they are
    log.wrote()
    assert log.refresh(Workspace(project)) == [] and log.unrepeatable(check)
    assert log.verdict() == "unverified" and log.failing() == [] and log.unresolved() == [check]


def test_a_served_page_that_fails_only_when_the_program_replays_it_is_not_failing(project):
    log = page_log(PAGE_FAILED + "\nShop\nThis account already exists")
    check = log.observe("ViewPage", SERVED, PAGE_PASSED + "\nShop", False)
    log.wrote()
    assert log.refresh(Workspace(project)) == [check] and check.passed is False and check.by == "program"
    assert log.unrepeatable(check) and log.verdict() == "unverified"


def test_a_page_from_a_file_has_no_server_state_so_its_replay_counts(project):
    log = page_log(PAGE_FAILED + "\nShop")
    check = log.observe("ViewPage", FILE, PAGE_PASSED + "\nShop", False)
    log.wrote()
    assert log.refresh(Workspace(project)) == [check] and not log.unrepeatable(check)
    assert log.verdict() == "failing"


def test_a_failing_shell_check_is_failing_whatever_happened_since(project):
    log = CheckLog()
    log.observe("Bash", {"command": "pytest -q"}, "1 failed\n[exit code 1]", False)
    log.wrote()
    assert log.verdict() == "failing"


class Shop(http.server.SimpleHTTPRequestHandler):
    """A page that registers `erin` on load: the second registration of the same name is refused."""

    taken: set[str] = set()
    closes: http.server.ThreadingHTTPServer | None = None  # a server that stops after the first registration

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/register":
            name = parse_qs(url.query)["name"][0]
            body = b"taken" if name in self.taken else b"ok"
            self.taken.add(name)
        else:
            body = (b"<!doctype html><title>Shop</title><body><span id=r></span><script>"
                    b"fetch('/register?name=erin').then(r => r.text()).then(t => "
                    b"document.getElementById('r').textContent = t)</script></body>")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain" if url.path == "/register" else "text/html")
        self.end_headers()
        self.wfile.write(body)
        if url.path == "/register" and self.closes is not None:
            server, Shop.closes = self.closes, None
            threading.Thread(target=lambda: (server.shutdown(), server.server_close()), daemon=True).start()

    def log_message(self, *args):
        pass


def serve(project, once=False):
    Shop.taken = set()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Shop, directory=str(project)))
    Shop.closes = server if once else None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def register_check(server, expect="ok"):
    return ("ViewPage", {"url": f"http://127.0.0.1:{server.server_address[1]}/", "steps": [
        {"wait": 1}, {"eval": "document.getElementById('r').textContent", "expect": expect}]})


def run(llm, registry, project, script):
    for calls in script:
        llm.add_tool_calls(calls if isinstance(calls, list) else [calls])
    events = []
    agent = Agent(registry, project, on_event=events.append, approver=lambda *a, **k: True)
    return agent.run("t"), events


@needs_browser
def test_a_replay_that_meets_the_account_its_first_run_made_leaves_the_task_unverified(
        llm, registry, project, monkeypatch):
    monkeypatch.setenv(BROWSER_ENV, BROWSER)
    (project / "notes.txt").write_text("a\n", encoding="utf-8")
    server = serve(project)
    try:
        result, events = run(llm, registry, project, [
            register_check(server), ("Read", {"file_path": "notes.txt"}),
            ("Write", {"file_path": "notes.txt", "content": "b\n"}), FINISH, FINISH])
    finally:
        server.shutdown()
        server.server_close()
    refusal = next(m["content"] for m in reversed(llm.requests[-1]["messages"]) if m["role"] == "tool")
    assert refusal.startswith("Error: finish rejected.") and PAGE_REPLAY in refusal
    assert result.success and result.verdict == "unverified" and result.failed_checks == []
    finish = next(e for e in events if e["type"] == "finish")
    assert len(finish["unrepeatable_checks"]) == 1 and "failed_checks" not in finish


@needs_browser
def test_a_failed_page_check_whose_server_is_gone_leaves_the_task_unverified(llm, registry, project, monkeypatch):
    monkeypatch.setenv(BROWSER_ENV, BROWSER)
    (project / "notes.txt").write_text("a\n", encoding="utf-8")
    server = serve(project, once=True)  # gone after the author's check, as the author's uvicorn was
    result, events = run(llm, registry, project, [
        register_check(server, expect="welcome"), ("Read", {"file_path": "notes.txt"}),
        ("Write", {"file_path": "notes.txt", "content": "b\n"}), FINISH, FINISH])
    refusal = next(m["content"] for m in reversed(llm.requests[-1]["messages"]) if m["role"] == "tool")
    assert refusal.startswith("Error: finish rejected.") and PAGE_GONE in refusal
    assert result.success and result.verdict == "unverified" and result.failed_checks == []
    assert len(next(e for e in events if e["type"] == "finish")["unrepeatable_checks"]) == 1


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_removed_one_shot_script_anywhere_in_project_becomes_unverified_not_failing(llm, registry, project):
    """H47: a one-shot probe script (at the repo root or under tmp/) that ran and was later removed cannot be
    re-verified after a subsequent edit: downgrade failing -> unverified, never verified, preserving command,
    result, and reason. Deleting a script that failed on the current files (no write since) stays failing, and
    finish is refused over neither (design 2c: nobody can run the check again). A script that never existed
    ran no test, so it is not logged at all (design 2a)."""
    # 1. One-shot probe at repo root (not ./tmp/) passes, then another file is edited and the probe is removed.
    (project / "app.py").write_text("x = 1\n", encoding="utf-8")
    (project / "repro.py").write_text("print('repro ok')\n", encoding="utf-8")
    result, events = run(llm, registry, project, [
        ("Bash", {"command": f"{PYTHON} repro.py"}),
        ("Read", {"file_path": "app.py"}),
        ("Write", {"file_path": "app.py", "content": "x = 2\n"}),
        ("Bash", {"command": "rm repro.py"}),
        FINISH,
    ])
    assert result.success and result.steps == 5  # not falsely refused by stale-checks
    assert result.verdict == "unverified" and result.failed_checks == []
    assert result.unrepeatable_checks == [f"{PYTHON} repro.py"]
    assert "repro.py" in result.unrepeatable_reasons[f"{PYTHON} repro.py"]
    finish = next(e for e in events if e["type"] == "finish")
    assert finish["verdict"] == "unverified" and "failed_checks" not in finish
    assert finish["unrepeatable_checks"] == [f"{PYTHON} repro.py"]
    assert "repro.py" in finish["unrepeatable_reasons"][f"{PYTHON} repro.py"]

    # 2. One-shot probe under tmp/ fails on older files, then code is edited and probe is deleted: failing -> unverified.
    (project / "tmp").mkdir()
    (project / "tmp" / "probe.py").write_text("import sys\nprint('old fail')\nsys.exit(1)\n", encoding="utf-8")
    result, _ = run(llm, registry, project, [
        ("Bash", {"command": f"{PYTHON} tmp/probe.py"}),
        ("Read", {"file_path": "app.py"}),
        ("Write", {"file_path": "app.py", "content": "x = 3\n"}),
        ("Bash", {"command": "rm tmp/probe.py"}),
        FINISH,
    ])
    assert result.success and result.steps == 5  # not refused: the probe cannot be run again
    assert result.verdict == "unverified" and result.failed_checks == []
    assert result.unrepeatable_checks == [f"{PYTHON} tmp/probe.py"]
    assert "no longer exists" in result.unrepeatable_reasons[f"{PYTHON} tmp/probe.py"]

    # 3. Anti-gaming: probe fails on the CURRENT files (no write since), author deletes it -> stays failing.
    (project / "probe_cur.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    result, _ = run(llm, registry, project, [
        ("Bash", {"command": f"{PYTHON} probe_cur.py"}),
        ("Bash", {"command": "rm probe_cur.py"}),
        FINISH,
    ])
    assert result.success and result.steps == 3  # not refused, but the verdict holds it against the files
    assert result.verdict == "failing" and result.failed_checks == [f"{PYTHON} probe_cur.py"]

    # 4. A script that NEVER existed tested nothing: not logged, so neither failing nor verified.
    first = len(llm.requests)
    result, _ = run(llm, registry, project, [
        ("Bash", {"command": f"{PYTHON} never_existed.py"}),
        ("Read", {"file_path": "app.py"}),
        ("Write", {"file_path": "app.py", "content": "x = 4\n"}),
        FINISH,
    ])
    said = next(m["content"] for m in llm.requests[first + 1]["messages"] if m["role"] == "tool")
    assert "ran no test" in said and "never_existed.py" in said
    assert result.verdict == "unverified" and result.failed_checks == []


def test_paired_temporary_preview_stopped_becomes_unverified(llm, registry, project):
    """Paired regression test (1/2): a temporary preview server is started in the background, checked, and
    explicitly stopped via ``stop-background``. After a later file edit, rerunning the preview check meets a
    closed port and downgrades to ``unverified`` (never ``verified``), preserving command, result, and reason."""
    port = _free_port()
    (project / "preview_server.py").write_text(
        "import http.server, sys\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200); self.end_headers(); self.wfile.write(b'preview ok')\n"
        "    def log_message(self, *a): pass\n"
        "port = int(sys.argv[1])\n"
        "srv = http.server.HTTPServer(('127.0.0.1', port), H)\n"
        "print(f'Serving http://127.0.0.1:{port}/', flush=True)\n"
        "srv.serve_forever()\n",
        encoding="utf-8",
    )
    (project / "check_preview.py").write_text(
        "import sys, urllib.request\n"
        "body = urllib.request.urlopen(sys.argv[1], timeout=2).read().decode()\n"
        "assert 'preview ok' in body, body\n"
        "print('PREVIEW CHECK OK')\n",
        encoding="utf-8",
    )
    (project / "README.md").write_text("v1\n", encoding="utf-8")
    start_cmd = (f"nohup {PYTHON} preview_server.py {port} > preview.log 2>&1 & "
                 f"for i in 1 2 3 4 5 6 7 8 9 10; do "
                 f"{PYTHON} -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{port}/', timeout=0.5)\" "
                 f"2>/dev/null && break; sleep 0.2; done; cat preview.log")
    check_cmd = f"{PYTHON} check_preview.py http://127.0.0.1:{port}/"
    result, events = run(llm, registry, project, [
        ("Bash", {"command": start_cmd}),
        ("Bash", {"command": check_cmd}),
        ("Bash", {"command": "stop-background 1"}),
        ("Read", {"file_path": "README.md"}),
        ("Write", {"file_path": "README.md", "content": "v2\n"}),
        FINISH,
    ])
    assert result.success and result.steps == 6  # not falsely refused as failing
    assert result.verdict == "unverified" and result.failed_checks == []
    assert result.unrepeatable_checks == [check_cmd]
    reason = result.unrepeatable_reasons[check_cmd]
    assert f"localhost:{port}" in reason and "stopped" in reason
    finish = next(e for e in events if e["type"] == "finish")
    assert finish["verdict"] == "unverified" and "failed_checks" not in finish
    assert finish["unrepeatable_reasons"][check_cmd] == reason


def test_paired_deliverable_service_startup_failure_stays_failing(llm, registry, project):
    """Paired regression test (2/2): when starting the deliverable service is part of verification (or a
    restarted service crashes on startup), an unreachable port is a real regression and stays ``failing``."""
    port = _free_port()
    (project / "service.py").write_text(
        "import http.server, sys\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200); self.end_headers(); self.wfile.write(b'healthy')\n"
        "    def log_message(self, *a): pass\n"
        "http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n",
        encoding="utf-8",
    )
    (project / "check_service.py").write_text(
        "import subprocess, sys, time, urllib.request\n"
        f"port = {port}\n"
        "proc = subprocess.Popen([sys.executable, 'service.py', str(port)])\n"
        "try:\n"
        "    deadline = time.monotonic() + 2.0\n"
        "    last_err = None\n"
        "    while time.monotonic() < deadline:\n"
        "        try:\n"
        "            body = urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=0.5).read().decode()\n"
        "            assert 'healthy' in body\n"
        "            print('SERVICE OK')\n"
        "            sys.exit(0)\n"
        "        except Exception as e:\n"
        "            last_err = e\n"
        "            if proc.poll() is not None:\n"
        "                break\n"
        "            time.sleep(0.1)\n"
        "    print(f'Connection refused on 127.0.0.1:{port}: {last_err}')\n"
        "    sys.exit(1)\n"
        "finally:\n"
        "    proc.terminate()\n"
        "    proc.wait(timeout=3)\n",
        encoding="utf-8",
    )
    check_cmd = f"{PYTHON} check_service.py"
    # 1. Self-contained service check passes, then service.py is broken so startup fails -> stays failing.
    result, _ = run(llm, registry, project, [
        ("Bash", {"command": check_cmd}),
        ("Read", {"file_path": "service.py"}),
        ("Write", {"file_path": "service.py", "content": "raise RuntimeError('broken startup')\n"}),
        FINISH,
        ("finish", {"success": True, "summary": "insisting despite broken server"}),
    ])
    refusal = next(m["content"] for m in reversed(llm.requests[-1]["messages"]) if m["role"] == "tool")
    assert refusal.startswith("Error: finish rejected. You changed files after these checks last ran")
    assert result.verdict == "failing" and result.failed_checks == [check_cmd]
    assert result.unrepeatable_checks == []

    # 2. Background service stopped AND restarted with a crash on startup: restart clears the stop record -> failing.
    bg_port = _free_port()
    (project / "bg_service.py").write_text(
        "import http.server, sys\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
        "    def log_message(self, *a): pass\n"
        "port = int(sys.argv[1])\n"
        "srv = http.server.HTTPServer(('127.0.0.1', port), H)\n"
        "print(f'http://127.0.0.1:{port}/', flush=True)\n"
        "srv.serve_forever()\n",
        encoding="utf-8",
    )
    (project / "probe_bg.py").write_text(
        "import sys, urllib.request\n"
        "assert b'ok' in urllib.request.urlopen(sys.argv[1], timeout=1).read()\n",
        encoding="utf-8",
    )
    start_bg = (f"nohup {PYTHON} bg_service.py {bg_port} > bg.log 2>&1 & "
                f"for i in 1 2 3 4 5 6 7 8 9 10; do "
                f"{PYTHON} -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{bg_port}/', timeout=0.5)\" "
                f"2>/dev/null && break; sleep 0.2; done; cat bg.log")
    probe_bg = f"{PYTHON} probe_bg.py http://127.0.0.1:{bg_port}/"
    result, _ = run(llm, registry, project, [
        ("Bash", {"command": start_bg}),
        ("Bash", {"command": probe_bg}),
        ("Read", {"file_path": "bg_service.py"}),
        ("Write", {"file_path": "bg_service.py", "content": "raise SystemExit(1)\n"}),
        ("Bash", {"command": "stop-background 1"}),
        ("Bash", {"command": f"nohup {PYTHON} bg_service.py {bg_port} > bg.log 2>&1 & sleep 0.3"}),
        FINISH,
        ("finish", {"success": True, "summary": "insisting despite failed restart"}),
    ])
    assert result.verdict == "failing" and result.failed_checks == [probe_bg]
    assert result.unrepeatable_checks == []


def test_a_background_server_is_tracked_from_either_platforms_message():
    """`shell.LEFT_RUNNING` names a process group outside Windows; only the Windows form used to be read, so
    on Linux a preview the author stopped was never known and its closed port counted as a real failure."""
    for pids, expected in (("pid 2968", {2968}), ("pids 2968, 2970", {2968, 2970}), ("process group 2968", {2968})):
        log = CheckLog()
        command = "nohup .venv/bin/python preview_server.py 45473 > preview.log 2>&1 &"
        output = (f"Serving http://127.0.0.1:45473/\n[left running in the background as #1 ({pids}): stop it and "
                  "everything it started with the Bash command `stop-background 1`; the task stops it when it ends]")
        log.observe("Bash", {"command": command}, output, False)
        assert log._active_bg_ports() == {45473}, pids
        assert log._bg_servers[1].pids == expected, pids
        log.observe("Bash", {"command": "stop-background 1"}, "stopped #1 `nohup …` and everything it started", False)
        assert log._active_bg_ports() == frozenset() and 45473 in log._stopped_ports, pids
