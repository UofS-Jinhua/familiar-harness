"""Project writing and image assets, through real git/files/HTTP rather than model mocks."""

import io
import subprocess

import pytest
from PIL import Image

from image_stand_in import ImageService
from familiar.agent import Agent, ChatSession
from familiar.agent.automode import by_folder, parse, settings_mode, survey
from familiar.agent.companion import CRAFT_RULE, chat_system_prompt
from familiar.agent.prompts import build_system_prompt
from familiar.procutil import quiet
from familiar.store import Store
from familiar.tools.base import ToolError
from familiar.tools.chart import make_chart_tool
from familiar.tools.images import ImageSettings, make_image_tool
from familiar.tools.workspace import Workspace
from familiar.worktree import git

SPEC = {"type": "bar", "title": "Words", "labels": ["one", "two"], "values": [100, 200]}


def finish(llm, summary="Wrote chapter 1"):
    llm.add_tool_calls([("finish", {"success": True, "summary": summary})])


def test_write_uses_project_canon_and_continuity_without_software_tools(llm, registry, project, tmp_path):
    (project / "AGENTS.md").write_text("Mara is a keeper. No magic. Use present tense.", encoding="utf-8")
    store = Store(tmp_path / "writing.db")
    llm.add_tool_calls([("Write", {"file_path": "novel/outline.md", "content": "1 Arrival\n2 Storm"}),
                        ("Write", {"file_path": "novel/summary.md", "content": "## Chapter 1\nMara arrived; next, the storm."}),
                        ("Write", {"file_path": "novel/characters.md", "content": "Mara: keeper."}),
                        ("Write", {"file_path": "novel/01-arrival.md", "content": "# Arrival\nMara arrives."})])
    finish(llm)
    chat = ChatSession(registry, project, mode="write", store=store, review=True)
    assert chat.run("Write chapter one").success
    assert chat.worktree is None  # also works without git
    first = llm.requests[0]
    tools = {t["function"]["name"] for t in first["tools"]}
    assert {"Read", "Write", "Edit", "Glob", "Grep", "WebSearch", "WebFetch", "Chart", "GenerateImage"} <= tools
    assert not tools & {"Bash", "RunTests", "Plan", "Task", "ReadPaper", "ViewPage"}
    prompt = first["messages"][0]["content"]
    assert "writing mode" in prompt and "Mara is a keeper" in prompt
    assert all(word in prompt for word in ("summary.md", "characters.md", "previous", "outline.md"))
    for path in ("outline.md", "summary.md", "characters.md", "01-arrival.md"):
        llm.add_tool_calls([("Read", {"file_path": f"novel/{path}"})])
    llm.add_tool_calls([("Write", {"file_path": "novel/02-storm.md", "content": "# Storm\nThe sea rises."}),
                        ("Edit", {"file_path": "novel/summary.md", "old_string": "Mara arrived; next, the storm.",
                                  "new_string": "Mara arrived; next, the storm.\n## Chapter 2\nThe storm arrived."})])
    finish(llm, "Wrote chapter 2")
    assert chat.run("Continue").success
    assert llm.requests[2]["messages"][0]["content"] == prompt
    assert "Mara arrived" in str(llm.requests[-1]["messages"])
    assert len(llm.requests) == 8  # review=True never invokes a reviewer
    store.close()


def test_write_keeps_two_manuscript_commits_on_its_chat_branch(llm, registry, project, tmp_path):
    for args in (("init", "-q", "-b", "main"), ("config", "user.name", "Test"),
                 ("config", "user.email", "test@example.com")):
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True, **quiet())
    (project / "AGENTS.md").write_text("No magic.", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=project, check=True, **quiet())
    subprocess.run(["git", "commit", "-qm", "init"], cwd=project, check=True, **quiet())
    store = Store(tmp_path / "commits.db")
    chat = ChatSession(registry, project, store=store, mode="write", review=True)
    for chapter in (1, 2):
        llm.add_tool_calls([("Write", {"file_path": f"{chapter:02}-chapter.md", "content": f"# Chapter {chapter}\n"})])
        finish(llm, f"Wrote chapter {chapter}")
        llm.add_text(f"docs: write chapter {chapter}")
        assert chat.run(f"Write chapter {chapter}").success
    assert not (project / "01-chapter.md").exists()
    assert (chat.agent.workspace.root / "02-chapter.md").exists()
    subjects = git.out("log", "-2", "--format=%s", chat.worktree.branch, cwd=project)
    assert subjects.splitlines() == ["docs: write chapter 2", "docs: write chapter 1"]
    assert [t.mode for t in store.tasks(chat.chat_id)] == ["write", "write"]
    store.close()


