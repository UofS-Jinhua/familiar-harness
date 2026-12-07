"""The processes Familiar's tasks started that are still running, and stopping them by hand.

A task's commands run with labels in their environment (``FAMILIAR_TASK``, ``FAMILIAR_CHAT``,
``FAMILIAR_FOLDER``, ``FAMILIAR_OWNER``: see ``procutil.Background.labels``), and every process
they start inherits them. Finding them means reading other processes' environments, which ``psutil``
does on Windows, Linux and macOS alike; only the current user's processes are read (0.2 s for ~400
processes on the development laptop).

A task stops what it left running when it ends, and on Windows its job object takes it along if
Familiar itself dies. What remains to list is what runs *now*: a dev server of the task in progress,
something that escaped (``setsid``, a daemon), or what a crashed Familiar left on Linux -- such a
process is ``orphaned`` (the Familiar that started it, ``FAMILIAR_OWNER``, is gone).

Only labelled processes are ever stopped: a pid from the page is looked up again and must carry the
labels, so the endpoint cannot be used to kill anything else.
"""

import os
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import psutil

TASK, CHAT, FOLDER, OWNER = "FAMILIAR_TASK", "FAMILIAR_CHAT", "FAMILIAR_FOLDER", "FAMILIAR_OWNER"
MAX_COMMAND_CHARS = 300
# Windows gives every console program a console host, which inherits the labels; it is no process of the
# task's and ends with it, so the list leaves it out.
HIDDEN = frozenset({"conhost.exe"})
STOP_GRACE = 3.0  # seconds between asking to end and killing


def _proc_stat(pid: int) -> list[str] | None:
    """The fields of ``/proc/<pid>/stat`` after the command name, or ``None`` when there is no such process.

    The name is in parentheses and may itself hold spaces and ``)``, so the line is split after its last
    ``)``: ``fields[0]`` is the state, ``fields[19]`` the start time in clock ticks since boot. A file that
    cannot be read for another reason (``hidepid``, permissions) raises: that says nothing about the process.
    """
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = text.rsplit(")", 1)[-1].split()
    return fields if len(fields) > 19 else None


