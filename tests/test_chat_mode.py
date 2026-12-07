"""Chat: talk, writing, charts and pictures without a project (agent/companion.py, tools/chart.py, tools/images.py)."""

import subprocess
from pathlib import Path
from PIL import Image

import pytest
from fastapi.testclient import TestClient

from image_stand_in import ImageService, tiny_png
from familiar.agent import ChatSession
from familiar.config import chat_dir, save_secret
from familiar.server import create_app
from familiar.store import Store
from familiar.tools.base import ToolError
from familiar.tools.chart import make_chart_tool, render_svg
from familiar.tools.images import NOT_CONFIGURED, ImageSettings, generate, make_image_tool
from familiar.tools.workspace import Workspace

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CHAT_TOOLS = {"Read", "Write", "Edit", "Glob", "Grep", "WebSearch", "WebFetch", "Chart", "GenerateImage", "Remember", "finish"}


def _tool_names(request: dict) -> set[str]:
    return {t["function"]["name"] for t in request["tools"]}


def _events(store: Store, task_id: str, kind: str) -> list[dict]:
    return [e for e in store.events(task_id) if e["type"] == kind]


# ----- Chart ---------------------------------------------------------------------------------------------

def test_a_chart_from_data_is_an_svg_in_charts(tmp_path):
    ws = Workspace(tmp_path)
    chart = make_chart_tool(ws)
    spec = {"type": "bar", "title": "季度销售额", "labels": ["Q1", "Q2", "Q3"],
            "series": [{"name": "2024", "values": [120, 135, 150]}, {"name": "2025", "values": [140, 160, -5]}],
            "y_label": "万元"}
    first = chart.call({"spec": spec})
    second = chart.call({"spec": spec})  # the same title again: a new file, never an overwrite
    assert first.files == ["charts/季度销售额.svg"] and second.files == ["charts/季度销售额-2.svg"]
    svg = (tmp_path / first.files[0]).read_text(encoding="utf-8")
    assert svg.startswith("<svg") and svg.rstrip().endswith("</svg>")
    for text in ("季度销售额", "Q1", "Q3", "2024", "2025", "万元", "-5"):
        assert f">{text}<" in svg
    assert first.images == []  # the user sees it; the model is not sent it (it can Read the file)
    assert "charts/季度销售额.svg" in first.text


@pytest.mark.parametrize("kind", ["bar", "barh", "line", "area", "scatter", "pie"])
def test_every_chart_type_draws(kind):
    if kind == "scatter":
        spec = {"type": kind, "series": [{"name": "a", "points": [[1, 2], [3, 5.5], [4, 1]]}]}
    else:
        spec = {"type": kind, "labels": ["x", "y", "z"], "series": {"one": [1, 2, 3], "two": [3, 2, 1]}}
    svg = render_svg(spec)
    assert svg.count("<svg") == 1 and ("<rect x=" in svg or "<polyline" in svg or "<circle" in svg or "<path" in svg)


def test_a_spec_given_as_a_json_string_works(tmp_path):
    out = make_chart_tool(Workspace(tmp_path)).call(
        {"spec": '{"type": "line", "title": "Temps", "labels": ["Mon", "Tue"], "values": [3, 4]}'})
    assert out.files == ["charts/temps.svg"]


@pytest.mark.parametrize("spec, message", [
    ({"type": "radar", "series": [{"values": [1]}]}, "chart type must be one of"),
    ({"type": "bar", "labels": ["a"], "series": [{"values": [1, 2]}]}, "1 labels for 2 values"),
    ({"type": "bar", "series": [{"values": ["lots"]}]}, "must be a number"),
    ({"type": "scatter", "series": [{"values": [1, 2]}]}, '"points"'),
    ({"type": "pie", "labels": ["a"], "series": [{"values": [0]}]}, "positive values"),
    ({"type": "bar"}, '"series"'),
])
def test_a_bad_spec_says_what_is_wrong(tmp_path, spec, message):
    with pytest.raises(ToolError, match=message):
        make_chart_tool(Workspace(tmp_path)).call({"spec": spec})
    assert not (tmp_path / "charts").exists() or not any((tmp_path / "charts").iterdir())