def test_creative_modes_carry_craft_and_ask_for_a_brief_only_when_someone_can_answer(project):
    # A project with braces in its git note or instructions must not break WRITE_SYSTEM.format().
    (project / "AGENTS.md").write_text("Voice: {terse}.", encoding="utf-8")
    for can_ask in (False, True):
        write = build_system_prompt(project, git_note="none", mode="write", can_ask=can_ask)
        chat = chat_system_prompt(can_browse=False, can_ask=can_ask)
        for prompt in (write, chat):
            assert CRAFT_RULE in prompt and "<story_brief>" in prompt
            assert ("<story_questions>" in prompt) == can_ask
            assert prompt.index("<long_writing>") < prompt.index("<craft>")
        assert "Voice: {terse}." in write
    # Code and research are not creative modes.
    for mode in ("code", "research"):
        assert "<craft>" not in build_system_prompt(project, git_note="none", mode=mode, can_ask=True)


def test_craft_keeps_positive_guidance_without_stock_examples():
    for example in ("嘴角勾起一抹弧度", "眼中闪过一丝", "心中五味杂陈", "不禁", "仿佛时间静止了",
                    "空气仿佛凝固", "a testament to", "little did they know", "a chill ran down their spine",
                    "他没说话", "没再问", "she said nothing", "Restraint is not a tic"):
        assert example not in CRAFT_RULE
    for guidance in ("Show, don't summarise: carry feeling through action, detail, dialogue and what characters choose.",
                     "Prefer concrete, specific detail to adjectives. One exact detail beats three vague ones.",
                     "Dialogue has subtext: people evade, interrupt and leave things unsaid;",
                     "Keep one point of view per scene and one tense, unless the user's style says otherwise.",
                     "Do not end a scene or chapter with a moral, a summary of what it meant, or a hopeful reflection.",
                     "Vary sentence and paragraph length; let the pace follow the scene,",
                     "When the user gives a sample of their writing or a model author, match its rhythm, diction and"):
        assert guidance in CRAFT_RULE


@pytest.mark.parametrize("mode", ["chat", "write"])
def test_creative_system_stays_identical_across_tasks(llm, registry, project, tmp_path, mode):
    store = Store(tmp_path / "stable.db")
    chat = ChatSession(registry, project, mode=mode, store=store, isolate=False)
    for task in ("Write a scene in the workshop.", "Write a scene at the river."):
        finish(llm, "Wrote the scene")
        assert chat.run(task).success
    prompts = [request["messages"][0]["content"] for request in llm.requests]
    assert len(prompts) == 2
    assert prompts[0] == prompts[1]
    assert prompts[0].count(CRAFT_RULE) == 1
    store.close()


def test_auto_selects_write_before_the_first_project_request(llm, registry, project):
    llm.add_text("WRITE")
    finish(llm)
    events = []
    assert ChatSession(registry, project, mode="auto", isolate=False, on_event=events.append).run("Write a novel").success
    assert "three project modes" in llm.requests[0]["messages"][0]["content"]
    assert "writing mode" in llm.requests[1]["messages"][0]["content"]
    assert next(e for e in events if e["type"] == "task_start")["mode"] == "write"
    assert parse("**Write** (a manuscript)") == "write" and parse("rewrite the code") == "code"
    assert parse("researcher") is None and settings_mode({"agent_mode": "write"}) == "write"
    (project / "outline.md").write_text("three chapters", encoding="utf-8")
    (project / "summary.md").write_text("the arrival", encoding="utf-8")
    assert by_folder(survey(project), []) == "write"


