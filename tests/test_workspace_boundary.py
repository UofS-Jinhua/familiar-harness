"""Application boundaries against real files, links, git worktrees and tool calls."""

import subprocess
import sys
from pathlib import Path

import pytest

from familiar.agent import Agent
from familiar.agent.delegation import _own_workspace
from familiar.agent.prompts import build_system_prompt
from familiar.agent.research import make_read_paper_tool
from familiar.attachments import ATTACHMENT_DIR, AttachmentStore, place
from familiar.procutil import quiet
from familiar.skills import Skill
from familiar.tools.base import ToolError
from familiar.tools.browser import page_url
from familiar.tools.chart import free_path, make_chart_tool
from familiar.tools.fs import make_fs_tools
from familiar.tools.search import make_search_tools
from familiar.tools.shell import make_bash_tool
from familiar.tools.testing import make_test_tool
from familiar.tools.workspace import Workspace
from familiar.worktree import discard, prepare


def tools(ws):
    return {t.name: t for t in [*make_fs_tools(ws), *make_search_tools(ws)]}


def directory_link(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        # Junctions need no developer mode or administrator permission on Windows.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True,
                       capture_output=True, **quiet())


@pytest.mark.parametrize("name,args", [
    ("Read", {"file_path": "../secret.txt"}),
    ("Read", {"file_path": ".."}),
    ("Grep", {"pattern": "secret", "path": ".."}),
    ("Glob", {"pattern": "*", "path": ".."}),
    ("Write", {"file_path": "../secret.txt", "content": "changed"}),
    ("Edit", {"file_path": "../secret.txt", "old_string": "secret", "new_string": "changed"}),
])
def test_external_file_tools_refuse_before_reading_or_writing(project, tmp_path, name, args):
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    with pytest.raises(ToolError, match="outside the working directory"):
        tools(Workspace(project))[name].call(args)
    assert secret.read_text(encoding="utf-8") == "secret"


def test_search_and_outputs_cannot_follow_directory_links(project, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    directory_link(project / "linked", outside)
    ts = tools(Workspace(project))
    assert ts["Grep"].call({"pattern": "secret"}).startswith("No matches")
    assert "secret.txt" not in ts["Glob"].call({"pattern": "*"})
    for name, args in [("Read", {"file_path": "linked/secret.txt"}),
                       ("Grep", {"pattern": "secret", "path": "linked"}),
                       ("Glob", {"pattern": "*", "path": "linked"}),
                       ("Write", {"file_path": "linked/new.txt", "content": "bad"})]:
        with pytest.raises(ToolError, match="outside"):
            ts[name].call(args)
    with pytest.raises(ToolError, match="outside"):
        free_path(Workspace(project), "linked", "chart", ".svg")
    with pytest.raises(ToolError, match="did not approve"):
        make_bash_tool(Workspace(project)).call({"command": "ls linked"})
    assert sorted(p.name for p in outside.iterdir()) == ["secret.txt"]


@pytest.mark.parametrize("command", [
    "printf changed > ../secret.txt", "printf changed>>../secret.txt",
    "rm ../secret.txt", "del ../secret.txt", "Remove-Item ../secret.txt",
    "tee ../secret.txt", "cp inside.txt ../secret.txt", "cd .. && pwd",
    "pushd ..; pwd", "printf x >sub/../../secret.txt", "cat <../secret.txt",
    "powershell -Command \"Remove-Item '../secret.txt'\"",
])
def test_obvious_shell_escapes_request_approval(project, tmp_path, command):
    secret = tmp_path / "secret.txt"
    secret.write_text("original", encoding="utf-8")
    seen = []
    tool = make_bash_tool(Workspace(project), lambda cmd, reason: seen.append((cmd, reason)) or False)
    with pytest.raises(ToolError, match="did not approve"):
        tool.call({"command": command})
    assert seen and "not an OS sandbox" in seen[0][1]
    assert secret.read_text(encoding="utf-8") == "original"


def test_shell_approval_runs_exact_command_and_cwd_resets(project, tmp_path):
    seen = []
    command = "printf approved > ../approved.txt"
    ws = Workspace(project)
    with pytest.raises(ToolError, match="did not approve"):
        make_bash_tool(ws).call({"command": command})
    out = make_bash_tool(ws, lambda cmd, reason: seen.append(cmd) or True).call({"command": command})
    assert "exit code 0" in out and seen == [command]
    assert (tmp_path / "approved.txt").read_text(encoding="utf-8") == "approved"
    (project / "sub").mkdir()
    out = make_bash_tool(ws).call({"command": "cd sub && printf ok > ../inside.txt"})
    assert "exit code 0" in out and (project / "inside.txt").read_text(encoding="utf-8") == "ok"
    make_bash_tool(ws).call({"command": "printf root > root-marker.txt"})
    assert (project / "root-marker.txt").is_file() and not (project / "sub" / "root-marker.txt").exists()


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("target", ["--version; printf bad > ../injected.txt",
                                         "tests $(touch ../injected.txt)", "tests`touch ../injected.txt`",
                                         "tests\nprintf bad > ../injected.txt", "../secret.py",
                                         "--override-ini=addopts=bad"])
def test_test_targets_are_never_extra_commands(project, tmp_path, read_only, target):
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    with pytest.raises(ToolError):
        make_test_tool(Workspace(project), read_only=read_only).call({"target": target})
    assert not (tmp_path / "injected.txt").exists()


def test_target_with_spaces_is_one_literal_argument(project):
    # Real executable, no system Python or pytest dependency in the target project.
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")],
                   check=True, capture_output=True, **quiet())
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (project / "pytest.py").write_text(
        "import sys\nfrom pathlib import Path\nPath('args.txt').write_text(repr(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8")
    make_test_tool(Workspace(project), read_only=True).call({"target": '"tests/a b.py::test_name"'})
    assert "'tests/a b.py::test_name'" in (project / "args.txt").read_text(encoding="utf-8")


