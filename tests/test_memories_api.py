"""Settings memory management uses real files, git, Store and authenticated HTTP."""

from contextlib import closing

import pytest
from starlette.testclient import TestClient
from test_memory import commit_file, item, memory_repo  # noqa: F401

from familiar.memory import MAX_ITEM_CHARS, add_memory, memory_path, read_memory, read_user_memory, remember, user_memory_path
from familiar.server import create_app
from familiar.store import Store


@pytest.fixture
def api(project, tmp_path):
    with closing(Store(tmp_path / "state.db")) as store:
        store.open_folder(project)
        with TestClient(create_app("token", store=store, static_dir=None),
                        headers={"Authorization": "Bearer token"}) as client:
            yield client, store, {"folder": str(project)}


def test_list_source_dates_staleness_and_untruncated_entries(api, memory_repo):
    client, _, query = api
    remember(memory_repo, [item("Python developer", "user", "all"), item("Reply briefly", "preference")])
    add_memory(memory_repo, [item("Tests run with Makefile"), item("See other.txt", "pointer")])
    commit_file(memory_repo, "Makefile")
    with memory_path(memory_repo).open("a", encoding="utf-8") as stream:
        stream.write("\n## Handwritten heading\nKeep this explanation.\n- Old untagged fact\n- [pointer] Broken metadata <!-- familiar: bad date, files: missing -->\n")
    view = client.get("/api/memories", params=query).json()
    assert view["enabled"] and view["max_item_chars"] == MAX_ITEM_CHARS
    user, project = view["files"]
    assert user["path"] == str(user_memory_path()) and project["path"] == str(memory_path(memory_repo))
    assert project["name"] == memory_repo.name and user["exists"] and project["exists"]
    assert user["items"][0]["kept_at"] and not user["items"][0]["stale"]
    entries = {entry["text"]: entry for entry in project["items"]}
    assert len(entries) == 5
    assert entries["Tests run with Makefile"]["stale"]
    assert not entries["See other.txt"]["stale"]
    assert entries["Old untagged fact"]["kept_at"] == ""
    assert entries["Broken metadata"]["kept_at"] == "" and entries["Broken metadata"]["stale"]
    assert len(client.get("/api/memories").json()["files"]) == 1


def test_edit_delete_local_scope_and_add_preserve_handwritten_bytes(api, project):
    client, _, query = api
    remember(project, [item("Profile", "user", "all"), item("Run checks", "preference")])
    path = memory_path(project)
    original = path.read_text(encoding="utf-8")
    source = original.split("<!-- familiar: ")[1].split(" -->")[0]
    notes = "# 我的标题\r\n\r\nKeep this paragraph.\r\n    - Indented prose\r\n"
    path.write_bytes((notes + original + "Tail without newline").encode("utf-8"))
    user_path = user_memory_path()
    user_path.write_bytes(notes.encode("utf-8") + user_path.read_bytes())
    current = item("Run checks", "preference")
    def edit(**changes):
        response = client.put("/api/memories", params=query, json={"item": current, "text": current["text"], **changes})
        assert response.status_code == 200 and response.json()["changed"], response.text
    edit(text="Run pytest first")
    current["text"] = "Run pytest first"
    assert f"<!-- familiar: {source} -->" in path.read_text(encoding="utf-8")
    edit(local_only=True)
    assert read_memory(project)[0]["local_only"]
    edit(scope="all")
    current["scope"] = "all"
    assert not read_memory(project)
    assert read_user_memory()[1]["local_only"]
    edit(scope="project")
    current["scope"] = "project"
    edit(local_only=False)
    assert not read_memory(project)[0].get("local_only", False)
    assert client.request("DELETE", "/api/memories", params=query, json={"item": current}).json()["changed"]
    assert path.read_bytes().startswith(notes.encode("utf-8")) and "Tail without newline" in path.read_text(encoding="utf-8")
    assert client.post("/api/memories", params=query, json={"item": item("Use Makefile", "pointer")}).json()["added"]
    assert "Tail without newline\n- [pointer] Use Makefile <!-- familiar:" in path.read_text(encoding="utf-8")
    before = path.read_bytes()
    assert not client.post("/api/memories", params=query, json={"item": item(" use   MAKEFILE ", "fact")}).json()["added"]
    assert path.read_bytes() == before
    assert client.post("/api/memories", json={"item": item("New profile", "user", "all")}).json()["added"]
    assert read_user_memory()[-1]["text"] == "New profile"
    assert user_path.read_bytes().startswith(notes.encode("utf-8"))


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE"])
def test_folder_boundary_and_auth(api, tmp_path, method):
    client, store, query = api
    for folder in (str(tmp_path), str(tmp_path / "missing"), "bad\0path"):
        response = client.request(method, "/api/memories", params={"folder": folder}, json={"item": item("Text")})
        assert response.status_code == 404
    assert client.get("/api/memories", headers={"Authorization": "Bearer wrong"}).status_code == 401
    store.forget_folder(query["folder"])
    assert client.get("/api/memories", params=query).status_code == 200


@pytest.mark.parametrize("entry", [item("Text", "unknown"), item("Text", scope="bad"), item("Text", "fact", "all"),
                                  item("Text", "pointer", "all"), item("Text", "user"), item(" "), item(42),
                                  {"type": "fact", "scope": "project"}])
def test_invalid_types_scopes_and_item_text(api, entry):
    client, _, query = api
    for method in ("POST", "PUT", "DELETE"):
        assert client.request(method, "/api/memories", params=query, json={"item": entry, "text": "Edit"}).status_code == 400


@pytest.mark.parametrize("text", ["", " ", "x" * (MAX_ITEM_CHARS + 1), 42, None])
def test_invalid_new_and_edited_text(api, text):
    client, _, query = api
    assert client.post("/api/memories", params=query, json={"item": item(text)}).status_code == 400
    assert client.put("/api/memories", params=query, json={"item": item("Old"), "text": text}).status_code == 400


@pytest.mark.parametrize("changes", [{"scope": "all"}, {"scope": "bad"}, {"local_only": "true"}, {"local_only": None}])
def test_invalid_edit_controls(api, changes):
    client, _, query = api
    assert client.put("/api/memories", params=query, json={"item": item("Fact"), "text": "Fact", **changes}).status_code == 400


def test_no_project_duplicates_and_missing_entry(api, project):
    client, _, query = api
    assert client.post("/api/memories", json={"item": item("No project")}).status_code == 400
    remember(project, [item("Existing", "preference", "all"), item("Project preference", "preference")])
    old = item("Project preference", "preference")
    assert client.put("/api/memories", params=query, json={"item": old, "text": "Existing", "scope": "all"}).status_code == 409
    assert client.put("/api/memories", json={"item": item("Existing", "preference", "all"), "text": "Existing", "scope": "project"}).status_code == 400
    assert client.request("DELETE", "/api/memories", params=query, json={"item": item("Missing")}).json() == {"changed": False}


def test_disabled_types_are_read_only(api, project, monkeypatch):
    client, _, query = api
    add_memory(project, [item("Unchanged")])
    before = memory_path(project).read_bytes()
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    assert client.get("/api/memories", params=query).json() == {"enabled": False, "files": [], "max_item_chars": MAX_ITEM_CHARS}
    for method in ("POST", "PUT", "DELETE"):
        assert client.request(method, "/api/memories", params=query, json={"item": item("Unchanged"), "text": "Edit"}).status_code == 400
    assert memory_path(project).read_bytes() == before