@pytest.mark.parametrize("mode", ["write", "research", "code"])
def test_project_modes_draw_and_generate_inside_their_writable_folders(mode, llm, registry, project):
    directory = "report/" if mode == "research" else ""
    with ImageService() as service:
        ImageSettings(service="openai", base_url=f"{service.root}/v1").save()
        llm.add_tool_calls([("Chart", {"spec": SPEC}), ("GenerateImage", {"prompt": "a lighthouse", "name": "cover"})])
        finish(llm)
        chat = ChatSession(registry, project, mode=mode, isolate=False)
        assert chat.run("Draw a chart and make a cover").success
    assert (project / f"{directory}charts/words.svg").is_file()
    assert (project / f"{directory}images/cover.png").is_file()


def test_prompts_stay_the_same_with_or_without_an_image_service(registry, project):
    from familiar.agent.prompts import build_system_prompt

    for mode in ("write", "research", "code"):
        ImageSettings().save()
        agent = Agent(registry, project, mode=mode)
        off = build_system_prompt(project, mode=mode, can_visual="Chart" in agent.tools)
        agent.close()
        ImageSettings(service="url", url="http://example.invalid/{prompt}").save()
        agent = Agent(registry, project, mode=mode)
        on = build_system_prompt(project, mode=mode, can_visual="Chart" in agent.tools)
        agent.close()
        assert off == on and "<pictures>" in on
        readonly = Agent(registry, project, mode=mode, read_only=True)
        assert "Chart" not in readonly.tools and "GenerateImage" not in readonly.tools
        assert "<pictures>" not in build_system_prompt(project, mode=mode)
        readonly.close()


def test_icons_are_real_multisize_files_with_exact_dimensions_and_alpha(project):
    picture = Image.new("RGBA", (100, 50), (200, 60, 30, 128))
    buffer = io.BytesIO()
    picture.save(buffer, "PNG")
    with ImageService() as service:
        service.picture = buffer.getvalue()
        ImageSettings(service="openai", base_url=f"{service.root}/v1").save()
        tool = make_image_tool(Workspace(project))
        result = tool.call({"prompt": "simple lighthouse icon", "path": "public/favicon.ico", "size": "128x128",
                            "transparent_background": True, "icon_sizes": [16, 32, 48, 256]})
        again = tool.call({"prompt": "another icon", "path": "public/favicon.ico", "icon_sizes": [16, 32]})
    assert service.requests[0]["body"]["background"] == "transparent"
    assert "public/favicon.ico" in result.files and "public/favicon-16.png" in result.files
    assert not set(result.files) & set(again.files)
    with Image.open(project / "public/favicon.png") as image:
        assert image.size == (128, 128) and image.getpixel((64, 64))[3] == 128
        assert image.getpixel((64, 0))[3] == 0  # aspect ratio preserved with padding
    with Image.open(project / "public/favicon.ico") as icon:
        assert icon.ico.sizes() == {(16, 16), (32, 32), (48, 48), (256, 256)}
    for n in (16, 32, 48, 256):
        with Image.open(project / f"public/favicon-{n}.png") as image:
            assert image.size == (n, n)


def test_opaque_responses_and_unsupported_transparency_are_honest(project):
    with ImageService() as service:
        ImageSettings(service="openai", base_url=f"{service.root}/v1").save()
        result = make_image_tool(Workspace(project)).call({"prompt": "icon", "transparent_background": True})
        assert "opaque" in result.text and "no background removal" in result.text
        ImageSettings(service="comfyui", base_url=service.root).save()
        with pytest.raises(ToolError, match="no transparent-background"):
            make_image_tool(Workspace(project)).call({"prompt": "icon", "transparent_background": True})
        assert len(service.requests) == 1  # rejected before the GPU is used


