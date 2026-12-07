"""Escape hatches (H23): lines a task added that silence a check are named once before it may finish."""

from io import StringIO
from pathlib import Path, PurePosixPath

import pytest
from rich.console import Console

from familiar.agent import Agent, escapes
from familiar.agent.rules import EscapeHatches
from familiar.cli.render import TerminalRenderer
from familiar.tools.workspace import Workspace

FINISH = ("finish", {"success": True, "summary": "done"})


def allow(*_args, **_kwargs) -> bool:
    return True


def run(llm, registry, project, script):
    for calls in script:
        llm.add_tool_calls(calls if isinstance(calls, list) else [calls])
    events = []
    result = Agent(registry, Workspace(project), on_event=events.append, approver=allow).run("t")
    return result, events


def rules(events):
    return [(e["rule"], e["action"]) for e in events if e["type"] == "rule"]


def finish_event(events):
    return next(e for e in events if e["type"] == "finish")


def labels(path: str, text: str) -> list[str]:
    return [label for _, label, _ in escapes.find(PurePosixPath(path), text)]


def test_the_markers_by_language_and_by_test_file():
    assert labels("a.py", "import os  # noqa: F401\nx = f()  # type: ignore[attr]\n") == ["# noqa", "# type: ignore"]
    assert labels("a.py", "try:\n    f()\nexcept Exception:\n    pass\n") == ["except: pass"]
    assert labels("a.py", "try:\n    f()\nexcept ValueError: pass\n") == ["except: pass"]
    # A handler that does something after pass, or anything but pass, is not swallowing.
    assert labels("a.py", "try:\n    f()\nexcept ValueError:\n    pass\n    log()\n") == []
    assert labels("a.py", "try:\n    f()\nexcept ValueError:\n    raise\n") == []
    assert labels("tests/test_a.py", "@pytest.mark.skip('flaky')\ndef test_x():\n    time.sleep(1)\n") == [
        "skipped test", "sleep in a test"]
    assert labels("src/a.py", "time.sleep(1)\n") == []  # a wait is a hatch only in a test
    assert labels("ui/app.ts", "// @ts-ignore\nconst x = y as any;\n/* eslint-disable */\n") == [
        "@ts-ignore", "as any", "eslint-disable"]
    assert labels("ui/app.test.tsx", "it.skip('x', () => {});\nxit('y');\nsetTimeout(done, 50);\n") == [
        "skipped test", "skipped test", "timer in a test"]
    assert labels("ui/app.ts", "setTimeout(tick, 50);\n") == []
    assert labels("README.md", "# noqa\n") == [] and not escapes.covered(Path("README.md"))


@pytest.mark.parametrize(("relative", "expected"), [
    ("src/app.js", False), ("tests/app.js", True), ("web/e2e/login.js", True), ("src/app.spec.ts", True),
])
def test_is_test_uses_workspace_relative_paths(relative, expected):
    """Test folders and names count inside the project only."""
    assert escapes.is_test(PurePosixPath(relative)) is expected


def test_only_the_added_lines_count(tmp_path):
    relative = PurePosixPath("a.py")
    path = tmp_path / "a.py"
    path.write_text("import os  # noqa\nimport sys  # noqa\n", encoding="utf-8")
    before = escapes.baseline(path, relative)
    path.write_text("import sys  # noqa\nimport re  # noqa\nimport os  # noqa\n", encoding="utf-8")
    assert escapes.added(path, relative, before) == [(2, "# noqa", "import re  # noqa")]
    path.write_text("import os\n", encoding="utf-8")  # removing the ones that were there is not adding
    assert escapes.added(path, relative, before) == []
    assert escapes.baseline(tmp_path / "new.py", PurePosixPath("new.py")) == {}


def test_a_file_is_counted_against_the_task_start(tmp_path):
    """The task start replaces later counts, but an unreadable start uses a recorded count when available."""
    ws = Workspace(tmp_path)
    rule = EscapeHatches()
    old = "old = 1  # noqa\n"
    added = "added = 2  # noqa\n"
    a = ws.resolve("a.py")
    a.write_text(old + added, encoding="utf-8")
    rule._before[a] = escapes.baseline(a, PurePosixPath("a.py"))
    large = ws.resolve("large.py")
    large.write_text(old, encoding="utf-8")
    rule._before[large] = escapes.baseline(large, PurePosixPath("large.py"))
    large.write_text(old + added, encoding="utf-8")
    for name in ("new.py", "unreadable.py", "README.md"):
        (tmp_path / name).write_text(added, encoding="utf-8")
    blobs = {"a.py": (old.encode("utf-8"), False), "new.py": None,
             "large.py": (b"", True), "unreadable.py": (b"", True)}
    start = escapes.TaskStart(lambda: [*blobs, "README.md"], blobs.__getitem__)

    assert set(rule.added(ws, start)) == {
        "a.py:2: # noqa: added = 2  # noqa",
        "new.py:1: # noqa: added = 2  # noqa",
        "large.py:2: # noqa: added = 2  # noqa",
    }


