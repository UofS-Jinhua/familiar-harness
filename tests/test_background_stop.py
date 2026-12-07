"""H34: what a Bash command leaves running is numbered, and `stop-background N` stops it and nothing else.

Measured: to stop the uvicorn it had started, a model hunted for its pid with netstat, ps and taskkill /IM,
and ended Familiar itself.
"""

import shlex
import socket
import sys
import time
from pathlib import Path

import pytest

from familiar.tools import ToolError, Workspace
from familiar.tools.shell import guard_command, make_bash_tool

PYTHON = shlex.quote(Path(sys.executable).as_posix())


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serving(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_until(condition, timeout=10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


def server(port: int) -> str:
    return f"nohup {PYTHON} -m http.server {port} --bind 127.0.0.1 > /dev/null 2>&1 &"


@pytest.fixture
def bash(project):
    ws = Workspace(project)
    tool = make_bash_tool(ws, approver=lambda *_args, **_kwargs: True)  # the venv's python is outside the project
    yield ws, lambda command: tool.call({"command": command})
    ws.background.stop()


def test_a_server_gets_a_number_and_stop_background_ends_it_and_only_it(bash):
    ws, run = bash
    first, second = free_port(), free_port()
    started = run(server(first))
    assert "left running in the background as #1" in started and "stop-background 1" in started
    assert "left running in the background as #2" in run(server(second))
    assert wait_until(lambda: serving(first) and serving(second))
    assert "left running" not in run("echo done")  # a command that leaves nothing gets no number

    stopped = run("stop-background 1")
    assert stopped.startswith("stopped #1 `nohup") and stopped.endswith("[exit code 0]")
    assert wait_until(lambda: not serving(first)), "the port is still taken"
    assert serving(second), "the other server was stopped too"
    assert "#2" in run("stop-background") and "#1" not in run("stop-background")
    with pytest.raises(ToolError, match="no command #1 is running.*#2"):
        run("stop-background 1")
    assert ws.background.stop() >= 1 and wait_until(lambda: not serving(second))


def test_the_refusal_to_end_familiar_names_what_the_task_left_running(bash):
    ws, run = bash
    port = free_port()
    run(server(port))
    assert wait_until(lambda: serving(port))
    with pytest.raises(ToolError) as refused:
        guard_command("taskkill //F //IM python.exe", ws, None)
    assert "would also end Familiar itself" in str(refused.value)
    assert "stop-background N" in str(refused.value) and "#1 `nohup" in str(refused.value)
    assert serving(port)  # nothing was run
