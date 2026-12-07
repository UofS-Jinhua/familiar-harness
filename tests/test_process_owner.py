"""Who owns a task, and whether that process still runs (eval-freeze-2, fix B).

Measured on WSL 2: psutil's start time of one process moved 2 s when the clock synced back 1 s, so a task's
own process, compared with the start time noted when it began, was taken for gone. On Linux the owner is now
the start in clock ticks since boot plus the boot id, read from ``/proc``, which no clock change touches.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from familiar import store
from familiar.processes import owner_alive, process_owner

LINUX = sys.platform.startswith("linux")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
# The three-part owner needs the boot id; where /proc/sys is hidden the two-part form is written instead.
TICKS = LINUX and os.access(BOOT_ID, os.R_OK)
SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]


def test_this_process_owns_its_tasks_and_is_alive():
    assert owner_alive(process_owner())
    assert store._owner() == process_owner()
    assert owner_alive(store._owner())


def test_a_child_is_alive_while_it_runs_and_gone_after():
    child = subprocess.Popen(SLEEPER)
    try:
        owner = process_owner(child.pid)
        assert owner_alive(owner)
    finally:
        child.kill()
        child.wait()
    assert not owner_alive(owner)


def test_a_reused_pid_with_another_start_is_not_the_owner():
    pid, _, rest = process_owner().partition(":")
    start, _, boot = rest.partition(":")
    assert not owner_alive(f"{pid}:{int(start) + 5000}" + (f":{boot}" if boot else ""))
    assert not owner_alive("not-a-pid:1")
    assert not owner_alive("")


def test_an_owner_in_the_two_part_form_is_read_as_before():
    """Rows written before this change, and every row on Windows and macOS: psutil's start within 1 s."""
    assert owner_alive(f"{os.getpid()}:{int(psutil.Process().create_time())}")


@pytest.mark.skipif(not TICKS, reason="clock ticks and the boot id are the Linux owner")
def test_on_linux_the_owner_is_the_start_in_clock_ticks_and_the_boot():
    fields = Path("/proc/self/stat").read_text().rsplit(")", 1)[-1].split()
    boot = BOOT_ID.read_text().strip()
    assert process_owner() == f"{os.getpid()}:{fields[19]}:{boot}"
    assert not owner_alive(f"{os.getpid()}:{int(fields[19]) + 1}:{boot}")  # exact, no allowance
    assert not owner_alive(f"{os.getpid()}:{fields[19]}:00000000-0000-0000-0000-000000000000")  # another boot


@pytest.mark.skipif(not TICKS, reason="a zombie is told apart by the Linux owner's /proc state")
def test_on_linux_a_zombie_is_not_alive():
    child = subprocess.Popen(SLEEPER)
    owner = process_owner(child.pid)
    child.kill()
    deadline = time.monotonic() + 10
    while psutil.Process(child.pid).status() != psutil.STATUS_ZOMBIE and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        assert psutil.Process(child.pid).status() == psutil.STATUS_ZOMBIE  # killed, not yet waited for
        assert not owner_alive(owner)
    finally:
        child.wait()


@pytest.mark.skipif(not LINUX, reason="prctl names a Linux process")
def test_on_linux_a_name_with_spaces_and_parentheses_is_read_right():
    code = ("import ctypes, time; ctypes.CDLL(None).prctl(15, b'a) b (c', 0, 0, 0); "
            "print('named', flush=True); time.sleep(60)")
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "named"
        assert "a) b (c" in Path(f"/proc/{child.pid}/stat").read_text()
        owner = process_owner(child.pid)
        assert owner_alive(owner)
    finally:
        child.kill()
        child.wait()
    assert not owner_alive(owner)
