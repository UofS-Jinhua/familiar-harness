"""The desktop pet: the state it shows follows the task's events; its art comes from a folder of pets."""

import json
import random
import sys
import time

import pytest
from fastapi.testclient import TestClient

from familiar.server import create_app
from familiar.server.pet import (CODING, DONE, FAILED, FIDGET, IDLE, IDLE_GAP, MIN_SHOW, SHOW_RESULT_FOR, SLEEP,
                                   SLEEP_AFTER, STRETCH, THINKING, WAITING, WALK, WALK_FOR, PetTracker, family)
from familiar.store import Store

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(llm, registry, tmp_path):
    registry.save()
    store = Store(tmp_path / "ui.db")
    with TestClient(create_app(TOKEN, store=store, static_dir=None)) as c:
        yield c
    store.close()


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def states(events):
    """The pet's states through *events*, without repeats (MIN_SHOW apart, so none is held back), and the tracker."""
    clock = Clock()
    tracker = PetTracker(clock)
    seen = []
    for event in events:
        clock.now += MIN_SHOW
        tracker.feed(event)
        state = tracker.snapshot()["state"]
        if not seen or seen[-1] != state:
            seen.append(state)
    return seen, tracker


def test_a_real_task_takes_the_pet_from_thinking_to_coding_to_done(client, llm, project):
    llm.add_tool_calls([("Write", {"file_path": "hello.txt", "content": "hi\n"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "created hello.txt"})])
    assert client.get("/api/pet", headers=AUTH).json()["state"] == IDLE
    seen = []
    with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
        ws.receive_json()
        ws.send_json({"type": "run", "work_dir": str(project), "task": "create hello.txt"})
        while not seen or seen[-1]["type"] != "task_finished":
            seen.append(ws.receive_json())
    assert states(seen)[0] == [THINKING, CODING, THINKING, DONE]
    pet = client.get("/api/pet", headers=AUTH).json()
    assert (pet["state"], pet["model"], pet["family"], pet["task"]) == (DONE, "test", None, "create hello.txt")


def test_the_result_shows_for_a_while_then_the_pet_rests():
    clock = Clock()
    tracker = PetTracker(clock)
    tracker.feed({"type": "task_started", "task": "x"})
    tracker.feed({"type": "task_finished", "success": False, "reason": "error"})
    assert tracker.snapshot()["state"] == FAILED
    tracker.feed({"type": "content_delta", "text": "late"})  # a straggler does not reopen the task
    clock.now += SHOW_RESULT_FOR - 1
    assert tracker.snapshot()["state"] == FAILED
    clock.now += 2
    assert tracker.snapshot()["state"] == IDLE


def test_waiting_for_the_user_and_being_stopped():
    events = [
        {"type": "task_started", "task": "x", "request": {"model": "qwen3.8-27b"}},
        {"type": "task_start", "model": "deepseek-flash", "provider": "deepseek"},
        {"type": "tool_call", "id": "1", "name": "Bash", "args": {}},
        {"type": "approval_request", "id": "a", "command": "rm -rf build"},
        {"type": "tool_output", "id": "1", "text": "..."},  # nothing moves while it waits for the answer
        {"type": "approval_resolved", "id": "a", "allowed": True},
        {"type": "question_request", "id": "q", "question": "Which one?"},
        {"type": "question_resolved", "id": "q", "answer": "A"},
        {"type": "task_finished", "success": False, "reason": "stopped"},
    ]
    tracker = PetTracker()
    tracker.feed(events[0])
    assert tracker.snapshot()["family"] == "qwen"  # the model picked in the UI, before the task says which
    seen, tracker = states(events)
    assert seen == [THINKING, CODING, WAITING, THINKING, WAITING, THINKING, IDLE]
    assert tracker.snapshot()["family"] == "deepseek"


def test_a_sub_agent_working_counts_but_its_finish_does_not_end_the_task():
    events = [
        {"type": "task_started", "task": "x"},
        {"type": "subtask_event", "event": {"type": "tool_call", "name": "Read"}},
        {"type": "subtask_event", "event": {"type": "finish", "success": True}},
        {"type": "subtask_event", "event": {"type": "reasoning_delta", "text": "hm"}},
    ]
    assert states(events)[0] == [THINKING, CODING, THINKING]


