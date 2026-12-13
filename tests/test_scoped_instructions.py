"""H16: scoped rules use real files, successful tools and append-only HTTP conversations."""

from contextlib import closing
from io import StringIO

import pytest
from rich.console import Console

from familiar.agent import Agent, ChatSession
from familiar.agent.checks import CheckLog
from familiar.agent.prompts import format_instructions, root_instructions
from familiar.agent.rules import EXCLUDED_INSTRUCTION_DIRS, RunState, ScopedInstructions, default_rules
from familiar.audit import collect, summarize
from familiar.cli.render import TerminalRenderer
from familiar.store import Store
from tests.test_agent_loop import assert_append_only
from tests.test_workspace_ui import BROWSER, browser_page, ui_server

FINISH = ("finish", {"success": True, "summary": "done"})


def write(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def loads(events):
    return [e for e in events if e["type"] == "instructions" and e["at"] == "load"]


def messages(llm):
    return [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]


def run(llm, registry, project, calls, **options):
    for call in calls:
        llm.add_tool_calls([call])
    llm.add_tool_calls([FINISH])
    events = []
    agent = Agent(registry, project, on_event=events.append, edit_diagnostics=False, **options)
    try:
        assert agent.run("read or update the project").success
    finally:
        agent.close()
    return events


def test_long_root_does_not_starve_short_file(project):
    write(project, "AGENTS.md", "A" * 66 + "\n" + ("a" * 66 + "\n") * 500)
    short = "Keep the API public.\n" * 12
    write(project, "CLAUDE.md", short)
    files = root_instructions(project)
    assert files[0].truncated and not files[1].truncated
    assert files[1].text == short.rstrip() and sum(f.tokens for f in files) <= 4000
    assert short.rstrip() in format_instructions(root_instructions(project))[1]


@pytest.mark.parametrize("count", [2, 4])
def test_long_root_files_each_get_a_quarter(project, count):
    # Every line costs exactly 20 tokens, so whole lines fill the 1,000-token floor.
    names = ["AGENTS.md", "CLAUDE.md"] if count == 2 else ["AGENTS.md", "FAMILIAR.md", "LOCALAGENT.md", "CLAUDE.md"]
    for name, letter in zip(names, "abcd"):
        write(project, name, (letter * 66 + "\n") * 400)
    files = root_instructions(project)
    assert [f.tokens for f in files] == ([3000, 1000] if count == 2 else [1000] * 4)
    assert all(f.truncated for f in files)


@pytest.mark.parametrize("long", [False, True])
def test_single_root_and_disabled_budget_match_legacy_text(project, monkeypatch, long):
    line = "a" * 66
    write(project, "AGENTS.md", (line + "\n") * (300 if long else 3))
    expected = "\n".join([line] * (200 if long else 3))
    if long:
        expected += ("\n\n[Cut here to keep every request small: AGENTS.md goes on from line 201 (of 300). "
                     "Read the rest when the task touches what it may cover.]")
    assert format_instructions(root_instructions(project)) == ("AGENTS.md", expected)
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    assert format_instructions(root_instructions(project)) == ("AGENTS.md", expected)
    if long:
        write(project, "CLAUDE.md", "short rule")
        assert format_instructions(root_instructions(project))[1] == (
            "## From AGENTS.md\n\n" + "\n".join([line] * 200)
            + "\n\n[Cut here to keep every request small: AGENTS.md goes on from line 201 (of 300); "
            "CLAUDE.md (1 lines) is not shown. Read the rest when the task touches what it may cover.]")


def test_read_loads_once_preserves_system_and_history(llm, registry, project):
    write(project, "AGENTS.md", "Root rule.")
    write(project, "frontend/AGENTS.md", "Use the public component API.")
    write(project, "frontend/src/app.ts", "first")
    write(project, "frontend/src/other.ts", "second")
    events = run(llm, registry, project, [("Read", {"file_path": "frontend/src/app.ts"}),
                                          ("Read", {"file_path": "frontend/src/other.ts"})])
    tools = messages(llm)
    assert "first" in tools[0] and tools[0].index("first") < tools[0].index("[Project rules from frontend/AGENTS.md;")
    assert "they apply to files under frontend/]" in tools[0]
    assert "Use the public component API." in tools[0] and "Project rules" not in tools[1]
    assert "Root rule." not in "\n".join(tools)
    assert len(loads(events)) == 1
    root = next(e for e in events if e["type"] == "instructions" and e["at"] == "task_start")
    assert events.index(root) == next(i for i, e in enumerate(events) if e["type"] == "task_start") + 1
    assert root["files"] == [{"path": "AGENTS.md", "tokens": 4, "truncated": False, "scope": ""}]
    assert loads(events)[0]["files"][0]["scope"] == "frontend"
    assert_append_only(llm.requests)
    assert all(r["messages"][0] == llm.requests[0]["messages"][0] for r in llm.requests)


def test_nested_order_dedup_and_pointers_match_root(llm, registry, project):
    outer = "Outer rules apply to every service."
    write(project, "services/AGENTS.md", outer)
    write(project, "services/FAMILIAR.md", outer)
    write(project, "services/LOCALAGENT.md", "See AGENTS.md")
    write(project, "services/api/CLAUDE.md", "Inner rules apply to the API.")
    write(project, "services/api/a.py", "pass")
    events = run(llm, registry, project, [("Read", {"file_path": "services/api/a.py"})])
    assert [f["path"] for f in loads(events)[0]["files"]] == ["services/AGENTS.md", "services/api/CLAUDE.md"]
    assert messages(llm)[0].index(outer) < messages(llm)[0].index("Inner rules")


@pytest.mark.parametrize("tool", ["Edit", "Write", "Grep", "Grep-file", "Read-directory"])
def test_successful_file_tools_load_rules(llm, registry, project, tool):
    write(project, "api/AGENTS.md", "API rule")
    write(project, "api/a.txt", "old text")
    if tool == "Edit":
        # The file has to be read first. Add the rules on disk only when the model starts its Edit,
        # so that the Edit, rather than that prerequisite Read, is what first discovers them.
        (project / "api/AGENTS.md").unlink()
        events = []

        def record(event):
            events.append(event)
            if event["type"] == "tool_call" and event["name"] == "Edit":
                write(project, "api/AGENTS.md", "API rule")

        agent = Agent(registry, project, edit_diagnostics=False, on_event=record)
        llm.add_tool_calls([("Read", {"file_path": "api/a.txt"})])
        llm.add_tool_calls([("Edit", {"file_path": "api/a.txt", "old_string": "old", "new_string": "new"})])
        llm.add_tool_calls([FINISH])
        try:
            assert agent.run("edit the API").success
        finally:
            agent.close()
    else:
        call = {"Write": ("Write", {"file_path": "api/new.txt", "content": "new"}),
                "Grep": ("Grep", {"path": "api", "pattern": "old"}),
                "Grep-file": ("Grep", {"path": "api/a.txt", "pattern": "old"}),
                "Read-directory": ("Read", {"file_path": "api"})}[tool]
        events = run(llm, registry, project, [call])
    assert len(loads(events)) == 1 and "API rule" in messages(llm)[-1]


@pytest.mark.parametrize("call", [
    ("Read", {"file_path": "api/missing.txt"}),
    ("Edit", {"file_path": "api/a.txt", "old_string": "old", "new_string": "new"}),
    ("Write", {"file_path": "api/a.txt", "content": "new"}),
    ("Grep", {"path": "api/missing", "pattern": "old"}),
    ("Glob", {"path": "api", "pattern": "*"}),
    ("Bash", {"command": "cd api && pwd"}),
    ("Grep", {"pattern": "old"}),
])
def test_errors_and_unscoped_tools_do_not_load(llm, registry, project, call):
    write(project, "api/AGENTS.md", "API rule")
    write(project, "api/a.txt", "old")
    events = run(llm, registry, project, [call])
    assert not loads(events) and "Project rules from" not in messages(llm)[0]


@pytest.mark.parametrize("excluded", sorted(EXCLUDED_INSTRUCTION_DIRS))
def test_third_party_rules_are_excluded(llm, registry, project, excluded):
    write(project, "api/AGENTS.md", "project rule")
    write(project, f"api/{excluded}/pkg/AGENTS.md", "untrusted package rule")
    write(project, f"api/{excluded}/pkg/a.txt", "content")
    events = run(llm, registry, project, [("Read", {"file_path": f"api/{excluded}/pkg/a.txt"})])
    assert not loads(events) and "untrusted package rule" not in messages(llm)[0]


def test_outside_symlink_rules_are_not_read(llm, registry, project, tmp_path):
    outside = tmp_path / "outside"
    write(outside, "AGENTS.md", "outside secret rule")
    write(outside, "a.txt", "outside")
    try:
        (project / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    events = run(llm, registry, project, [("Read", {"file_path": "linked/a.txt"})])
    assert not loads(events)
    (project / "api").mkdir()
    (project / "api/AGENTS.md").symlink_to(outside / "AGENTS.md")
    write(project, "api/a.txt", "inside")
    events = run(llm, registry, project, [("Read", {"file_path": "api/a.txt"})])
    assert not loads(events) and "outside secret rule" not in messages(llm)[0]


def test_read_rule_itself_marks_loaded_without_duplicate(llm, registry, project):
    write(project, "api/AGENTS.md", "API rule")
    write(project, "api/a.txt", "content")
    events = run(llm, registry, project, [("Read", {"file_path": "api/AGENTS.md"}),
                                          ("Read", {"file_path": "api/a.txt"})])
    assert len(loads(events)) == 1 and "API rule" in messages(llm)[0]
    assert all("Project rules from" not in text for text in messages(llm))


def test_scoped_cut_says_where_to_read_on(llm, registry, project):
    write(project, "api/AGENTS.md", ("a" * 66 + "\n") * 100)
    write(project, "api/a.txt", "content")
    events = run(llm, registry, project, [("Read", {"file_path": "api/a.txt"})])
    assert loads(events)[0]["files"] == [{"path": "api/AGENTS.md", "tokens": 1500, "truncated": True, "scope": "api"}]
    assert "api/AGENTS.md goes on from line 76 (of 100). Read the rest" in messages(llm)[0]


@pytest.mark.parametrize("extension", [False, True])
def test_new_conversation_loads_again(llm, registry, project, extension):
    write(project, "api/AGENTS.md", "API rule")
    write(project, "api/a.txt", "old\nsecond\nthird")
    first = ("Write", {"file_path": "api/new.txt", "content": "new"}) if extension else ("Read", {"file_path": "api/a.txt"})
    llm.add_tool_calls([first])
    if extension:
        for start in range(1, 4):
            llm.add_tool_calls([("Read", {"file_path": "api/a.txt", "start_line": start})])
    llm.add_text("## Done\nRead API.\n## Next\nRead it again.")
    llm.add_tool_calls([("Read", {"file_path": "api/a.txt"})])
    llm.add_tool_calls([FINISH])
    events = []
    agent = Agent(registry, project, max_steps=4 if extension else 10, edit_diagnostics=False)

    def record(event):
        events.append(event)
        if not extension and event["type"] == "instructions" and event["at"] == "load" and len(loads(events)) == 1:
            agent.request_handoff()

    agent.on_event = record
    try:
        assert agent.run("continue across conversations").success
    finally:
        agent.close()
    assert len(loads(events)) == 2
    assert llm.requests[0]["messages"][0] == llm.requests[-1]["messages"][0]


def test_subagent_has_its_own_load_cache_and_persistence(llm, registry, project):
    registry.models["test"].context_length = 32768
    write(project, "api/AGENTS.md", "API rule")
    write(project, "api/a.txt", "content")
    llm.add_tool_calls([("Read", {"file_path": "api/a.txt"})])
    llm.add_tool_calls([("Task", {"instructions": "Read api/a.txt and report", "read_only": True})])
    llm.add_tool_calls([("Read", {"file_path": "api/a.txt"})])
    llm.add_tool_calls([FINISH])
    llm.add_tool_calls([FINISH])
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False, model_commit_messages=False)
        assert chat.run("read then delegate").success
        audits = collect(store)
        assert summarize(audits)["scoped_instruction_loads"] == 2
        assert sorted(a.scoped_instruction_loads for a in audits) == [1, 1]
        for task in store.tasks(chat.chat_id):
            assert len(loads(store.events(task.id))) == 1


@pytest.mark.parametrize("mode", ["code", "write", "research", "chat", "reader"])
@pytest.mark.parametrize("read_only", [False, True])
def test_all_modes_and_agents_apply(llm, registry, project, mode, read_only):
    assert ScopedInstructions().applies(RunState(mode, "light", read_only, True, 1, None, CheckLog()))
    write(project, "api/AGENTS.md", "API rule")
    write(project, "api/a.txt", "content")
    events = run(llm, registry, project, [("Read", {"file_path": "api/a.txt"})], mode=mode, read_only=read_only)
    assert len(loads(events)) == 1 and "API rule" in messages(llm)[0]


def test_disabled_rule_preserves_replay(llm, registry, project, monkeypatch):
    write(project, "api/AGENTS.md", "API rule")
    write(project, "api/a.txt", "content")
    setting = ",".join(r.name for r in default_rules() if r.name != "scoped-instructions")
    runs = []
    for value in (setting, setting + ",unused-rule"):
        monkeypatch.setenv("FAMILIAR_RULES", value)
        before = len(llm.requests)
        events = run(llm, registry, project, [("Read", {"file_path": "api/a.txt"})])
        assert not any(e["type"] == "instructions" for e in events)
        runs.append(([r["messages"] for r in llm.requests[before:]],
                     [(e["type"], e.get("output")) for e in events if e["type"] in ("rule", "notice", "tool_result")]))
    assert runs[0] == runs[1]


def test_cli_instructions_lines():
    stream = StringIO()
    renderer = TerminalRenderer(Console(file=stream, width=160, color_system=None))
    files = [{"path": "AGENTS.md", "tokens": 1234, "truncated": True, "scope": ""}]
    renderer({"type": "instructions", "files": files, "at": "task_start"})
    renderer({"type": "instructions", "files": files, "at": "load"})
    assert "Project rules: AGENTS.md (1,234 tokens, truncated)" in stream.getvalue()
    assert "Loaded project rules:" in stream.getvalue()


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_instructions_in_shipped_ui_and_reload(llm, registry, project, tmp_path, language):
    write(project, "AGENTS.md", "Root rule.")
    write(project, "api/AGENTS.md", ("a" * 66 + "\n") * 100)
    write(project, "api/a.txt", "content")
    llm.add_tool_calls([("Read", {"file_path": "api/a.txt"})])
    llm.add_tool_calls([FINISH])
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False, model_commit_messages=False)
        assert chat.run("read scoped files").success
        registry.save()
        store.open_folder(project)
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": language})
        expected = (["Project rules: AGENTS.md (4 tokens)", "Loaded project rules: api/AGENTS.md (1,500 tokens, truncated)"]
                    if language == "en" else ["项目规则：AGENTS.md（4 token）", "已加载规则：api/AGENTS.md（1,500 token，已截断）"])
        with ui_server(tmp_path) as url, browser_page(url) as page:
            for n in range(2):
                page.click(".chat-row")
                for text in expected:
                    page.wait(f"[...document.querySelectorAll('.main .info')].some(e => e.innerText === {text!r})")
                    assert page.js(f"[...document.querySelectorAll('.main .info')].filter(e => e.innerText === {text!r}).length") == 1
                page.shot(f"instructions-{language}-{n}")
                if not n:
                    page.js("location.reload()")
                    page.wait("document.querySelectorAll('.main .finish').length === 0 && !!document.querySelector('.chat-row')")
