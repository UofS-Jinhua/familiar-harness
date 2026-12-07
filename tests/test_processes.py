"""What a task left running: found by the labels its commands carry, and stopped by hand."""

import os
import socket
import subprocess
import sys
import time

import psutil
import pytest
from starlette.testclient import TestClient

from familiar import processes
from familiar.agent import ChatSession
from familiar.procutil import Background, new_group
from familiar.server import create_app
from familiar.store import Store

# A parent that starts a child listening on a port, then both wait: a dev server and the shell that ran it.
TREE = """
import socket, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import socket, time\\ns = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); print(s.getsockname()[1], flush=True); time.sleep(600)"], stdout=sys.stdout)
time.sleep(600)
"""


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "ps.db")
    yield s
    s.close()


def start(env_labels: dict[str, str] | None, script: str = TREE) -> subprocess.Popen:
    env = {**os.environ, **(env_labels or {})}
    return subprocess.Popen([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE, text=True,
                            **new_group())


def wait_for(condition, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError("timed out")


@pytest.fixture
def started():
    procs: list[subprocess.Popen] = []
    yield procs
    for p in procs:  # whatever a failed test left
        for child in psutil.Process(p.pid).children(recursive=True) if psutil.pid_exists(p.pid) else []:
            child.kill()
        p.kill()


def test_a_labelled_tree_is_found_with_its_port_and_stopped_whole(started, tmp_path):
    folder = str(tmp_path / "shop")
    tree = start(processes.labels("task1", "chat1", folder))
    started.append(tree)
    port = int(tree.stdout.readline())
    found = wait_for(lambda: [p for p in processes.running(chat_id="chat1") if p.ports] and processes.running(chat_id="chat1"))
    by_pid = {p.pid: p for p in found}
    assert [p.pid for p in found if p.parent == 0] == [tree.pid]  # one tree, headed by what was started
    assert all(p.parent in by_pid for p in found if p.parent)  # (a venv's python.exe starts the real one)
    [server] = [p for p in found if p.ports]
    assert server.ports == [port] and server.task_id == "task1" and server.folder == folder and not server.orphaned
    assert "python" in server.command.lower() and server.memory > 0 and server.started > 0
    assert not any(p.name.lower() == "conhost.exe" for p in found)
    assert processes.running(chat_id="other") == [] and len(processes.running(folder=folder)) == len(found)

    stopped = processes.stop([tree.pid])
    assert tree.pid in stopped and server.pid in stopped  # what it started goes too
    assert processes.running(chat_id="chat1") == []
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))  # the port is free again


def test_nothing_unlabelled_is_listed_or_stopped(started):
    plain = start(None, "import time; time.sleep(600)")
    started.append(plain)
    time.sleep(0.5)
    assert all(p.pid != plain.pid for p in processes.running())
    assert processes.stop([plain.pid]) == []
    assert plain.poll() is None  # still running: a pid alone is not enough to stop something


def test_by_folder_and_orphans(started, tmp_path):
    mine = start(processes.labels("t1", "c1", str(tmp_path / "a")), "import time; time.sleep(600)")
    other = start({**processes.labels("t2", "c2", str(tmp_path / "b")), processes.OWNER: "999999999"},
                  "import time; time.sleep(600)")
    started += [mine, other]
    wait_for(lambda: processes.running(chat_id="c1") and processes.running(chat_id="c2"))
    assert all(p.orphaned for p in processes.running(chat_id="c2"))  # the Familiar that started it is gone
    assert not any(p.orphaned for p in processes.running(chat_id="c1"))
    owned = processes.running(owner_pid=os.getpid())
    assert mine.pid in {p.pid for p in owned}
    assert other.pid not in {p.pid for p in owned}
    assert other.pid in processes.stop_matching(folder=str(tmp_path / "b"))
    assert mine.poll() is None and wait_for(lambda: other.poll() is not None)


def test_a_tasks_commands_carry_its_labels(llm, registry, project, store):
    """Seen while the task runs (it stops them itself when it ends)."""
    seen: list[list[processes.Running]] = []
    script = "import time; time.sleep(600)"
    command = f'"{sys.executable}" -c "{script}" > /dev/null 2>&1 &'

    def watch(event):
        if event.get("type") == "tool_result" and event.get("name") == "Bash":
            seen.append(wait_for(lambda: processes.running(chat_id=session.chat_id)))

    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "started"})])
    session = ChatSession(registry, project, store=store, isolate=False, on_event=watch,
                          approver=lambda cmd, reason: cmd == command)
    session.chat_id = store.new_chat(str(project), title="t")
    session.run("start something in the background")
    assert seen and seen[0][0].folder == str(project) and seen[0][0].task_id == session.task_id
    assert processes.running(chat_id=session.chat_id) == []  # the task stopped it when it ended


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows'")
def test_on_windows_what_a_task_started_dies_with_familiar(started):
    from familiar.procutil import _kernel32

    background = Background()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], **new_group())
    started.append(child)
    job = background.adopt(child)
    background._handles.remove(job)
    _kernel32().CloseHandle(job)  # what the end of the Familiar process does
    assert wait_for(lambda: child.poll() is not None, timeout=10)


def test_the_page_lists_and_stops_only_labelled_processes(started, tmp_path, store):
    tree = start(processes.labels("t9", "c9", str(tmp_path)), "import time; time.sleep(600)")
    plain = start(None, "import time; time.sleep(600)")
    started += [tree, plain]
    auth = {"Authorization": "Bearer t0ken"}
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        assert client.get("/api/processes").status_code == 401
        listed = wait_for(lambda: client.get("/api/processes", headers=auth, params={"chat_id": "c9"}).json()["processes"])
        assert [p["pid"] for p in listed if not p["parent"]] == [tree.pid] and listed[0]["uptime"] >= 0
        assert client.post("/api/processes/stop", headers=auth, json={}).status_code == 400
        assert client.post("/api/processes/stop", headers=auth, json={"pids": [plain.pid]}).json()["stopped"] == []
        assert tree.pid in client.post("/api/processes/stop", headers=auth, json={"chat_id": "c9"}).json()["stopped"]
    assert plain.poll() is None


def test_a_task_another_familiar_runs_shows_as_running_elsewhere(tmp_path, store, started):
    """`fam run` in a terminal writes its task to the same database; the side bar marks that chat until it ends."""
    folder = tmp_path / "proj"
    folder.mkdir()
    db = tmp_path / "ps.db"
    other = subprocess.Popen([sys.executable, "-c", (
        "import sys, time\nfrom pathlib import Path\nfrom familiar.store import Store\n"
        f"s = Store(Path({str(db)!r})); c = s.new_chat({str(folder)!r}, title='cli'); s.add_task(c, 'x', 'm', {str(folder)!r})\n"
        "print(c, flush=True); time.sleep(600)")], stdout=subprocess.PIPE, text=True, **new_group())
    started.append(other)
    chat_id = other.stdout.readline().strip()
    store.open_folder(str(folder))  # the project is in the side bar
    auth = {"Authorization": "Bearer t0ken"}

    def state():
        projects = client.get("/api/projects", headers=auth).json()["projects"]
        return next((c["running"] for p in projects for c in p["chats"] if c["id"] == chat_id), None)

    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        assert state() == "elsewhere"
        for process in [*psutil.Process(other.pid).children(recursive=True), psutil.Process(other.pid)]:
            process.kill()  # (on Windows the venv's python.exe starts the real one, which owns the task)
        other.wait()
        wait_for(lambda: state() == "", timeout=10)
        assert state() == ""  # unfinished, but its Familiar is gone: a crash, not a running task
