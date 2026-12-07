"""File-manager actions against real paths, git, HTTP and a recording executable; no mocks."""

import json
import shlex
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest

from familiar.attachments import AttachmentStore
from familiar.memory import user_memory_path
from familiar.cli.main import main
from familiar.config import chat_dir, home_dir, scratch_dir
from familiar.procutil import quiet
from familiar.reveal import command
from familiar.server import create_app
from familiar.store import Store
from familiar.worktree import manager as wm

from tailnet_stand_in import DESKTOP
from test_peer import peer_app


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    script = tmp_path / "record args.py"
    log = tmp_path / "arguments.json"
    script.write_text("import json, pathlib, sys\npathlib.Path(sys.argv[1]).write_text("
                      "json.dumps(sys.argv[2:]), encoding='utf-8')\n", encoding="utf-8")
    args = [sys.executable, str(script), str(log)]
    value = subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)
    monkeypatch.setenv("FAMILIAR_FILE_MANAGER", value)
    return log, value


@pytest.fixture
def ui(tmp_path, recorder):
    store = Store(tmp_path / "state.db")
    attachments = AttachmentStore(tmp_path / "attachments")
    app = create_app("ui-token", store=store, attachments=attachments, static_dir=None)
    headers = {"Authorization": "Bearer ui-token", "X-Familiar-Local": app.state.local_token}
    with TestClient(app, client=("127.0.0.1", 12345)) as client:
        yield client, store, attachments, headers
    store.close()


def expected(path):
    if path.is_dir():
        return [str(path)]
    return [f"/select,{path}"] if sys.platform == "win32" else ["-R", str(path)] if sys.platform == "darwin" else [str(path.parent)]


def test_user_memory_file_without_allowing_the_home_directory(ui, recorder):
    client, _, _, auth = ui
    path = user_memory_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Memory\n", encoding="utf-8")
    assert client.post("/api/reveal", headers=auth, json={"path": str(path)}).status_code == 200
    assert json.loads(recorder[0].read_text(encoding="utf-8")) == expected(path.resolve())
    assert client.post("/api/reveal", headers=auth, json={"path": str(path.parent)}).status_code == 403


def test_project_directory_and_unicode_file_arguments(ui, project, recorder):
    client, store, _, auth = ui
    store.open_folder(project)
    file = project / "图表 with spaces, & ;.svg"
    file.write_text("<svg/>", encoding="utf-8")
    for path in (project, file):
        response = client.post("/api/reveal", headers=auth, json={"path": str(path)})
        assert response.status_code == 200, response.text
        assert response.json()["path"] == str(path.resolve())
        assert json.loads(recorder[0].read_text(encoding="utf-8")) == expected(path.resolve())
    assert client.post("/api/reveal", headers=auth,
                       json={"path": file.name, "work_dir": str(project)}).status_code == 200


@pytest.mark.parametrize("platform,file_args", [("win32", "select"), ("darwin", "reveal"), ("linux", "parent")])
def test_platform_arguments(platform, file_args, project, monkeypatch):
    monkeypatch.delenv("FAMILIAR_FILE_MANAGER", raising=False)
    monkeypatch.delenv("LOCALAGENT_FILE_MANAGER", raising=False)
    file = project / "a.txt"
    file.write_bytes(b"file")
    prefix = "explorer.exe" if platform == "win32" else "open" if platform == "darwin" else "xdg-open"
    assert command(project, platform) == [prefix, str(project)]
    tail = [f"/select,{file}"] if file_args == "select" else ["-R", str(file)] if file_args == "reveal" else [str(project)]
    assert command(file, platform) == [prefix, *tail]


def test_all_known_roots_and_legacy_command(ui, project, recorder, monkeypatch):
    client, store, attachments, auth = ui
    monkeypatch.setenv("LOCALAGENT_FILE_MANAGER", recorder[1])
    monkeypatch.delenv("FAMILIAR_FILE_MANAGER")
    # No recent-list limit, and removing a row does not revoke an explicitly opened project.
    store.open_folder(project)
    store.forget_folder(project)
    for i in range(25):
        store.open_folder(project / str(i))
    chat = store.new_chat(chat_dir())
    own = chat_dir() / chat
    own.mkdir()
    saved = attachments.add(b"attachment", "document.txt", "text/plain")
    for path in (project, scratch_dir(), own, attachments.content_path(saved)):
        response = client.post("/api/reveal", headers=auth, json={"path": str(path)})
        assert response.status_code == 200, response.text
        assert json.loads(recorder[0].read_text(encoding="utf-8")) == expected(path.resolve())


@pytest.mark.parametrize("kind,status", [("outside", 403), ("missing", 404), ("traversal", 403),
                                          ("unknown-chat", 403), ("secrets", 403), ("url", 400), ("nul", 400),
                                          ("relative", 400), ("empty", 400)])
def test_refused_paths_never_launch(ui, project, tmp_path, recorder, kind, status):
    client, store, _, auth = ui
    store.open_folder(project)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    unknown = chat_dir() / "unknown"
    unknown.mkdir()
    secret = home_dir() / "secrets.env"
    secret.write_bytes(b"EXAMPLE_KEY=placeholder\n")
    path = {"outside": str(outside), "missing": str(project / "missing"),
            "traversal": str(project / ".." / "outside.txt"), "unknown-chat": str(unknown), "secrets": str(secret),
            "url": "https://example.com", "nul": "bad\0path", "relative": "relative.txt", "empty": ""}[kind]
    assert client.post("/api/reveal", headers=auth, json={"path": path}).status_code == status
    assert not recorder[0].exists()


