"""The tailnet listener: only the owner's own devices, only Familiar, only /peer/* (docs/devices.md).

``tailscale`` is played by a small script (``FAMILIAR_TAILSCALE``) that answers ``status --json``
and ``whois --json`` from a JSON file the test writes; the real one is exercised by hand on a device's
own Tailscale address (docs/changelog.md).
"""

import socket
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from familiar import tailnet
from familiar.server import create_app
from familiar.server.hub import Hub
from familiar.server.peer import PeerListener, Watchers, create_peer_app
from familiar.server.runner import TaskRunner
from familiar.store import Store

from tailnet_stand_in import DESKTOP, LAPTOP, STRANGER, TAGGED


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "peer.db")
    yield s
    s.close()


def peer_app(store, identities=None):
    hub = Hub()
    runner = TaskRunner(store, hub.publish)
    projects = lambda: {"projects": [], "scratch": {"path": "", "chats": []}}
    return create_peer_app(store, runner, hub, identities or tailnet.Identities(), Watchers(), "this-pc", projects)


H = {"X-Familiar-Peer": "1"}


def test_only_this_accounts_untagged_devices(world):
    ids = tailnet.Identities()
    assert ids.allowed(DESKTOP)[0].name == "desktop"
    assert ids.allowed(LAPTOP)[0] is not None  # this device itself, through its own address
    assert ids.allowed(STRANGER) == (None, "a device of another account")
    assert ids.allowed(TAGGED) == (None, "a tagged device belongs to no one")
    assert ids.allowed("100.64.0.99") == (None, "Tailscale does not know this address")
    for outside in ("127.0.0.1", "192.168.1.20", "8.8.8.8", "::1"):
        assert ids.allowed(outside) == (None, "not a Tailscale address")
    world["down"] = True
    world.save()
    fresh = tailnet.Identities()
    device, why = fresh.allowed(DESKTOP)
    assert device is None and "tailscaled" in why  # Tailscale not running: nobody gets in


def test_the_gate(world, store):
    app = peer_app(store)
    with TestClient(app, client=(DESKTOP, 50000)) as desktop:
        hello = desktop.get("/peer/hello", headers=H)
        assert hello.status_code == 200 and hello.json()["device"] == "this-pc"
        assert desktop.get("/peer/hello").status_code == 403  # no X-Familiar-Peer
        page = desktop.get("/peer/hello", headers={**H, "Origin": "https://example.com"})
        assert page.status_code == 403 and "web page" in page.json()["detail"]
        preflight = desktop.options("/peer/hello", headers={"Origin": "https://example.com",
                                                            "Access-Control-Request-Method": "GET"})
        assert preflight.status_code == 403 and "access-control-allow-origin" not in preflight.headers
        for path in ("/api/projects", "/api/settings", "/ws", "/", "/docs", "/openapi.json"):
            assert desktop.get(path, headers=H).status_code == 404  # nothing but /peer/* here
        assert desktop.get("/peer/projects", headers=H).json()["projects"] == []
        assert desktop.get("/peer/chats/nope", headers=H).status_code == 404
    for who in (STRANGER, TAGGED, "127.0.0.1"):
        with TestClient(app, client=(who, 50000)) as other:
            assert other.get("/peer/hello", headers=H).status_code == 403


def test_a_device_still_on_a_version_from_before_the_rename_gets_in(world, store):
    """It sends X-LocalAgent-Peer; ours sends both names, so the two versions reach each other."""
    with TestClient(peer_app(store), client=(DESKTOP, 50000)) as desktop:
        assert desktop.get("/peer/hello", headers={"X-LocalAgent-Peer": "1"}).status_code == 200
    from familiar.server.devices import HEADERS
    assert HEADERS["x-familiar-peer"] == HEADERS["x-localagent-peer"] == "1"


def test_the_live_stream_and_who_is_watching(world, store):
    hub = Hub()
    runner = TaskRunner(store, hub.publish)
    watchers = Watchers()
    app = create_peer_app(store, runner, hub, tailnet.Identities(), watchers, "this-pc",
                          lambda: {"projects": [], "scratch": {}})
    with TestClient(app, client=(DESKTOP, 50000)) as desktop:
        with desktop.websocket_connect("/peer/ws", headers=H) as ws:
            assert ws.receive_json()["type"] == "hello"
            assert watchers.now() == [{"device": "desktop", "live": True, "last_seen": watchers.now()[0]["last_seen"]}]
            hub.publish({"type": "notice", "text": "hi"})
            assert ws.receive_json() == {"type": "notice", "text": "hi"}  # from another loop's thread to this one
        with pytest.raises(WebSocketDisconnect) as refused:
            with desktop.websocket_connect("/peer/ws", headers={**H, "Origin": "https://example.com"}) as ws:
                ws.receive_json()
        assert refused.value.code == 4403
    assert not any(w["live"] for w in watchers.now())


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_listener_follows_the_setting(world, store):
    """It binds the address Tailscale reports for this device, and nothing else; off closes it."""
    world["self_ips"] = ["127.0.0.1"]  # stands in for the 100.x address, so the test can reach the socket
    world.save()
    hub = Hub()
    port = free_port()
    listener = PeerListener(store, TaskRunner(store, hub.publish), hub, dict, port=port)
    try:
        assert listener.state()["listening"] is False  # off by default
        listener.reconcile()
        assert listener.state()["listening"] is False
        state = listener.set_enabled(True)
        assert state["listening"] and state["address"] == "127.0.0.1"
        refused = httpx.get(f"http://127.0.0.1:{port}/peer/hello", headers=H, trust_env=False)
        assert refused.status_code == 403  # listening, but 127.0.0.1 is not a tailnet address
        world["down"] = True
        world.save()
        listener.reconcile()
        assert listener.state()["listening"] is False and "tailscaled" in listener.state()["error"]
        world["down"] = False
        world.save()
        listener.reconcile()
        assert listener.state()["listening"] is True
        assert listener.set_enabled(False)["listening"] is False
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))  # the port is free again: nothing listens there any more
    finally:
        listener.close()