def test_read_paper_checks_document_and_notes_before_cache_or_reader(project, tmp_path):
    def reader(*args):
        pytest.fail("the reader must not run for an unauthorized path")
    tool = make_read_paper_tool(Workspace(project), reader, lambda: 32000)
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    with pytest.raises(ToolError, match="outside"):
        tool.call({"file_path": "../secret.txt", "question": "claims?"})
    (project / "paper.txt").write_text("--- page 1 ---\na paper", encoding="utf-8")
    directory_link(project / "notes", tmp_path)
    (tmp_path / "paper.md").write_text("existing secret cache", encoding="utf-8")
    with pytest.raises(ToolError, match="outside"):
        tool.call({"file_path": "paper.txt", "question": "claims?"})
    assert (tmp_path / "paper.md").read_text(encoding="utf-8") == "existing secret cache"


def test_loaded_skills_and_venv_are_read_only_exceptions(registry, project, tmp_path):
    skill_dir = tmp_path / "skills" / "one"
    skill_dir.mkdir(parents=True)
    (skill_dir / "extra.txt").write_text("skill file", encoding="utf-8")
    main = tmp_path / "main"
    (main / ".venv").mkdir(parents=True)
    (main / ".venv" / "info.txt").write_text("runtime", encoding="utf-8")
    skill = Skill("one", "test", "body", skill_dir / "SKILL.md", "user")
    agent = Agent(registry, Workspace(project, venv_roots=[main]), skills=[skill])
    try:
        child = _own_workspace(agent.workspace)
        for file in [skill_dir / "extra.txt", main / ".venv" / "info.txt"]:
            assert child.readable(str(file)) == file.resolve()
            with pytest.raises(ToolError, match="outside"):
                child.writable(str(file))
        with pytest.raises(ToolError, match="outside"):
            child.readable(str(main))
    finally:
        agent.close()


@pytest.mark.parametrize("mode", ["code", "research", "write", "chat", "reader"])
def test_all_modes_keep_the_boundary_and_never_offer_executable_charts(registry, project, mode):
    agent = Agent(registry, project, mode=mode)
    try:
        prompt = build_system_prompt(project, mode=mode, can_visual="Chart" in agent.tools)
        assert "NOT in an OS sandbox" in prompt
        if "Chart" in agent.tools:
            assert "code" not in agent.tools["Chart"].parameters["properties"]
            with pytest.raises(ToolError, match="spec only"):
                agent.tools["Chart"].fn(code="open('../chart-escaped.txt', 'w').write('bad')")
        with pytest.raises(ToolError, match="outside"):
            agent.tools["Read"].call({"file_path": ".."})
    finally:
        agent.close()
    assert not (project.parent / "chart-escaped.txt").exists()