def test_coding_names_the_tool_and_each_busy_state_shows_for_a_moment():
    clock = Clock()
    tracker = PetTracker(clock)
    tracker.feed({"type": "task_started", "task": "x"})
    assert tracker.snapshot()["state"] == THINKING
    clock.now += MIN_SHOW
    tracker.feed({"type": "tool_call", "id": "1", "name": "Edit", "args": {}})
    assert (tracker.snapshot()["state"], tracker.snapshot()["tool"]) == (CODING, "Edit")
    tracker.feed({"type": "step_start", "step": 2})  # a fast model: the tool took no time
    assert tracker.snapshot()["state"] == CODING
    clock.now += MIN_SHOW
    assert (tracker.snapshot()["state"], tracker.snapshot()["tool"]) == (THINKING, "")
    tracker.feed({"type": "approval_request", "id": "a"})  # the user is needed: no waiting for that
    assert tracker.snapshot()["state"] == WAITING


def test_the_resting_pet_acts_now_and_then_and_dozes_off_until_poked():
    clock = Clock()
    tracker = PetTracker(clock, random.Random(7))
    assert tracker.snapshot()["act"] == ""  # just came to rest: it stands a while first
    clock.now += IDLE_GAP[1]
    first = tracker.snapshot()["act"]
    assert first in (WALK, FIDGET, STRETCH)
    clock.now += WALK_FOR[1]  # longer than any act
    assert tracker.snapshot()["act"] == ""  # then stands again
    seen = {first}
    for _ in range(20):
        clock.now += IDLE_GAP[1]
        seen.add(tracker.snapshot()["act"])
        clock.now += WALK_FOR[1]
        tracker.snapshot()
        tracker.poke()  # keeps it from falling asleep
        tracker.snapshot()
    assert seen >= {WALK, FIDGET, STRETCH}

    clock.now += SLEEP_AFTER
    assert tracker.snapshot()["act"] == SLEEP
    clock.now += 3600
    assert tracker.snapshot()["act"] == SLEEP  # it sleeps on
    tracker.poke()
    assert tracker.snapshot()["act"] == ""  # awake, and the wait starts over
    clock.now += SLEEP_AFTER
    assert tracker.snapshot()["act"] == SLEEP

    tracker.feed({"type": "task_started", "task": "x"})  # a task wakes it too
    assert (tracker.snapshot()["state"], tracker.snapshot()["act"]) == (THINKING, "")
    tracker.feed({"type": "task_finished", "success": True})
    clock.now += SHOW_RESULT_FOR
    assert (tracker.snapshot()["state"], tracker.snapshot()["act"]) == (IDLE, "")
    clock.now += SLEEP_AFTER - 1
    assert tracker.snapshot()["act"] != SLEEP  # the doze counts from the end of the task


@pytest.mark.parametrize("names, expected", [
    (("deepseek-flash", "deepseek"), "deepseek"),
    (("qwen3.8-27b", "lmstudio"), "qwen"),
    (("local-27b", "qwen-a100"), "qwen"),
    (("sonnet", "anthropic"), "claude"),
    (("claude-opus-5-5", ""), "claude"),
    (("gpt-5", "openai"), "gpt"),
    (("o3", "proxy"), "gpt"),
    (("gemini-2.5-pro", "gemini"), "gemini"),
    (("gemma-3-27b", "lmstudio"), "gemini"),
    (("mistral-small", "lmstudio"), None),
    (("test", "scripted"), None),
])
def test_the_model_picks_the_character(names, expected):
    assert family(*names) == expected


def make_pet(root, name, meta=None, sheet="spritesheet.png"):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / sheet).write_bytes(f"sheet of {name}".encode())
    if meta is not None:
        (folder / "pet.json").write_text(json.dumps(meta), encoding="utf-8")
    return folder