def test_chart_requires_data_and_never_executes_legacy_code(tmp_path):
    chart = make_chart_tool(Workspace(tmp_path))
    assert "code" not in chart.parameters["properties"]
    with pytest.raises(ToolError, match="give spec"):
        chart.call({})
    with pytest.raises(ToolError, match="spec only"):
        chart.fn(code="open('../outside.txt', 'w').write('changed')")
    # Old calls may still send an unknown code field: it is dropped, never run.
    result = chart.call({"spec": {"values": [1]}, "code": "raise RuntimeError('executed')"})
    assert result.files == ["charts/chart.svg"]
    assert not (tmp_path.parent / "outside.txt").exists()


# ----- GenerateImage ---------------------------------------------------------------------------------------

def test_without_a_service_nothing_is_pretended(tmp_path):
    tool = make_image_tool(Workspace(tmp_path))
    with pytest.raises(ToolError) as caught:
        tool.call({"prompt": "a fox"})
    assert str(caught.value) == NOT_CONFIGURED and "Never describe a picture" in NOT_CONFIGURED
    assert not (tmp_path / "images").exists()


def test_an_openai_compatible_service_makes_the_picture(tmp_path):
    with ImageService("b64") as service:
        save_secret("PICTURE_KEY", "sk-test")
        ImageSettings(service="openai", base_url=f"{service.root}/v1", api_key_env="PICTURE_KEY", model="img-1",
                      size="512x512").save()
        out = make_image_tool(Workspace(tmp_path)).call({"prompt": "a red fox in snow", "name": "Red Fox"})
    assert out.files == ["images/red-fox.png"]
    assert (tmp_path / "images" / "red-fox.png").read_bytes() == tiny_png()
    assert "a fox, rewritten" in out.text  # what the service made of the prompt
    [request] = service.requests
    assert request["path"] == "/v1/images/generations" and request["headers"]["Authorization"] == "Bearer sk-test"
    assert request["body"] == {"prompt": "a red fox in snow", "n": 1, "model": "img-1", "size": "512x512"}


@pytest.mark.parametrize("answer", ["url", "image"])
def test_a_link_or_the_picture_itself_also_works(tmp_path, answer):
    with ImageService(answer) as service:
        ImageSettings(service="openai", base_url=f"{service.root}/v1").save()
        out = make_image_tool(Workspace(tmp_path)).call({"prompt": "a lighthouse", "size": "640x480"})
    with Image.open(tmp_path / out.files[0]) as image:
        assert image.size == (640, 480)
    assert service.requests[0]["body"]["size"] == "640x480" and "Authorization" not in service.requests[0]["headers"]
    if answer == "url":
        assert service.requests[1]["path"] == "/files/picture.png"


@pytest.mark.parametrize("answer, message", [
    ("error200", "refused: Unexpected endpoint"),  # LM Studio: 200 and an error body
    ("refuse", "answered 400: Your prompt was rejected"),
])
def test_a_service_that_refuses_is_reported(tmp_path, answer, message):
    with ImageService(answer) as service:
        ImageSettings(service="openai", base_url=f"{service.root}/v1").save()
        with pytest.raises(ToolError, match=message):
            make_image_tool(Workspace(tmp_path)).call({"prompt": "x"})
    assert not (tmp_path / "images").exists() or not any((tmp_path / "images").iterdir())


def test_an_image_address_gets_the_prompt_and_size(tmp_path):
    with ImageService() as service:
        ImageSettings(service="url", url=f"{service.root}/prompt/{{prompt}}?w={{width}}&h={{height}}").save()
        out = make_image_tool(Workspace(tmp_path)).call({"prompt": "a cat & a dog / together", "size": "300x200"})
    [request] = service.requests
    assert request["method"] == "GET" and request["path"] == "/prompt/a cat & a dog / together"
    assert request["query"] == "w=300&h=200"
    with Image.open(tmp_path / out.files[0]) as image:
        assert image.size == (300, 200)


