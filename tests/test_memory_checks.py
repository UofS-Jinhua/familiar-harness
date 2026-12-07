"""H22: a correction the program can decide is proposed as a check, kept as a project hook, and enforced."""

import shlex
import sys
from contextlib import closing
from io import StringIO
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from rich.console import Console

from familiar import hooks
from familiar.agent import Agent, ChatSession
from familiar.agent.prompts import finish_memory_schema
from familiar.cli.render import TerminalRenderer
from familiar.memory import clean_proposals, memory_path
from familiar.server import create_app
from familiar.store import Store

RULES = "memory-from-corrections,memory-types,carry-steers,memory-checks,user-hooks"
SCRIPT = "if grep -q 'print('; then\n  echo 'use logging, not print' >&2\n  exit 2\nfi"
CHECK = {"type": "check", "text": "The user wants logging instead of print", "event": "before_tool",
         "matcher": "Write|Edit", "script": SCRIPT}
FINISH = ("finish", {"success": True, "summary": "Completed"})


@pytest.fixture(autouse=True)
def rules(monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", RULES)


def queue(llm, *calls):
    for call in calls:
        llm.add_tool_calls([call])


def test_a_correction_is_proposed_as_a_check_kept_and_then_enforced(llm, registry, project):
    queue(llm, ("Glob", {"pattern": "*"}), FINISH,
          ("finish", {"success": True, "summary": "Completed", "remember": [CHECK]}))
    events = []
    with closing(Store()) as store:
        chat = ChatSession(registry, project, store=store, isolate=False, subtasks=False,
                           model_commit_messages=False)

        def observe(event):
            events.append(event)
            if event["type"] == "tool_call" and event["name"] == "Glob":
                chat.steer("Do not use print for debugging here, use logging")

        chat.on_event = observe
        assert chat.run("Inspect the project").success
        reminder = llm.requests[2]["messages"][-1]["content"]
        assert "Can a test in the project's own suite catch it?" in reminder
        assert "propose it in remember as a check" in reminder
        proposed = next(e for e in events if e["type"] == "finish")["remember"]
        assert proposed == [{**CHECK, "scope": "project"}]
        assert not (project / hooks.PROJECT_FILE).exists() and not memory_path(project).exists()

        with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
            kept = client.post("/api/memory", headers={"Authorization": "Bearer t0ken"},
                               json={"chat_id": chat.chat_id, "task_id": chat.task_id, "facts": proposed})
            assert kept.status_code == 200 and kept.json()["added"] == [CHECK["text"]]
        assert [e["items"] for e in store.events(chat.task_id) if e["type"] == "memory_kept"] == [proposed]

    path = project / hooks.PROJECT_FILE
    text = path.read_text(encoding="utf-8")
    assert "command: |" in text and "why: The user wants logging instead of print" in text
    assert hooks.parse(text, "project") == [hooks.Hook("before_tool", SCRIPT, "Write|Edit", "project")]
    assert hooks.trusted(path, text) and not memory_path(project).exists()

    # The next task, unattended: the kept check runs (the user's Keep allowed it) and holds the same mistake.
    queue(llm, ("Write", {"file_path": "a.py", "content": "print('debug')\n"}),
          ("Write", {"file_path": "a.py", "content": "import logging\nlogging.debug('debug')\n"}), FINISH)
    agent = Agent(registry, project, on_event=lambda e: None)
    assert agent.run("t").success
    agent.close()
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert "use logging, not print" in results[0] and not results[1].startswith("Error")
    assert (project / "a.py").read_text(encoding="utf-8").startswith("import logging")


def test_a_preference_alone_is_still_asked_whether_a_check_could_catch_it(llm, registry, project, monkeypatch):
    preference = {"type": "preference", "text": "Use logging instead of print", "scope": "project"}
    with_preference = ("finish", {"success": True, "summary": "Completed", "remember": [preference]})
    events = []

    def go():
        with closing(Store()) as store:
            chat = ChatSession(registry, project, store=store, isolate=False, subtasks=False,
                               model_commit_messages=False)

            def observe(event):
                events.append(event)
                if event["type"] == "tool_call" and event["name"] == "Glob":
                    chat.steer("Do not use print here, use logging")

            chat.on_event = observe
            return chat.run("Inspect")

    queue(llm, ("Glob", {"pattern": "*"}), with_preference,
          ("finish", {"success": True, "summary": "Completed", "remember": [preference, CHECK]}))
    assert go().success
    reminder = llm.requests[2]["messages"][-1]["content"]
    assert "You remembered a preference for it." in reminder and "keep the preference in remember" in reminder
    finish = [e for e in events if e["type"] == "finish"][-1]
    assert [item["type"] for item in finish["remember"]] == ["check"]  # the preference was saved directly
    assert "Use logging instead of print" in memory_path(project).read_text(encoding="utf-8")

    # With checks off, a preference is the answer, as before H22: no reminder.
    monkeypatch.setenv("FAMILIAR_RULES", "memory-from-corrections,memory-types,carry-steers")
    events.clear()
    queue(llm, ("Glob", {"pattern": "*"}), with_preference)
    assert go().success
    assert not any(e["type"] == "rule" and e["rule"] == "memory-from-corrections" for e in events)


def test_a_matcher_on_finish_or_the_end_of_a_task_is_ignored():
    for event in ("before_finish", "task_end"):
        assert hooks.Hook(event, "exit 0", "Write|Edit").matches("")
    assert not hooks.Hook("before_tool", "exit 0", "Write|Edit").matches("Bash")


def test_keeping_a_check_does_not_vouch_for_a_file_that_was_not_allowed(project):
    path = project / hooks.PROJECT_FILE
    path.parent.mkdir(parents=True)
    path.write_text("hooks:\n  PreToolUse:\n    - matcher: Bash\n      hooks:\n        - type: command\n"
                    "          command: echo earlier\n", encoding="utf-8")
    hooks.add_check(project, "before_tool", "", "exit 0", "one more")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert list(data["hooks"]) == ["PreToolUse"]  # the file's own key for the event, inside its own wrapper
    assert [h.command for h in hooks.parse(path.read_text(encoding="utf-8"), "project")] == ["echo earlier", "exit 0"]
    assert not hooks.trusted(path, path.read_text(encoding="utf-8"))

    hooks.trust(path, path.read_text(encoding="utf-8"))  # allowed now: the next Keep keeps it allowed
    hooks.add_check(project, "before_finish", "", "exit 0", "and another")
    assert hooks.trusted(path, path.read_text(encoding="utf-8"))

    path.write_text("- not a mapping\n", encoding="utf-8")
    with pytest.raises(ValueError, match="add the check by hand"):
        hooks.add_check(project, "before_tool", "", "exit 0", "x")


def test_proposals_that_could_not_run_are_dropped_with_a_notice(project):
    said = []
    bad = [{**CHECK, "event": "on_save"}, {**CHECK, "script": " "}, {**CHECK, "matcher": "("},
           {**CHECK, "script": "x" * 2001}, {**CHECK, "text": ""}]
    assert clean_proposals(bad, project, report=said.append) == []
    assert len(said) == 5 and "needs a reason, an event" in said[0]
    claude = clean_proposals([{**CHECK, "event": "PreToolUse"}, CHECK], project)
    assert [c["event"] for c in claude] == ["before_tool"]  # Claude Code's name, and the duplicate dropped


def test_the_schema_offers_checks_only_while_the_feature_is_on(monkeypatch):
    items = finish_memory_schema()["function"]["parameters"]["properties"]["remember"]["items"]
    assert "check" in items["properties"]["type"]["enum"] and "script" in items["properties"]
    monkeypatch.setenv("FAMILIAR_RULES", "memory-from-corrections,memory-types")
    items = finish_memory_schema()["function"]["parameters"]["properties"]["remember"]["items"]
    assert "check" not in items["properties"]["type"]["enum"] and "script" not in items["properties"]


PY = shlex.quote(Path(sys.executable).as_posix())


@pytest.mark.parametrize("script,error", [
    (f"{PY} -c 'import no_such_module_here'", "ModuleNotFoundError"),  # exits 1
    ("if then fi", "syntax error"),  # bash exits 2 for its own syntax error: not a refusal
])
def test_a_check_that_fails_on_a_harmless_call_is_not_kept(project, script, error):
    with pytest.raises(ValueError, match=f"not kept: .*{error}"):
        hooks.add_check(project, "before_tool", "Write|Edit", script, "why")
    assert not (project / hooks.PROJECT_FILE).exists()
    # A check that refuses (exit 2 with its reason) is a working check, and is kept.
    hooks.add_check(project, "before_tool", "Write|Edit", "echo no >&2; exit 2", "refuses every write")
    assert (project / hooks.PROJECT_FILE).is_file()


def test_hooks_that_failed_in_a_task_come_with_its_result(llm, registry, project):
    path = project / hooks.PROJECT_FILE
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"before_tool": [
        {"command": "echo starting >&2; echo 'NameError: x' >&2; exit 1"},
        {"command": "if then fi"},
        {"matcher": "Bash", "command": "echo 'not here' >&2; exit 2"}]}), encoding="utf-8")
    hooks.trust(path, path.read_text(encoding="utf-8"))
    queue(llm, ("Glob", {"pattern": "*"}), ("Glob", {"pattern": "*.py"}), FINISH)
    events = []
    agent = Agent(registry, project, on_event=events.append)
    result = agent.run("t")
    agent.close()
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert not any(r.startswith("Error") for r in results[:2])  # the broken ones refused nothing
    finish = next(e for e in events if e["type"] == "finish")
    assert finish["hook_failures"] == result.hook_failures and len(result.hook_failures) == 2
    assert result.hook_failures[0].endswith("(before_tool) exited 1: NameError: x")  # the last line, not the first
    assert "syntax error" in result.hook_failures[1]

    out = StringIO()
    TerminalRenderer(Console(file=out, width=300, color_system=None))(finish)
    assert "hooks that failed and checked nothing (fix them in hooks.yaml):\n- hook `echo starting" in out.getvalue()
