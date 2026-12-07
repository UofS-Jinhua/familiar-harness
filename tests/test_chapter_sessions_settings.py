"""The same setting reaches agents from real CLI, web and peer entry points."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from test_chapter_writing import manuscript, two_chapters

from familiar.agent.writing import DEFAULT_CHAPTER_SESSIONS
from familiar.server import create_app
from familiar.server.runner import RunRequest
from familiar.store import Store


def test_setting_default_and_boundary_values():
    assert RunRequest(".", "task").chapter_sessions == DEFAULT_CHAPTER_SESSIONS
    assert RunRequest(".", "task", chapter_sessions=None).chapter_sessions == DEFAULT_CHAPTER_SESSIONS
    assert RunRequest(".", "task", chapter_sessions=False).chapter_sessions is False


@pytest.mark.parametrize("enabled", [True, False])
def test_cli_reads_chapter_setting(llm, registry, project, enabled):
    from familiar.cli.main import main

    registry.save()
    manuscript(project)
    with closing(Store()) as store:
        store.save_settings({"chapter_sessions": enabled})
    two_chapters(llm)
    assert main(["run", "-w", str(project), "--mode", "write", "--yes", "Write two chapters"]) == 0
    with closing(Store()) as store:
        task = store.finished_tasks(work_dir=project)[-1]
        assert task.sessions == (3 if enabled else 1)


@pytest.mark.parametrize("enabled", [True, False])
def test_web_request_carries_chapter_setting(llm, registry, project, tmp_path, enabled):
    from test_server import wait_for

    registry.save()
    manuscript(project)
    two_chapters(llm)
    with closing(Store(tmp_path / "web.db")) as store:
        with TestClient(create_app("token", store=store, static_dir=None)) as client:
            with client.websocket_connect("/ws?token=token") as ws:
                ws.receive_json()
                ws.send_json({"type": "run", "work_dir": str(project), "task": "Write two chapters", "mode": "write",
                              "chapter_sessions": enabled, "max_sessions": 1})
                ended, _ = wait_for(ws, "task_finished")
                assert ended["success"]
        assert store.finished_tasks(work_dir=project)[-1].sessions == (3 if enabled else 1)


@pytest.mark.parametrize("enabled", [True, False])
def test_peer_uses_own_chapter_setting(world, llm, registry, project, tmp_path, enabled):
    from test_peer import DESKTOP, H, acting_app, wait_idle

    manuscript(project)
    two_chapters(llm)
    llm.add_text("Writing chapters")  # the peer's new chat title
    with closing(Store(tmp_path / "peer.db")) as store:
        store.save_settings({"chapter_sessions": enabled, "agent_mode": "write"})
        app, runner = acting_app(store, registry, project)
        with TestClient(app, client=(DESKTOP, 50000)) as client:
            response = client.post("/peer/run", headers=H, json={"folder": str(project), "task": "Write two chapters"})
            assert response.status_code == 200
            wait_idle(runner)
        assert store.finished_tasks(work_dir=project)[-1].sessions == (3 if enabled else 1)