def test_a_provider_of_the_model_list_lends_its_address_and_key(tmp_path, registry):
    with ImageService() as service:
        registry.providers["scripted"].base_url = f"{service.root}/v1"
        registry.providers["scripted"].api_key = "sk-provider"
        ImageSettings(service="openai", provider="scripted", model="m").save()
        data, _ = generate(ImageSettings.load(), "a boat", providers=registry.providers)
    assert data == tiny_png() and service.requests[0]["headers"]["Authorization"] == "Bearer sk-provider"


@pytest.mark.parametrize("settings, message", [
    (ImageSettings(service="url", url="https://example.com/picture"), "{prompt}"),
    (ImageSettings(service="url", url="ftp://example.com/{prompt}"), "http"),
    (ImageSettings(service="openai"), "address"),
    (ImageSettings(service="openai", base_url="http://x/v1", size="big"), "1024x1024"),
])
def test_settings_that_cannot_work_are_refused(settings, message):
    with pytest.raises(ValueError, match=message):
        settings.save()


# ----- Chat sessions -------------------------------------------------------------------------------------

def test_a_chat_talks_in_its_own_folder_with_its_own_tools(llm, registry, tmp_path):
    store = Store(tmp_path / "chat.db")
    llm.add_text("Spring rain on the roof --\nthe kettle hums along.")
    first = ChatSession(registry, chat_dir(), store=store)
    result = first.run("write me a haiku about rain")
    assert result.success and result.reason == "implicit_finish" and result.steps == 1  # a reply is the answer
    assert "kettle" in result.summary
    assert first.worktree is None and first.agent.workspace.root == chat_dir().resolve() / first.chat_id

    llm.add_text("Hello again.")
    second = ChatSession(registry, chat_dir(), store=store)
    second.run("hi")
    store.close()
    one, two = llm.requests
    assert _tool_names(one) == CHAT_TOOLS  # no Bash, RunTests, Plan, Task or ViewPage
    system = one["messages"][0]["content"]
    assert "companion for conversation and creative work" in system and "<long_writing>" in system
    # Flowcharts, trees and mind maps are mermaid in the reply (Markdown.tsx draws them); data stays with Chart.
    assert "<diagrams>" in system and "```mermaid" in system and "mindmap" in system
    # Nothing of the chat or its folder in it: every Chat chat shares one cached prefix (invariant 2).
    assert system == two["messages"][0]["content"] and str(chat_dir()) not in system and first.chat_id not in system
    assert one["tools"] == two["tools"]


def test_code_and_research_answers_may_carry_a_mermaid_diagram():
    from familiar.agent.prompts import SYSTEM_TEMPLATE
    from familiar.agent.research import RESEARCH_SYSTEM
    for prompt in (SYSTEM_TEMPLATE, RESEARCH_SYSTEM):
        finish = prompt[prompt.index("<finish>"):]
        assert finish.count("```mermaid") == 1  # one sentence, not a section


def test_chat_is_a_place_not_a_mode_of_a_project(llm, registry, tmp_path, project):
    store = Store(tmp_path / "place.db")
    llm.add_text("ok")
    session = ChatSession(registry, project, store=store, mode="chat")  # asking for Chat goes to Chat's folder
    session.run("hello")
    assert store.chat(session.chat_id).work_dir == str(chat_dir().resolve())
    assert store.tasks(session.chat_id)[0].mode == "chat"
    llm.add_text("ok")
    by_folder = ChatSession(registry, chat_dir(), store=store)  # and its folder means Chat
    by_folder.run("hello")
    assert by_folder.mode == "chat" and _tool_names(llm.requests[-1]) == CHAT_TOOLS
    store.close()


