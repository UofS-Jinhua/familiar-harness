"""The viewing side: listing the owner's sharing devices and fetching from them through this server.

"Another device" is a real HTTP and WebSocket server on 127.0.0.1 that answers like a tailnet listener
and records what it was sent; the stand-in tailscale (tailnet_stand_in) lists it as one of this
account's devices.
"""

import socket
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from tailnet_stand_in import ME, OTHER

from familiar.server import create_app
from familiar.server import devices as devices_module
from familiar.store import Store


class OtherDevice:
    """A Familiar elsewhere, as far as its /peer/* answers go."""

    def __init__(self):
        self.requests: list[dict[str, str]] = []
        app = FastAPI()
        seen = self.requests

        @app.get("/peer/hello")
        def hello(request: Request):
            seen.append(dict(request.headers))
            return {"device": "desktop", "version": "9.9", "state": {"busy": True}}

        @app.get("/peer/projects")
        def projects(request: Request):
            seen.append(dict(request.headers))
            return {"projects": [{"path": "D:/work/shop", "chats": [{"id": "c1", "title": "fix the cart", "running": "here"}]}],
                    "scratch": {"path": "", "chats": []}}

        @app.get("/peer/chats/{chat_id}")
        def chat(chat_id: str, request: Request):
            seen.append(dict(request.headers))
            return {"chat": {"id": chat_id}, "tasks": [{"id": "t1", "events": [{"type": "task_start"}]}]}

        @app.post("/peer/{act}")
        async def act(act: str, request: Request):
            seen.append({**dict(request.headers), "act": act, "body": await request.json()})
            return {"chat_id": "c9"} if act == "run" else {"ok": True}

        @app.websocket("/peer/ws")
        async def events(websocket: WebSocket):
            seen.append(dict(websocket.headers))
            await websocket.accept()
            await websocket.send_json({"type": "hello", "device": "desktop", "backlog": []})
            await websocket.send_json({"type": "content_delta", "chat_id": "c1", "text": "working"})
            await websocket.receive_text()

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning"))
        threading.Thread(target=self.server.run, daemon=True).start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.05)

    def close(self):
        self.server.should_exit = True


@pytest.fixture
def other(world, monkeypatch):
    device = OtherDevice()
    monkeypatch.setattr(devices_module, "PEER_PORT", device.port)
    world["peers"] = [
        {"name": "desktop", "address": "127.0.0.1", "user": ME},  # this account's: it is asked
        {"name": "phone", "address": "100.64.0.9", "user": ME, "online": False},  # offline: not asked
        {"name": "someone", "address": "100.64.0.8", "user": OTHER},  # another account's: never listed
        {"name": "server", "address": "100.64.0.7", "user": ME, "tags": ["tag:server"]},  # tagged: never listed
    ]
    world.save()
    yield device
    device.close()


@pytest.fixture
def client(tmp_path, other):
    store = Store(tmp_path / "view.db")
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as c:
        yield c
    store.close()


AUTH = {"Authorization": "Bearer t0ken"}


def test_only_this_accounts_online_devices_are_asked(other):
    listing = devices_module.Devices().listing()
    assert listing["error"] == ""
    assert [(d["name"], d["sharing"], d.get("busy")) for d in listing["devices"]] == [("desktop", True, True)]
    sent = other.requests[-1]
    assert sent.get("x-familiar-peer") == "1" and "origin" not in sent  # what the listener asks of a Familiar


def test_the_page_reads_another_device_through_this_server(client, other):
    assert client.get("/api/devices").status_code == 401
    assert client.get("/api/devices", headers=AUTH).json()["devices"][0]["name"] == "desktop"
    projects = client.get("/api/devices/127.0.0.1/projects", headers=AUTH).json()
    assert projects["projects"][0]["chats"][0]["running"] == "here"
    chat = client.get("/api/devices/127.0.0.1/chats/c1", headers=AUTH).json()
    assert chat["tasks"][0]["events"] == [{"type": "task_start"}]
    assert all(r.get("x-familiar-peer") == "1" and "origin" not in r for r in other.requests)

    before = len(other.requests)
    for made_up in ("100.64.0.8", "100.64.0.7", "10.0.0.5", "example.com"):  # another account's, tagged, not Tailscale's
        assert client.get(f"/api/devices/{made_up}/projects", headers=AUTH).status_code == 502
    assert len(other.requests) == before  # nothing was sent anywhere


def test_the_live_stream_is_relayed(client, other):
    with client.websocket_connect("/ws/device?token=t0ken&address=127.0.0.1") as ws:
        assert ws.receive_json()["type"] == "hello"
        assert ws.receive_json() == {"type": "content_delta", "chat_id": "c1", "text": "working"}
    assert other.requests[-1].get("x-familiar-peer") == "1" and "origin" not in other.requests[-1]
    for bad in ("/ws/device?token=wrong&address=127.0.0.1", "/ws/device?token=t0ken&address=100.64.0.8"):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(bad) as ws:
                ws.receive_json()


def test_tailscale_down_says_so(client, world, other):
    world["down"] = True
    world.save()
    listing = client.get("/api/devices", headers=AUTH).json()
    assert listing["devices"] == [] and "tailscaled" in listing["error"]


def test_acts_are_passed_on_with_their_own_fields_only(client, other):
    run = client.post("/api/devices/127.0.0.1/run", headers=AUTH,
                      json={"folder": "D:/work/shop", "task": "fix it", "work_dir": "C:/Windows", "isolate": False})
    assert run.json() == {"chat_id": "c9"}
    sent = other.requests[-1]
    assert sent["act"] == "run" and sent["body"] == {"folder": "D:/work/shop", "task": "fix it"}  # nothing else
    assert sent.get("x-familiar-peer") == "1" and "origin" not in sent
    client.post("/api/devices/127.0.0.1/answer", headers=AUTH,
                json={"chat_id": "c1", "kind": "approval", "id": "a1", "allow": True, "command": "rm -rf /"})
    assert other.requests[-1]["body"] == {"chat_id": "c1", "kind": "approval", "id": "a1", "allow": True}
    assert client.post("/api/devices/127.0.0.1/settings", headers=AUTH, json={}).status_code == 404
    before = len(other.requests)
    assert client.post("/api/devices/100.64.0.8/run", headers=AUTH, json={"task": "x"}).status_code == 502
    assert len(other.requests) == before