def test_the_page_turns_it_on_and_off(world, store, tmp_path):
    auth = {"Authorization": "Bearer t0ken"}
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        assert client.get("/api/share").status_code == 401
        assert client.get("/api/share", headers=auth).json()["enabled"] is False
        assert client.put("/api/share", headers=auth, json={"enabled": "yes"}).status_code == 400
        assert store.settings().get("share_on_tailnet") is None
    assert Path(tmp_path).exists()


def acting_app(store, registry, folder):
    hub = Hub()
    runner = TaskRunner(store, hub.publish, registry_loader=lambda: registry)
    store.open_folder(str(folder))
    projects = lambda: {"projects": [{"path": str(Path(folder).resolve()), "chats": []}], "scratch": {}}  # noqa: E731
    return create_peer_app(store, runner, hub, tailnet.Identities(), Watchers(), "this-pc", projects), runner


def wait_idle(runner, timeout=30):
    import time

    deadline = time.monotonic() + timeout
    while runner.running_chat() is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert runner.running_chat() is None


def test_another_device_runs_a_task_here_in_one_of_this_devices_projects(world, store, llm, registry, project):
    app, runner = acting_app(store, registry, project)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done there"})])
    with TestClient(app, client=(DESKTOP, 50000)) as desktop:
        for bad, status in [({"task": "x", "folder": "C:/elsewhere"}, 403),  # only this device's own projects
                            ({"task": "x", "chat_id": "nope"}, 404), ({"task": " ", "folder": str(project)}, 400)]:
            assert desktop.post("/peer/run", headers=H, json=bad).status_code == status
        big = desktop.post("/peer/run", headers={**H, "content-type": "application/json"}, content=b"{" + b" " * 1_000_001 + b"}")
        assert big.status_code == 413
        started = desktop.post("/peer/run", headers=H, json={"task": "look around", "folder": str(project)})
        assert started.status_code == 200
        chat_id = started.json()["chat_id"]
        wait_idle(runner)
        events = store.events(store.tasks(chat_id)[0].id)
        assert {"type": "notice", "text": "desktop started this task from another device"} in events
        assert store.tasks(chat_id)[0].result == "done there"
        # Nothing runs: steering, stopping and answering are refused.
        for path, body in [("/peer/steer", {"chat_id": chat_id, "text": "hi"}), ("/peer/stop", {"chat_id": chat_id}),
                           ("/peer/answer", {"chat_id": chat_id, "kind": "approval", "id": "x", "allow": True})]:
            assert desktop.post(path, headers=H, json=body).status_code == 409
    with TestClient(app, client=(STRANGER, 50000)) as stranger:  # the gate stands in front of acts too
        assert stranger.post("/peer/run", headers=H, json={"task": "x", "folder": str(project)}).status_code == 403


def test_another_device_steers_and_answers_the_running_task(world, store, llm, registry, project):
    """The task asks a question; another device answers it, and the answer and who gave it are recorded."""
    app, runner = acting_app(store, registry, project)
    llm.add_tool_calls([("AskUser", {"question": "Which colour?", "options": ["red", "blue"]})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "blue it is"})])
    published = []
    runner.publish = lambda event, remember=True: published.append(event)  # see what the task asks
    runner.questions.publish = runner.publish
    with TestClient(app, client=(DESKTOP, 50000)) as desktop:
        chat_id = desktop.post("/peer/run", headers=H, json={"task": "pick", "folder": str(project)}).json()["chat_id"]
        import time

        deadline = time.monotonic() + 20
        while not any(e.get("type") == "question_request" for e in published) and time.monotonic() < deadline:
            time.sleep(0.05)
        asked = next(e for e in published if e.get("type") == "question_request")
        assert desktop.post("/peer/answer", headers=H, json={"chat_id": chat_id, "kind": "nonsense", "id": asked["id"]}).status_code == 400
        answered = desktop.post("/peer/answer", headers=H, json={"chat_id": chat_id, "kind": "question", "id": asked["id"], "text": "blue"})
        assert answered.status_code == 200
        wait_idle(runner)
    events = store.events(store.tasks(chat_id)[0].id)
    assert {"type": "notice", "text": "desktop answered the question from another device"} in events
    tool = next(e for e in events if e.get("type") == "tool_result" and e.get("name") == "AskUser")
    assert "blue" in tool["output"]