def test_pets_come_from_the_folder_the_user_picked(client, tmp_path):
    pets = tmp_path / "pets"
    make_pet(pets, "whale", {"name": "Whale", "family": "deepseek"}, sheet="spritesheet.webp")
    make_pet(pets, "qwen-girl", {"name": "Fan", "rows": {"idle": {"row": 2, "durations": [100, 100]}, "bogus": {}}})
    make_pet(pets, "claude")
    (pets / "notes").mkdir()  # no sheet: not a pet
    client.put("/api/settings", json={"pet_dir": str(pets), "pet_default": "claude"}, headers=AUTH)

    listing = client.get("/api/pets", headers=AUTH).json()
    assert listing["enabled"] is True and listing["folder"] == str(pets)
    by_id = {p["id"]: p for p in listing["pets"]}
    assert set(by_id) == {"whale", "qwen-girl", "claude"}
    assert (by_id["whale"]["name"], by_id["whale"]["family"]) == ("Whale", "deepseek")
    assert (by_id["qwen-girl"]["family"], by_id["claude"]["family"]) == ("qwen", "claude")  # from the folder name
    assert by_id["qwen-girl"]["rows"]["idle"] == {"row": 2, "durations": [100, 100]}
    assert "bogus" not in by_id["qwen-girl"]["rows"] and by_id["qwen-girl"]["rows"]["done"]["row"] == 4

    current = client.get("/api/pet", headers=AUTH).json()
    assert current["pet"]["id"] == "claude"  # no task yet, no family: the default pet
    sheet = client.get(current["pet"]["sheet"], headers=AUTH)
    assert sheet.status_code == 200 and sheet.content == b"sheet of claude"
    assert client.get(current["pet"]["sheet"]).status_code == 401
    assert client.get("/api/pet/sheet/nobody", headers=AUTH).status_code == 404

    client.app.state.pet.feed({"type": "task_start", "model": "deepseek-flash", "provider": "deepseek"})
    assert client.get("/api/pet", headers=AUTH).json()["pet"]["id"] == "whale"
    client.put("/api/settings", json={"pet_enabled": False}, headers=AUTH)
    assert client.get("/api/pet", headers=AUTH).json()["enabled"] is False


def test_a_pet_has_the_rows_its_pet_json_lists_and_can_be_poked(client, tmp_path):
    pets = tmp_path / "pets"
    make_pet(pets, "ours", {"family": "claude", "states": ["idle", "running", "review", "stretch", "sleep"]})
    make_pet(pets, "codex")  # a Codex pet: its nine rows, none of ours
    client.put("/api/settings", json={"pet_dir": str(pets)}, headers=AUTH)
    by_id = {p["id"]: p for p in client.get("/api/pets", headers=AUTH).json()["pets"]}
    assert set(by_id["ours"]["rows"]) == {IDLE, CODING, THINKING, STRETCH, SLEEP}
    assert set(by_id["codex"]["rows"]) == {IDLE, "running-right", "running-left", "waving", DONE, FAILED, WAITING,
                                           CODING, THINKING}
    assert client.post("/api/pet/poke", headers=AUTH).json() == {"ok": True}
    assert client.post("/api/pet/poke").status_code == 401


def test_without_pets_the_page_gets_none(client, tmp_path):
    (tmp_path / "empty").mkdir()
    client.put("/api/settings", json={"pet_dir": str(tmp_path / "empty")}, headers=AUTH)
    assert client.get("/api/pet", headers=AUTH).json()["pet"] is None
    assert client.get("/api/pets", headers=AUTH).json()["pets"] == []


@pytest.mark.skipif(sys.platform != "win32", reason="the native pet window is Windows only")
def test_the_windows_pet_window_shows_draws_and_hides(tmp_path):
    pytest.importorskip("clr")  # pythonnet, which pywebview brings on Windows
    import ctypes
    from ctypes import wintypes

    from familiar.server.pet import ROWS
    from familiar.server.petwin import ICON, NativePet, per_monitor_dpi

    pet = {"id": "icon", "name": "Icon", "family": "qwen", "sheet": ICON, "cell": [192, 208], "rows": ROWS}
    tracker = PetTracker()
    tracker.feed({"type": "task_started", "task": "x"})
    tracker.feed({"type": "tool_call", "name": "Bash"})
    opened = []
    window = NativePet(lambda: (tracker.snapshot(), pet), lambda: opened.append(True), position=[-99999, -99999])
    user32 = ctypes.windll.user32
    per_monitor_dpi(user32)  # measure in the same (physical) pixels the window uses
    hwnd = user32.FindWindowW("FamiliarPet", None)
    try:
        window.show()
        for _ in range(50):
            if user32.IsWindowVisible(hwnd):
                break
            time.sleep(0.1)
        assert user32.IsWindowVisible(hwnd)
        assert user32.GetWindowLongW(hwnd, -20) & 0x80000  # WS_EX_LAYERED: per-pixel alpha
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        scale = user32.GetDpiForWindow(hwnd) / 96
        assert rect.right - rect.left == round(192 * 0.8 * scale)
        assert window.position()[0] > -99999  # an off-screen place falls back to the corner of the screen
        window.hide()
        for _ in range(50):
            if not user32.IsWindowVisible(hwnd):
                break
            time.sleep(0.1)
        assert not user32.IsWindowVisible(hwnd)
    finally:
        window.close()