def test_small_favicon_sizes_are_converted_locally_without_requesting_them_from_the_service(project):
    with ImageService() as service:
        ImageSettings(service="openai", base_url=f"{service.root}/v1", size="1024x1024").save()
        result = make_image_tool(Workspace(project)).call(
            {"prompt": "simple icon", "size": "32x32", "path": "public/favicon.png"})
        assert service.requests[0]["body"]["size"] == "1024x1024"
    with Image.open(project / result.files[0]) as image:
        assert image.size == (32, 32)


def test_asset_paths_are_checked_before_network_calls(project, tmp_path):
    with ImageService() as service:
        ImageSettings(service="openai", base_url=f"{service.root}/v1").save()
        tool = make_image_tool(Workspace(project))
        for path in ("../escape.png", str(tmp_path / "escape.png")):
            with pytest.raises(ToolError, match="outside the working directory"):
                tool.call({"prompt": "icon", "path": path})
        with pytest.raises(ToolError, match="outside the working directory"):
            make_chart_tool(Workspace(project)).call({"spec": SPEC, "path": "../escape.svg"})
        with pytest.raises(ToolError, match="only writes"):
            make_image_tool(Workspace(project), writable_dirs=("notes", "report")).call(
                {"prompt": "icon", "path": "src/icon.png"})
        assert not service.requests and not (tmp_path / "escape.png").exists()
    result = make_chart_tool(Workspace(project)).call({"spec": SPEC, "path": "assets/words.svg"})
    assert result.files == ["assets/words.svg"]


def test_research_chart_code_cannot_bypass_the_write_restriction(project):
    tool = make_chart_tool(Workspace(project), writable_dirs=("notes", "report"))
    assert "code" not in tool.parameters["properties"]
    with pytest.raises(ToolError, match="spec only"):
        tool.fn(code="open('src.py', 'w').write('changed')")


@pytest.mark.parametrize("arguments", [{"size": "99999x99999"}, {"icon_sizes": [0]}, {"icon_sizes": [True]},
                                       {"path": "icon.jpg", "transparent_background": True}])
def test_bad_conversion_requests_fail_before_calling_a_service(project, arguments):
    with pytest.raises(ToolError):
        make_image_tool(Workspace(project)).call({"prompt": "icon", **arguments})


def test_symlinks_cannot_redirect_generated_assets_outside_the_project(project, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (project / "images").symlink_to(outside, target_is_directory=True)
        (project / "charts").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable on this system")
    with ImageService() as service:
        ImageSettings(service="openai", base_url=f"{service.root}/v1").save()
        with pytest.raises(ToolError, match="outside the working directory"):
            make_image_tool(Workspace(project)).call({"prompt": "icon"})
        with pytest.raises(ToolError, match="outside the working directory"):
            make_chart_tool(Workspace(project)).call({"spec": SPEC})
        assert not service.requests and not list(outside.iterdir())


def test_cli_accepts_write_and_records_the_project_mode(llm, registry, project):
    from familiar.cli.main import main

    registry.save()
    llm.add_tool_calls([("Write", {"file_path": "poem.md", "content": "# Fog\nThe harbour wakes.\n"})])
    finish(llm, "Wrote poem.md")
    assert main(["run", "-w", str(project), "--mode", "write", "Write a poem"]) == 0
    assert (project / "poem.md").is_file()


def test_server_accepts_project_write_with_review_requested(llm, registry, project, tmp_path):
    from fastapi.testclient import TestClient
    from familiar.server import create_app

    registry.save()
    store = Store(tmp_path / "web.db")
    finish(llm)
    with TestClient(create_app("test-token", store=store, static_dir=None)) as client:
        with client.websocket_connect("/ws?token=test-token") as ws:
            assert ws.receive_json()["type"] == "hello"
            ws.send_json({"type": "run", "work_dir": str(project), "mode": "write", "review": True,
                          "task": "Write chapter one"})
            events = []
            for _ in range(200):
                events.append(ws.receive_json())
                if events[-1]["type"] in ("task_finished", "error"):
                    break
            assert events[-1]["type"] == "task_finished" and events[-1]["success"]
            assert next(e for e in events if e["type"] == "task_start")["mode"] == "write"
            assert not any(e["type"] == "review" for e in events)
    store.close()