def _boot_id() -> str | None:
    """This boot of the Linux kernel (clock ticks start again at every boot), or ``None`` where ``/proc/sys``
    is hidden (``subset=pid``)."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None


def process_owner(pid: int | None = None) -> str:
    """A process as a task's owner.

    On Linux ``"<pid>:<start in clock ticks since boot>:<boot id>"``: psutil turns the ticks into a time
    through the boot time, which moves whenever the clock is set, so the same process gave different start
    times (measured on WSL 2: the clock synced back 1 s and the boot time moved 2 s, past the 1 s allowed,
    and a running task's own process was taken for gone). Elsewhere, and on a Linux whose boot id alone is
    hidden, ``"<pid>:<psutil start time in whole seconds>"``, as every system wrote before. psutil needs
    ``/proc/stat`` for that, so under a ``subset=pid`` mount, which hides it too, no owner can be given and no
    task created: Familiar needs a full ``/proc``. A pid alone may be reused after a reboot.
    """
    pid = os.getpid() if pid is None else pid
    boot = _boot_id() if sys.platform.startswith("linux") else None
    if boot is not None:
        fields = _proc_stat(pid)
        if fields is None:
            raise psutil.NoSuchProcess(pid)
        return f"{pid}:{fields[19]}:{boot}"
    return f"{pid}:{int(psutil.Process(pid).create_time())}"


def owner_alive(owner: str) -> bool:
    """Whether the Familiar process a task row names as its owner (``process_owner``) still runs.

    A three-part (Linux) owner is matched exactly on its start ticks and boot id; a zombie counts as gone,
    and where the boot id or the process's ``/proc`` entry exists but cannot be read the task counts as
    running, since ending it on that would be a guess. A process directory that is not there counts as gone,
    which under ``hidepid=2`` is also another user's live process: tasks are shared only by processes that
    see each other in ``/proc``. A two-part owner (any system, and Linux rows from before the ticks) is
    matched on psutil's start time within 1 s, as before.
    """
    pid, _, rest = owner.partition(":")
    started, _, boot = rest.partition(":")
    if not pid.isdigit() or not started.isdigit():
        return False
    if boot:
        if not sys.platform.startswith("linux"):
            return False
        now = _boot_id()
        if now is None:
            return True
        if boot != now:
            return False
        try:
            fields = _proc_stat(int(pid))
        except OSError:
            return True
        return fields is not None and fields[0] not in ("Z", "X") and fields[19] == started
    try:
        return abs(int(psutil.Process(int(pid)).create_time()) - int(started)) <= 1
    except psutil.Error:
        return False


ABANDONED = "Task interrupted: the Familiar process running it ended before it finished (a crash, or it was killed)."


def close_abandoned(store) -> list[str]:
    """Mark the tasks whose process is gone as ``interrupted``, so they stop looking like running ones (H33).

    Measured: a task whose ``fam run`` was killed stayed ``running`` with no end, and ``fam audit``, which
    reads finished tasks, never saw it. Run when the CLI or the server starts; returns the ids it ended.
    """
    ended = [task_id for task_id, _, owner in store.unfinished(top_level=False) if not owner_alive(owner)]
    for task_id in ended:
        store.mark_interrupted(task_id, ABANDONED, author_steps(store.events(task_id)))
    return ended


REVIEW_START = "You are reviewing another model's change"  # agent/review.py REVIEW_TASK, both kinds of review


def author_steps(events: list[dict[str, Any]]) -> int:
    """The steps a task's author took, as a finished task counts them: its fix passes in, its reviewers out.

    A reviewer's run is stored in the task's own events, from its ``task_start`` to its ``finish``.
    """
    steps, reviewing = 0, False
    for event in events:
        if event["type"] == "task_start":
            reviewing = str(event.get("task", "")).startswith(REVIEW_START)
        elif event["type"] == "finish" and reviewing:
            reviewing = False
        elif event["type"] == "step_start" and not reviewing:
            steps += 1
    return steps


def labels(task_id: str, chat_id: str, folder: str) -> dict[str, str]:
    """The environment a task's commands carry (``Background.labels``)."""
    return {TASK: task_id, CHAT: chat_id, FOLDER: folder, OWNER: str(os.getpid())}


@dataclass
class Running:
    """One labelled process."""

    pid: int
    parent: int  # 0 when its parent is not one of the labelled processes (it heads a tree in the list)
    name: str
    command: str
    cwd: str
    started: float
    task_id: str
    chat_id: str
    folder: str
    ports: list[int] = field(default_factory=list)  # TCP ports it listens on
    memory: int = 0  # resident bytes
    orphaned: bool = False  # the Familiar that started it has exited

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _me() -> str | None:
    try:
        return psutil.Process().username()
    except psutil.Error:
        return None


def _labelled(process: psutil.Process) -> dict[str, str] | None:
    try:
        env = process.environ()
    except (psutil.Error, OSError):
        return None
    return env if env.get(TASK) else None


def running(task_id: str = "", chat_id: str = "", folder: str = "", *,
            owner_pid: int | None = None) -> list[Running]:
    """The labelled processes alive now, oldest first; the filters narrow it (``folder`` compares as given)."""
    me, own = _me(), os.getpid()
    owner_filter = str(owner_pid) if owner_pid is not None else None
    found: dict[int, Running] = {}
    parents: dict[int, int] = {}
    for process in psutil.process_iter(["username", "ppid", "name"]):
        if process.pid == own or (me is not None and process.info.get("username") != me):
            continue
        if (process.info.get("name") or "").lower() in HIDDEN:
            continue
        env = _labelled(process)
        if env is None:
            continue
        if owner_filter is not None and env.get(OWNER) != owner_filter:
            continue
        if (task_id and env.get(TASK) != task_id) or (chat_id and env.get(CHAT) != chat_id) or (
                folder and os.path.normcase(env.get(FOLDER, "")) != os.path.normcase(folder)):
            continue
        try:
            with process.oneshot():
                command = " ".join(process.cmdline())
                cwd = _safe(process.cwd)
                started = process.create_time()
                memory = process.memory_info().rss
                ports = sorted({c.laddr.port for c in _safe(lambda p=process: p.net_connections(kind="tcp"), [])
                                if c.status == psutil.CONN_LISTEN and c.laddr})
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except psutil.AccessDenied:
            command, cwd, started, memory, ports = process.info.get("name") or "", "", 0.0, 0, []
        owner = env.get(OWNER, "")
        orphaned = not (owner.isdigit() and psutil.pid_exists(int(owner)))
        if command and len(command) > MAX_COMMAND_CHARS:
            command = command[:MAX_COMMAND_CHARS] + "…"
        found[process.pid] = Running(
            pid=process.pid, parent=0, name=process.info.get("name") or "", command=command, cwd=cwd or "",
            started=started, task_id=env.get(TASK, ""), chat_id=env.get(CHAT, ""), folder=env.get(FOLDER, ""),
            ports=ports, memory=memory, orphaned=orphaned)
        parents[process.pid] = int(process.info.get("ppid") or 0)
    for pid, item in found.items():
        item.parent = parents[pid] if parents[pid] in found else 0
    return sorted(found.values(), key=lambda r: (r.started, r.pid))


def _safe(call, default: Any = "") -> Any:
    try:
        return call()
    except (psutil.Error, OSError):
        return default


def stop(pids: list[int]) -> list[int]:
    """End these processes and everything they started; return the pids that were labelled and are gone now.

    A pid that is not a labelled process is ignored, so nothing but what a task started can be stopped.
    """
    targets: dict[int, psutil.Process] = {}
    for pid in pids:
        try:
            process = psutil.Process(pid)
        except psutil.Error:
            continue
        if _labelled(process) is None:
            continue
        targets[pid] = process
        for child in _safe(lambda p=process: p.children(recursive=True), []):
            targets.setdefault(child.pid, child)
    names = {pid: (_safe(process.name) or "") for pid, process in targets.items()}  # read before they end
    for process in targets.values():
        _safe(process.terminate, None)
    _, alive = psutil.wait_procs(list(targets.values()), timeout=STOP_GRACE)
    for process in alive:
        _safe(process.kill, None)
    psutil.wait_procs(alive, timeout=STOP_GRACE)
    shown = [pid for pid in targets if names[pid].lower() not in HIDDEN]
    return sorted(pid for pid in shown if not psutil.pid_exists(pid) or _gone(targets[pid]))


def _gone(process: psutil.Process) -> bool:
    try:
        return process.status() == psutil.STATUS_ZOMBIE
    except psutil.Error:
        return True


def stop_matching(task_id: str = "", chat_id: str = "", folder: str = "") -> list[int]:
    """Stop every labelled process the filters select (all of them when none is given)."""
    return stop([r.pid for r in running(task_id, chat_id, folder)])


def uptime(item: Running) -> float:
    return max(0.0, time.time() - item.started) if item.started else 0.0