def test_a_chart_and_a_missing_image_service_in_a_chat(llm, registry, tmp_path):
    store = Store(tmp_path / "draw.db")
    spec = {"type": "pie", "title": "Breakfast", "labels": ["tea", "coffee"], "series": [{"values": [3, 5]}]}
    llm.add_tool_calls([("Chart", {"spec": spec}), ("GenerateImage", {"prompt": "a teapot"})])
    llm.add_text("Here is the chart. I cannot make pictures here: no image service is set up.")
    session = ChatSession(registry, chat_dir(), store=store)
    result = session.run("chart our breakfast and draw a teapot")
    folder = chat_dir() / session.chat_id
    assert result.success and (folder / "charts" / "breakfast.svg").is_file() and not (folder / "images").exists()
    chart, image = _events(store, session.task_id, "tool_result")
    assert chart["files"] == ["charts/breakfast.svg"] and chart["root"] == str(folder.resolve())
    assert image["is_error"] and "No image generation service is configured" in image["output"]
    assert "files" not in image
    store.close()


def test_a_long_story_is_written_to_chapter_files_and_continued(llm, registry, tmp_path):
    store = Store(tmp_path / "story.db")
    llm.add_tool_calls([("Write", {"file_path": "lighthouse/outline.md", "content": "# Outline\n1. Arrival\n2. Storm\n"}),
                        ("Write", {"file_path": "lighthouse/01-arrival.md", "content": "# Arrival\n\nMara came in May.\n"})])
    llm.add_text("Wrote lighthouse/outline.md and lighthouse/01-arrival.md. Next: the storm.")
    session = ChatSession(registry, chat_dir(), store=store)
    session.run("write a story about a lighthouse keeper, chapter by chapter")
    llm.add_tool_calls([("Glob", {"pattern": "lighthouse/*.md"})])
    llm.add_tool_calls([("Read", {"file_path": "lighthouse/01-arrival.md"})])
    llm.add_tool_calls([("Write", {"file_path": "lighthouse/02-storm.md", "content": "# Storm\n\nThe sea rose.\n"})])
    llm.add_text("Wrote lighthouse/02-storm.md.")
    result = session.run("继续")
    store.close()
    folder = chat_dir() / session.chat_id / "lighthouse"
    assert sorted(p.name for p in folder.iterdir()) == ["01-arrival.md", "02-storm.md", "outline.md"]
    assert result.success
    opening = llm.requests[2]["messages"][1]["content"]
    assert "write a story about a lighthouse keeper" in opening and "Next: the storm." in opening  # the history
    glob_result = llm.requests[3]["messages"][-1]["content"]
    assert "lighthouse/01-arrival.md" in glob_result and "lighthouse/outline.md" in glob_result


def test_a_chat_inside_a_repository_still_sees_its_files(llm, registry, isolated_home, tmp_path):
    """data/ sits in the checkout's repository, whose .gitignore hides it: Glob must not ask git there."""
    chat_dir()  # makes the home folder
    subprocess.run(["git", "init", "-q"], cwd=isolated_home, check=True)
    (isolated_home / ".gitignore").write_text("chat/\n", encoding="utf-8")
    store = Store(tmp_path / "repo.db")
    llm.add_tool_calls([("Write", {"file_path": "poem.md", "content": "roses\n"})])
    llm.add_tool_calls([("Glob", {"pattern": "*.md"})])
    llm.add_text("done")
    session = ChatSession(registry, chat_dir(), store=store)
    session.run("write a poem to a file and list it")
    store.close()
    assert session.worktree is None and "poem.md" in llm.requests[2]["messages"][-1]["content"]


# ----- The server ----------------------------------------------------------------------------------------

@pytest.fixture
def client(llm, registry, tmp_path):
    registry.save()
    store = Store(tmp_path / "ui.db")
    with TestClient(create_app(TOKEN, store=store, static_dir=None)) as c:
        yield c
    store.close()


