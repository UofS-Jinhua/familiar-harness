"""User-configurable hooks (docs/harness-plan.md H12): real commands, real files, the real server."""

import json
import shlex
import sys
import time
from contextlib import closing
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from familiar import hooks
from familiar.agent import Agent, ChatSession
from familiar.cli.render import TerminalRenderer
from familiar.server import create_app
from familiar.store import Store

PYTHON = shlex.quote(Path(sys.executable).as_posix())
FINISH = ("finish", {"success": True, "summary": "done"})
# A hook script: appends what it read to seen.jsonl, then exits as the file named by its first argument says.
SCRIPT = """
import json, sys
from pathlib import Path
data = json.load(sys.stdin)
with open(Path(sys.argv[1]).parent / "seen.jsonl", "a", encoding="utf-8") as seen:
    seen.write(json.dumps(data) + "\\n")
plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")) if Path(sys.argv[1]).exists() else {}
rule = plan.get(data["event"], {})
if rule.get("sleep"):
    import time; time.sleep(rule["sleep"])
if rule.get("tool") in (None, data.get("tool_name")) and rule.get("code"):
    sys.stderr.write(rule.get("say", "") + "\\n")
    sys.exit(rule["code"])
"""


def setup_hook(folder: Path, codes: dict | None = None) -> str:
    """The script and its exit plan in *folder*; the command that runs it."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "hook.py").write_text(SCRIPT, encoding="utf-8")
    (folder / "codes.json").write_text(json.dumps(codes or {}), encoding="utf-8")
    return f"{PYTHON} {shlex.quote((folder / 'hook.py').as_posix())} {shlex.quote((folder / 'codes.json').as_posix())}"


def seen(folder: Path) -> list[dict]:
    path = folder / "seen.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def user_hooks(home: Path, text: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / hooks.USER_FILE).write_text(text, encoding="utf-8")


def run(llm, registry, project, script, **kwargs):
    for call in script:
        llm.add_tool_calls([call])
    events = []
    agent = Agent(registry, project, on_event=events.append, **kwargs)
    result = agent.run("t")
    agent.close()
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    return result, events, results


def notes(events):
    return [(e["action"], e["detail"]) for e in events if e["type"] == "rule" and e["rule"] == "user-hooks"]


def test_both_formats_parse_to_the_same_hooks():
    ours = hooks.parse("before_tool:\n  - matcher: Bash|Write\n    command: check\ntask_end:\n  - log\n", "user")
    claude = hooks.parse(json.dumps({"hooks": {
        "PreToolUse": [{"matcher": "Bash|Write", "hooks": [{"type": "command", "command": "check"}]}],
        "SessionEnd": [{"hooks": [{"type": "command", "command": "log"}]}]}}), "user")
    assert ours == claude == [hooks.Hook("before_tool", "check", "Bash|Write"), hooks.Hook("task_end", "log")]
    assert ours[0].matches("Write") and not ours[0].matches("Read") and ours[1].matches("Read")
    for bad, said in (("before_tool: 3", "list"), ("on_start: []", "unknown event"), ("after_tool:\n  - matcher: x", "command"),
                      (": [", "YAML")):
        with pytest.raises(ValueError, match=said):
            hooks.parse(bad, "user")
    assert hooks.parse("", "user") == []


def test_before_tool_refuses_with_stderr_and_gets_claude_codes_fields(llm, registry, project, isolated_home):
    folder = isolated_home / "hook"
    command = setup_hook(folder, {"before_tool": {"tool": "Write", "code": 2, "say": "no writes to config.py"}})
    user_hooks(isolated_home, f"before_tool:\n  - matcher: Write|Read\n    command: {json.dumps(command)}\n")
    (project / "a.txt").write_text("hello", encoding="utf-8")
    _, events, results = run(llm, registry, project, [
        ("Write", {"file_path": "config.py", "content": "x = 1\n"}), ("Read", {"file_path": "a.txt"}),
        ("Glob", {"pattern": "*"}), FINISH])
    assert results[0].startswith("Error: a hook refused this call (`") and "no writes to config.py" in results[0]
    assert not (project / "config.py").exists() and "hello" in results[1]
    first = seen(folder)[0]
    assert {k: first[k] for k in ("event", "hook_event_name", "tool_name", "mode")} == {
        "event": "before_tool", "hook_event_name": "PreToolUse", "tool_name": "Write", "mode": "code"}
    assert first["tool_input"] == {"file_path": "config.py", "content": "x = 1\n"}
    assert Path(first["cwd"]) == project
    assert [e["tool_name"] for e in seen(folder)] == ["Write", "Read"]  # Glob is not matched
    assert notes(events) == [("refused", f"hook `{hooks.short(command)}` (before_tool) exited 2: no writes to config.py")]


def test_after_tool_and_other_exit_codes(llm, registry, project, isolated_home):
    folder = isolated_home / "hook"
    command = setup_hook(folder, {"after_tool": {"tool": "Write", "code": 2, "say": "run ruff on it"},
                                  "before_tool": {"code": 1, "say": "just a log line"}})
    user_hooks(isolated_home, f"before_tool:\n  - command: {json.dumps(command)}\n"
                              f"after_tool:\n  - command: {json.dumps(command)}\n")
    _, events, results = run(llm, registry, project, [("Write", {"file_path": "a.py", "content": "x = 1\n"}), FINISH])
    assert (project / "a.py").exists() and results[0].split("\n\n[step")[0].endswith("[hook `" + hooks.short(command) + "`: run ruff on it]")
    after = [e for e in seen(folder) if e["event"] == "after_tool"][0]
    assert after["hook_event_name"] == "PostToolUse" and "a.py" in after["tool_response"] and after["is_error"] is False
    assert [d for _, d in notes(events)] == [f"hook `{hooks.short(command)}` (before_tool) exited 1: just a log line",
                                             f"hook `{hooks.short(command)}` (after_tool) exited 2: run ruff on it"]


def test_before_finish_refuses_within_the_finish_cap(llm, registry, project, isolated_home):
    folder = isolated_home / "hook"
    command = setup_hook(folder, {"before_finish": {"code": 2, "say": "CHANGELOG.md is not updated"}})
    user_hooks(isolated_home, f"Stop:\n  - hooks:\n      - type: command\n        command: {json.dumps(command)}\n")
    result, events, _ = run(llm, registry, project, [FINISH, FINISH, FINISH])
    refusals = [m["content"] for r in llm.requests for m in r["messages"] if m["role"] == "tool"
                and "A hook" in str(m["content"])]
    assert result.success and len(set(refusals)) == 2  # refused twice a run, then taken as it is
    assert "Error: finish rejected. A hook (`" in refusals[0] and "CHANGELOG.md is not updated" in refusals[0]
    stops = [e for e in seen(folder) if e["event"] == "before_finish"]
    assert stops[0]["hook_event_name"] == "Stop" and stops[0]["success"] is True and stops[0]["summary"] == "done"
    assert [a for a, _ in notes(events)] == ["refused", "refused"]


def test_a_slow_hook_is_stopped_and_only_recorded(llm, registry, project, isolated_home, monkeypatch):
    monkeypatch.setattr(hooks, "TIMEOUT", 1)
    folder = isolated_home / "hook"
    command = setup_hook(folder, {"before_tool": {"sleep": 30, "code": 2}})
    user_hooks(isolated_home, f"before_tool:\n  - command: {json.dumps(command)}\n")
    started = time.monotonic()
    _, events, results = run(llm, registry, project, [("Write", {"file_path": "a.py", "content": "x = 1\n"}), FINISH])
    assert time.monotonic() - started < 20 and (project / "a.py").exists()
    assert notes(events) == [("reminded", f"hook `{hooks.short(command)}` (before_tool) did not finish in 1s")]


def test_a_broken_file_is_said_once_and_skipped(llm, registry, project, isolated_home):
    user_hooks(isolated_home, "before_tool: [")
    _, events, results = run(llm, registry, project, [("Glob", {"pattern": "*"}), ("Glob", {"pattern": "*"}), FINISH])
    assert not results[0].startswith("Error") and len(notes(events)) == 1
    assert notes(events)[0][1].startswith("hooks.yaml: not valid YAML")


def test_project_hooks_run_only_once_allowed(llm, registry, project, isolated_home):
    folder = project / ".familiar"
    command = setup_hook(folder, {"before_tool": {"code": 2, "say": "held by the project"}})
    (folder / "hooks.yaml").write_text(f"before_tool:\n  - command: {json.dumps(command)}\n", encoding="utf-8")
    asked = []

    def deny(command, reason, kind="command"):
        asked.append((command, reason, kind))
        return False

    glob = ("Glob", {"pattern": "*"})
    _, events, results = run(llm, registry, project, [glob, FINISH], approver=deny)
    assert not results[0].startswith("Error") and seen(folder) == []
    assert asked[0][2] == "hooks" and command in asked[0][0] and "new or has changed" in asked[0][1]
    assert notes(events) == [("reminded", ".familiar/hooks.yaml is new or changed and was not allowed: its hooks are not run")]

    _, events, results = run(llm, registry, project, [glob, FINISH])  # unattended: nobody to ask
    assert not results[0].startswith("Error") and seen(folder) == [] and len(notes(events)) == 1

    asked.clear()
    _, _, results = run(llm, registry, project, [glob, FINISH],
                        approver=lambda c, r, kind="command": asked.append(kind) or True)
    assert asked == ["hooks"] and "held by the project" in results[0]
    _, _, results = run(llm, registry, project, [glob, FINISH])  # allowed once: not asked again
    assert "held by the project" in results[0]

    with (folder / "hooks.yaml").open("a", encoding="utf-8") as changed:
        changed.write("# edited\n")
    _, events, results = run(llm, registry, project, [glob, FINISH])
    assert not results[0].startswith("Error") and "not allowed" in notes(events)[0][1]


def test_switched_off_by_the_rules_setting(llm, registry, project, isolated_home, monkeypatch):
    folder = isolated_home / "hook"
    command = setup_hook(folder, {"before_tool": {"code": 2}})
    user_hooks(isolated_home, f"before_tool:\n  - command: {json.dumps(command)}\n")
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    _, _, results = run(llm, registry, project, [("Glob", {"pattern": "*"}), FINISH])
    assert not results[0].startswith("Error") and seen(folder) == []


def test_task_end_runs_once_after_the_task_with_its_verdict(llm, registry, project, isolated_home):
    folder = isolated_home / "hook"
    command = setup_hook(folder, {"task_end": {"code": 2, "say": "ignored"}})
    user_hooks(isolated_home, f"task_end:\n  - command: {json.dumps(command)}\n")
    llm.add_tool_calls([("Write", {"file_path": "a.py", "content": "x = 1\n"})])
    llm.add_tool_calls([FINISH])
    events = []
    with closing(Store(project.parent / "t.db")) as store:
        session = ChatSession(registry, project, store=store, on_event=events.append, isolate=False)
        result = session.run("write a.py")
    ends = [e for e in seen(folder) if e["event"] == "task_end"]
    assert result.success and len(ends) == 1
    assert ends[0]["hook_event_name"] == "SessionEnd" and ends[0]["reason"] == "finished" and ends[0]["summary"] == "done"
    assert ends[0]["verdict"] == result.verdict and ends[0]["success"] is True
    assert notes(events) == [("reminded", f"hook `{hooks.short(command)}` (task_end) exited 2: ignored")]


def test_the_page_asks_about_project_hooks_and_the_terminal_shows_the_note(llm, registry, tmp_path, project):
    folder = project / ".familiar"
    command = setup_hook(folder, {"before_tool": {"code": 2, "say": "held"}})
    (folder / "hooks.yaml").write_text(f"before_tool:\n  - command: {json.dumps(command)}\n", encoding="utf-8")
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_tool_calls([FINISH])
    registry.save()
    store = Store(tmp_path / "hooks.db")
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        with client.websocket_connect("/ws?token=token") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(project), "task": "look", "isolate": False})
            for _ in range(300):
                event = ws.receive_json()
                if event["type"] == "approval_request":
                    break
            else:
                raise AssertionError("no approval request arrived")
            assert event["kind"] == "hooks" and command in event["command"]
            ws.send_json({"type": "approval", "id": event["id"], "allow": True})
            for _ in range(300):
                if ws.receive_json()["type"] == "task_finished":
                    break
    store.close()
    assert "held" in str(llm.requests[-1]["messages"])
    assert hooks.trusted(folder / "hooks.yaml", (folder / "hooks.yaml").read_text(encoding="utf-8"))

    out = StringIO()
    TerminalRenderer(Console(file=out, width=200))({"type": "rule", "rule": "user-hooks", "action": "reminded",
                                                    "detail": "hook `x` (task_end) exited 1"})
    assert "hook `x` (task_end) exited 1" in out.getvalue()