def test_attachment_placement_refuses_redirected_directory(project, tmp_path):
    store = AttachmentStore(tmp_path / "store")
    attachment = store.add(b"attached content", "doc.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    directory_link(project / ATTACHMENT_DIR, outside)
    with pytest.raises(ToolError, match="outside"):
        place(store, [attachment], project)
    assert not list(outside.iterdir())


def test_worktree_cannot_write_main_checkout_through_relative_shell_or_chart(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in [["init", "-q", "-b", "main"], ["config", "user.name", "Test"],
                 ["config", "user.email", "test@example.com"]]:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, **quiet())
    sentinel = repo / "sentinel.txt"
    sentinel.write_text("original", encoding="utf-8")
    for args in [["add", "."], ["commit", "-qm", "initial"]]:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, **quiet())
    wt = prepare(repo, "boundary-test").worktree
    assert wt is not None
    try:
        ws = Workspace(wt.work_dir, protected_roots=[repo])
        with pytest.raises(ToolError, match="did not approve"):
            make_bash_tool(ws).call({"command": "printf bad > ../../sentinel.txt"})
        with pytest.raises(ToolError, match="spec only"):
            make_chart_tool(ws).fn(code="open('../../sentinel.txt', 'w').write('bad')")
        assert sentinel.read_text(encoding="utf-8") == "original"
    finally:
        discard(wt)


def test_file_url_decoding_does_not_escape_workspace(project, tmp_path):
    (tmp_path / "secret.html").write_text("secret", encoding="utf-8")
    with pytest.raises(ToolError):
        page_url((project / ".." / "secret.html").as_uri().replace("..", "%2e%2e"), Workspace(project))
    with pytest.raises(ToolError):
        page_url("file://remote-host/share/secret.html", Workspace(project))


@pytest.mark.parametrize("form", ["relative", "absolute", "msys", "backslash"])
def test_shell_path_spellings_share_the_approval_gate(project, tmp_path, form):
    target = tmp_path / "outside file.txt"
    if form == "relative":
        text = "../outside file.txt"
    elif form == "backslash":
        text = str(target)
    elif form == "msys" and sys.platform == "win32":
        text = "/" + target.drive[0].lower() + target.as_posix()[2:]
    else:
        text = target.as_posix()
    seen = []
    with pytest.raises(ToolError, match="did not approve"):
        make_bash_tool(Workspace(project), lambda c, r: seen.append(c) or False).call(
            {"command": f'printf bad > "{text}"'})
    assert seen and not target.exists()


def test_notes_index_does_not_read_redirected_notes(project, tmp_path):
    from familiar.agent.research import notes_index
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "paper.md").write_text("# Notes\n\n## Question: secret\nprivate content", encoding="utf-8")
    directory_link(project / "notes", outside)
    assert notes_index(project) == ""


def test_comfy_references_cannot_follow_a_junction_outside(project, tmp_path):
    from comfy_stand_in import ComfyStandIn
    from image_stand_in import tiny_png
    from test_comfyui import PRESET_YAML, _workflow
    from familiar.tools.images import ImageSettings, comfyui_dir, make_image_tool
    import json

    folder = comfyui_dir()
    folder.mkdir(parents=True)
    (folder / "test.json").write_text(json.dumps(_workflow()), encoding="utf-8")
    (folder / "test.yaml").write_text(PRESET_YAML, encoding="utf-8")
    outside = tmp_path / "pictures"
    outside.mkdir()
    (outside / "reference.png").write_bytes(tiny_png())
    directory_link(project / "linked", outside)
    with ComfyStandIn() as server:
        ImageSettings(service="comfyui", base_url=server.url, model="test").save()
        with pytest.raises(ToolError, match="reference images must be inside"):
            make_image_tool(Workspace(project)).call(
                {"prompt": "a fox", "references": [{"role": "character", "file": "linked/reference.png"}]})
        assert not server.uploads and not server.prompts


def test_generated_output_and_icon_variants_cannot_follow_a_junction(project, tmp_path):
    from image_stand_in import ImageService
    from familiar.tools.images import ImageSettings, make_image_tool

    outside = tmp_path / "outputs"
    outside.mkdir()
    directory_link(project / "images", outside)
    directory_link(project / "charts", outside)
    with ImageService() as server:
        ImageSettings(service="openai", base_url=f"{server.root}/v1").save()
        with pytest.raises(ToolError, match="outside"):
            make_image_tool(Workspace(project)).call({"prompt": "an icon", "icon_sizes": [16, 32]})
        with pytest.raises(ToolError, match="outside"):
            make_chart_tool(Workspace(project)).call({"spec": {"values": [1, 2]}})
        assert not server.requests
    assert not list(outside.iterdir())