@pytest.mark.skipif(sys.platform != "win32", reason="the native pet window is Windows only")
def test_the_windows_pet_walks_reacts_to_a_click_and_remembers_where_it_was_carried():
    pytest.importorskip("clr")
    import ctypes
    from ctypes import wintypes

    from familiar.server.pet import ROWS
    from familiar.server.petwin import ICON, WM_EXITSIZEMOVE, WM_MOVING, WM_NCLBUTTONDOWN, NativePet, per_monitor_dpi

    def wait(check) -> None:
        for _ in range(50):
            if check():
                return
            time.sleep(0.1)
        raise AssertionError("timed out")

    user32 = ctypes.windll.user32
    per_monitor_dpi(user32)  # the window's (physical) pixels
    wait(lambda: not user32.FindWindowW("FamiliarPet", None))  # another test's window closes asynchronously
    pet = {"id": "icon", "name": "Icon", "family": "", "sheet": ICON, "cell": [192, 208], "rows": ROWS}
    now = {"state": IDLE, "act": "", "tool": ""}
    pokes = []
    window = NativePet(lambda: (now, pet), lambda: None, on_poke=lambda: pokes.append(True))
    hwnd = user32.FindWindowW("FamiliarPet", None)

    def left() -> int:
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        return rect.left

    try:
        window.show()
        wait(lambda: user32.IsWindowVisible(hwnd))
        home = window.position()
        now["act"] = WALK
        wait(lambda: abs(left() - home[0]) > 10)  # it walks (either way)
        assert window.position() == home  # still remembered where the user left it
        now["act"] = ""

        user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, 2, 0)  # the button is not down: the system does not move it
        assert pokes == [True]  # a click
        user32.SendMessageW(hwnd, WM_MOVING, 0, ctypes.byref(wintypes.RECT()))  # carried ... (it carries a RECT)
        user32.SetWindowPos(hwnd, None, home[0] - 40, home[1] - 30, 0, 0, 0x0001 | 0x0004 | 0x0010)
        user32.SendMessageW(hwnd, WM_EXITSIZEMOVE, 0, 0)  # ... and put down
        assert pokes == [True, True]
        assert window.position() == [home[0] - 40, home[1] - 30]
    finally:
        window.close()


def test_a_switched_setting_reaches_every_page_and_the_desktop_app(client):
    heard = []
    client.app.state.settings_listeners.append(heard.append)
    with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
        ws.receive_json()  # hello
        client.put("/api/settings", json={"pet_enabled": False}, headers=AUTH)
        event = ws.receive_json()
    assert event == {"type": "settings", "values": {"pet_enabled": False}}
    assert heard == [{"pet_enabled": False}]
    assert client.get("/api/pet", headers=AUTH).json()["enabled"] is False


@pytest.mark.skipif(sys.platform != "win32", reason="the tray icon is Windows only")
def test_the_windows_tray_icon_comes_and_goes():
    import ctypes

    from familiar.server.desktop import ICON
    from familiar.server.tray import Tray

    tray = Tray(ICON, lambda: None, lambda: None, lambda: True, lambda: None)
    user32 = ctypes.windll.user32
    try:
        assert tray.active  # Shell_NotifyIcon took the icon
        assert user32.FindWindowW("FamiliarTray", None)
    finally:
        tray.close()
    for _ in range(50):
        if not tray.active:
            break
        time.sleep(0.1)
    assert not tray.active and not user32.FindWindowW("FamiliarTray", None)