@pytest.mark.parametrize("kind", ["no-ui-token", "wrong-ui-token", "no-local-token", "wrong-local-token", "peer", "legacy-peer"])
def test_authentication_and_peer_headers(ui, project, recorder, kind):
    client, store, _, auth = ui
    store.open_folder(project)
    headers = dict(auth)
    if kind == "no-ui-token":
        del headers["Authorization"]
    elif kind == "wrong-ui-token":
        headers["Authorization"] = "Bearer wrong"
    elif kind == "no-local-token":
        del headers["X-Familiar-Local"]
    elif kind == "wrong-local-token":
        headers["X-Familiar-Local"] = "wrong"
    else:
        headers["X-Familiar-Peer" if kind == "peer" else "X-LocalAgent-Peer"] = "1"
    response = client.post("/api/reveal", headers=headers, json={"path": str(project)})
    assert response.status_code == (401 if "ui-token" in kind else 403)
    assert not recorder[0].exists()


def test_state_does_not_expose_local_capability(ui, project, recorder):
    client, store, _, auth = ui
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/state", headers={"Authorization": auth["Authorization"]}).json()["reveal"] is False
    state = client.get("/api/state", headers=auth)
    assert state.json()["reveal"] is True
    assert auth["X-Familiar-Local"] not in state.text
    with TestClient(client.app, client=("192.0.2.10", 12345)) as remote:
        store.open_folder(project)
        assert remote.get("/api/state", headers=auth).json()["reveal"] is False
        assert remote.post("/api/reveal", headers=auth, json={"path": str(project)}).status_code == 403
    assert not recorder[0].exists()


def test_peer_listener_has_no_reveal(ui, world, project, recorder):
    _, store, _, auth = ui
    with TestClient(peer_app(store), client=(DESKTOP, 12345)) as peer:
        headers = {**auth, "X-Familiar-Peer": "1"}
        for path in ("/api/reveal", "/peer/reveal"):
            assert peer.post(path, headers=headers, json={"path": str(project)}).status_code == 404
    assert not recorder[0].exists()


def test_links_cannot_escape(ui, project, tmp_path, recorder):
    client, store, _, auth = ui
    store.open_folder(project)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_bytes(b"private")
    link = project / "linked"
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True, **quiet())
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        for path in (link, link / "private.txt"):
            assert client.post("/api/reveal", headers=auth, json={"path": str(path)}).status_code == 403
        assert not recorder[0].exists()
    finally:
        link.rmdir() if sys.platform == "win32" else link.unlink()


def test_chat_worktree_under_repository_parent(ui, project, recorder):
    client, store, _, auth = ui
    for args in [("init", "-q", "-b", "main"), ("config", "user.email", "test@example.com"),
                 ("config", "user.name", "Test")]:
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True, **quiet())
    sub = project / "subproject"
    sub.mkdir()
    (sub / "file.txt").write_bytes(b"baseline")
    subprocess.run(["git", "add", "."], cwd=project, check=True, capture_output=True, **quiet())
    subprocess.run(["git", "commit", "-qm", "Initial"], cwd=project, check=True, capture_output=True, **quiet())
    store.open_folder(sub)
    chat = store.new_chat(sub)
    wt = wm.prepare(sub, chat).worktree
    # Git is authoritative even before the display-only branch field has been filled in.
    try:
        file = wt.work_dir / "file.txt"
        response = client.post("/api/reveal", headers=auth, json={"path": "file.txt", "chat_id": chat})
        assert response.status_code == 200, response.text
        assert response.json()["path"] == str(file.resolve())
        assert json.loads(recorder[0].read_text(encoding="utf-8")) == expected(file.resolve())
        assert client.post("/api/reveal", headers=auth, json={"path": str(project)}).status_code == 403
    finally:
        wm.discard(wt)


def test_cli_open_and_failures(ui, project, recorder, monkeypatch):
    assert main(["open", "-w", str(project)]) == 0
    assert json.loads(recorder[0].read_text(encoding="utf-8")) == expected(project.resolve())
    assert main(["open", "-w", str(project / "missing")]) == 1
    client, store, _, auth = ui
    store.open_folder(project)
    monkeypatch.setenv("FAMILIAR_FILE_MANAGER", "nonexistent-file-manager-command")
    response = client.post("/api/reveal", headers=auth, json={"path": str(project)})
    assert response.status_code == 503 and "Could not start" in response.json()["detail"]
    assert main(["open", "-w", str(project)]) == 1


def test_invalid_configuration_and_process_exit(ui, project, recorder, monkeypatch):
    client, store, _, auth = ui
    store.open_folder(project)
    monkeypatch.setenv("FAMILIAR_FILE_MANAGER", '"unterminated')
    response = client.post("/api/reveal", headers=auth, json={"path": str(project)})
    assert response.status_code == 503 and "Invalid FAMILIAR_FILE_MANAGER" in response.json()["detail"]
    # The override may be an actual executable which reports a failure; do not report it as success.
    script = project / "failure.py"
    script.write_text("raise SystemExit(7)\n", encoding="utf-8")
    args = [sys.executable, str(script)]
    monkeypatch.setenv("FAMILIAR_FILE_MANAGER", subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args))
    response = client.post("/api/reveal", headers=auth, json={"path": str(project)})
    assert response.status_code == 503 and "code 7" in response.json()["detail"]
    assert not recorder[0].exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows extended-length path spelling")
def test_windows_extended_path(ui, project):
    client, store, _, auth = ui
    store.open_folder(project)
    response = client.post("/api/reveal", headers=auth, json={"path": "\\\\?\\" + str(project.resolve())})
    assert response.status_code == 200, response.text