def test_finish_is_refused_once_and_the_result_keeps_what_stayed(llm, registry, project):
    (project / "app.py").write_text("import os  # noqa\n\n\ndef f():\n    return 1\n", encoding="utf-8")
    result, events = run(llm, registry, project, [
        ("Read", {"file_path": "app.py"}),
        ("Edit", {"file_path": "app.py", "old_string": "    return 1", "new_string": "    return g()  # type: ignore"}),
        ("Write", {"file_path": "tests/test_app.py",
                   "content": "import pytest\n\n\n@pytest.mark.skip\ndef test_f():\n    pass\n"}),
        FINISH,
        FINISH,  # insists: accepted, as every once-only gate is
    ])
    refusal = llm.requests[4]["messages"][-1]["content"]
    assert refusal.startswith("Error: finish rejected. This task added 2 line(s) that make a check stop complaining")
    assert "- app.py:5: # type: ignore: return g()  # type: ignore" in refusal
    assert "- tests/test_app.py:4: skipped test: @pytest.mark.skip" in refusal
    assert "import os" not in refusal  # there before the task
    assert result.success and result.steps == 5
    assert rules(events) == [("escape-hatches", "refused")]
    assert finish_event(events)["escape_hatches"] == result.escape_hatches == [
        "app.py:5: # type: ignore: return g()  # type: ignore", "tests/test_app.py:4: skipped test: @pytest.mark.skip"]


@pytest.mark.parametrize("host_folder", ["e2e", "tests"])
def test_a_host_folder_named_like_tests_does_not_make_every_file_a_test(llm, registry, tmp_path, host_folder):
    """A project inside a folder named e2e or tests: its production timer is no timer in a test."""
    project = tmp_path / host_folder / "project"
    project.mkdir(parents=True)
    timer = "setTimeout(tick, 50);\n"
    result, events = run(llm, registry, project, [
        ("Write", {"file_path": "src/app.js", "content": timer}),
        ("Write", {"file_path": "tests/app.test.js", "content": timer}),
        ("Write", {"file_path": "src/util.spec.js", "content": timer}),
        FINISH, FINISH,
    ])
    refusal = llm.requests[4]["messages"][-1]["content"]
    assert "This task added 2 line(s)" in refusal
    assert "tests/app.test.js:1: timer in a test" in refusal
    assert "src/util.spec.js:1: timer in a test" in refusal
    assert "src/app.js" not in refusal
    assert result.success and rules(events) == [("escape-hatches", "refused")]


def test_fixing_the_cause_lets_finish_through_with_nothing_recorded(llm, registry, project):
    result, events = run(llm, registry, project, [
        ("Write", {"file_path": "a.py", "content": "try:\n    run()\nexcept Exception:\n    pass\n"}),
        FINISH,
        ("Write", {"file_path": "a.py", "content": "run()\n"}),
        FINISH,
    ])
    assert result.success and result.steps == 4 and result.escape_hatches == []
    assert rules(events) == [("escape-hatches", "refused")]
    assert "escape_hatches" not in finish_event(events)


def test_a_task_that_adds_none_is_not_held(llm, registry, project):
    result, events = run(llm, registry, project, [("Write", {"file_path": "a.py", "content": "x = 1\n"}), FINISH])
    assert result.success and result.steps == 2 and rules(events) == [] and result.escape_hatches == []


@pytest.mark.parametrize("off", ["rules", "light"])
def test_light_guidance_only_records_and_the_rule_can_be_turned_off(llm, registry, project, monkeypatch, off):
    if off == "rules":
        monkeypatch.setenv("FAMILIAR_RULES", "off")
    else:
        registry.models["test"].guidance = "light"
    result, events = run(llm, registry, project, [
        ("Write", {"file_path": "a.py", "content": "import os  # noqa\n"}), FINISH])
    assert result.success and result.steps == 2 and rules(events) == []
    expected = [] if off == "rules" else ["a.py:1: # noqa: import os  # noqa"]
    assert result.escape_hatches == expected
    assert finish_event(events).get("escape_hatches", []) == expected


def test_the_terminal_lists_the_lines_that_stayed():
    out = StringIO()
    render = TerminalRenderer(Console(file=out, width=200, color_system=None))
    render({"type": "finish", "success": True, "summary": "ok", "reason": "finished", "steps": 1, "total_tokens": 10,
            "elapsed": 1.0, "verdict": "verified", "escape_hatches": ["a.py:1: # noqa: import os  # noqa"]})
    assert "lines added that silence a check:\n- a.py:1: # noqa: import os  # noqa" in out.getvalue()