def _run(client, message: dict) -> list[dict]:
    with client.websocket_connect(f"/ws?token={TOKEN}") as ws:
        assert ws.receive_json()["type"] == "hello"
        ws.send_json({"type": "run", **message})
        seen = []
        for _ in range(300):
            seen.append(ws.receive_json())
            if seen[-1]["type"] in ("task_finished", "error"):
                return seen
    raise AssertionError("the task did not finish")


def test_the_server_runs_chat_apart_from_the_projects(client, llm, project):
    llm.add_tool_calls([("Chart", {"spec": {"type": "bar", "title": "Sales", "values": [1, 2]}})])
    llm.add_text("A bar chart of the sales.")
    seen = _run(client, {"work_dir": "", "mode": "chat", "task": "chart 1 and 2"})
    assert seen[-1]["type"] == "task_finished" and seen[-1]["success"]
    started = next(e for e in seen if e["type"] == "task_started")
    assert started["work_dir"] == str(chat_dir().resolve())
    tree = client.get("/api/projects", headers=AUTH).json()
    [chat] = tree["chat"]["chats"]
    assert tree["chat"]["path"] == str(chat_dir().resolve())
    assert all(p["path"] != tree["chat"]["path"] for p in tree["projects"])
    assert client.get("/api/recent", headers=AUTH).json()["chat"] == str(chat_dir())
    root = chat_dir() / chat["id"]
    picture = client.get("/api/file/raw", params={"work_dir": str(root), "path": "charts/sales.svg"}, headers=AUTH)
    assert picture.status_code == 200 and picture.headers["content-type"].startswith("image/svg+xml")
    assert client.get("/api/repo", params={"work_dir": str(root)}, headers=AUTH).json()["repo"] is None

    # A project's chat cannot be continued as Chat; deleting a Chat chat takes its folder with it.
    llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
    _run(client, {"work_dir": str(project), "task": "a coding task"})
    project_chat = client.get("/api/chats", params={"work_dir": str(project)}, headers=AUTH).json()[0]
    refused = _run(client, {"work_dir": "", "mode": "chat", "chat_id": project_chat["id"], "task": "hi"})
    assert refused[-1]["type"] == "error" and "belongs to a project" in refused[-1]["message"]
    assert client.delete(f"/api/chats/{chat['id']}", headers=AUTH).status_code == 200
    assert not root.exists()


def test_image_settings_over_the_api_keep_the_key_secret(client):
    view = client.get("/api/images", headers=AUTH).json()
    assert view["service"] == "off" and not view["configured"] and view["providers"] == ["scripted"]
    with ImageService("b64") as service:
        saved = client.put("/api/images", headers=AUTH, json={
            "service": "openai", "base_url": f"{service.root}/v1", "api_key_env": "PICTURE_KEY",
            "api_key": "sk-secret", "model": "img-1"}).json()
        assert saved["configured"] and saved["has_key"] and "sk-secret" not in str(saved)
        assert "sk-secret" not in Path(chat_dir().parent / "images.yaml").read_text(encoding="utf-8")
        tried = client.post("/api/images/try", headers=AUTH, json={"prompt": "a fox"})
        assert tried.status_code == 200 and tried.headers["content-type"] == "image/png"
        assert tried.content == tiny_png()
        assert service.requests[0]["headers"]["Authorization"] == "Bearer sk-secret"
        paused = client.patch("/api/images", headers=AUTH, json={"paused": True}).json()
        assert paused["paused"] and paused["model"] == "img-1" and paused["has_key"]
        assert client.post("/api/images/try", headers=AUTH, json={}).status_code == 502
        assert len(service.requests) == 1
    bad = client.put("/api/images", headers=AUTH, json={"service": "url", "url": "https://example.com/x"})
    assert bad.status_code == 400 and "{prompt}" in bad.json()["detail"]
    off = client.put("/api/images", headers=AUTH, json={"service": "off"}).json()
    assert not off["configured"]
    assert client.post("/api/images/try", headers=AUTH, json={}).status_code == 502
