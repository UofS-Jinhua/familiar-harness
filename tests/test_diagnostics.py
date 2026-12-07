"""Diagnostics right after an edit (tools/diagnostics.py, H4): real files, the real interpreter, ruff and node."""

import shutil
import sys
import venv
from pathlib import Path

import pytest

from familiar.agent import Agent
from familiar.tools.diagnostics import LIMIT, RUFF_HEADER, diagnose
from familiar.tools.workspace import Workspace

BROKEN = "def f(:\n    return 1\n"
CHECKOUT_VENV = Path(sys.executable).parents[1]  # where the suite's own ruff is, when it has one
RUFF = next((p for p in (CHECKOUT_VENV / "Scripts" / "ruff.exe", CHECKOUT_VENV / "bin" / "ruff") if p.is_file()), None)


def write(project, name, text):
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def results(llm, request):
    return [m["content"] for m in llm.requests[request]["messages"] if m["role"] == "tool"]


def test_a_python_syntax_error_is_named_with_its_line(project):
    ws = Workspace(project)
    found = diagnose(ws, write(project, "src/a.py", BROKEN))
    assert found.startswith("src/a.py:1:7: SyntaxError: invalid syntax\n    def f(:")
    assert "the project has no virtualenv" in found and f"Python {sys.version_info[0]}.{sys.version_info[1]}" in found
    assert diagnose(ws, write(project, "src/a.py", "def f():\n    return '\\d'\n")) == ""  # a warning is not an error
    assert diagnose(ws, write(project, "src/tabs.py", "if True:\n\tx = 1\n        y = 2\n")).startswith(
        "src/tabs.py:3:")
    assert not list(project.rglob("__pycache__"))


def test_the_projects_own_python_parses_when_it_is_another_version(project):
    venv.create(project / ".venv", with_pip=False)
    config = project / ".venv" / "pyvenv.cfg"
    lines = [line for line in config.read_text(encoding="utf-8").splitlines() if not line.startswith("version")]
    config.write_text("\n".join([*lines, "version = 3.0.0"]) + "\n", encoding="utf-8")  # "another" Python: ask it
    ws = Workspace(project)
    found = diagnose(ws, write(project, "a.py", BROKEN))
    assert found.startswith("a.py:1:7: SyntaxError: invalid syntax\n    def f(:") and "virtualenv" not in found
    assert diagnose(ws, write(project, "a.py", "x = 1\n")) == ""
    assert not list(project.glob("__pycache__"))


@pytest.mark.skipif(RUFF is None, reason="ruff is not installed next to the interpreter")
def test_ruff_runs_on_the_file_only_when_the_project_configures_it(project):
    ws = Workspace(project, venv_roots=[CHECKOUT_VENV.parent])
    if ws.venv() != CHECKOUT_VENV:
        pytest.skip("the interpreter's virtualenv is not one a Workspace finds")
    unused = write(project, "a.py", "import os\n\nx = 1\n")
    write(project, "b.py", "import sys\n")
    assert diagnose(ws, unused) == ""  # no configuration: the project does not use ruff
    write(project, "pyproject.toml", "[tool.ruff]\nline-length = 100\n")
    found = diagnose(ws, unused)
    assert found.startswith(RUFF_HEADER + "\na.py:1:8: F401") and "b.py" not in found
    assert not (project / ".ruff_cache").exists()
    assert diagnose(ws, write(project, "a.py", BROKEN)).startswith("a.py:1:7: SyntaxError")  # syntax first, once


def test_data_files_that_do_not_parse(project):
    ws = Workspace(project)
    assert diagnose(ws, write(project, "a.json", '{"a": 1,}\n')).startswith("a.json:1:")
    assert diagnose(ws, write(project, "a.json", '{"a": 1}\n')) == ""
    assert diagnose(ws, write(project, "tsconfig.json", '{\n  // comments are allowed here\n  "a": 1,\n}\n')) == ""
    assert diagnose(ws, write(project, ".vscode/x.json", '{"a": 1,}\n')) == ""
    assert diagnose(ws, write(project, "a.toml", "[tool\nx = 1\n")).startswith("a.toml: invalid TOML:")
    assert diagnose(ws, write(project, "a.toml", "[tool]\nx = 1\n")) == ""
    assert diagnose(ws, write(project, "a.yaml", "a:\n  - b\n c: 1\n")).startswith("a.yaml:3:")
    assert diagnose(ws, write(project, "a.yml", "a: !Ref Thing\nb: [1, 2]\n")) == ""  # a tag is not a syntax error
    assert diagnose(ws, write(project, "chart.yaml", "a: {{ .Values.a }}\n")) == ""  # a template
    assert diagnose(ws, write(project, "notes.md", "# anything {\n")) == ""
    assert diagnose(ws, write(project, "a.ts", "const x: = ;\n")) == ""  # tsc needs the project: the lint gate's


def test_the_output_is_bounded(project):
    ws = Workspace(project)
    found = diagnose(ws, write(project, "long.py", "x = (" + "1 + " * 400 + "\n"))
    assert len(found) <= LIMIT + 30 and found.endswith("[... more omitted ...]")
    big = write(project, "big.json", "[" + "1, " * 100_000 + "]")
    assert diagnose(ws, big) == ""  # too large to be hand-written


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_javascript_goes_through_node_check(project):
    ws = Workspace(project)
    found = diagnose(ws, write(project, "web/a.js", "const x = ;\n"))
    assert "web/a.js:1" in found and found.splitlines()[-1].startswith("SyntaxError: Unexpected token")
    assert str(project) not in found
    assert diagnose(ws, write(project, "web/a.js", "const x = 1;\n")) == ""
    assert diagnose(ws, write(project, "web/m.js", "export const x = 1;\n")) == ""  # a module, not a mistake
    assert diagnose(ws, write(project, "web/view.js", "const a = <div>hi</div>;\n")) == ""  # JSX


def test_an_edit_that_breaks_a_file_says_so_in_its_result(llm, registry, project):
    """H4: the problem is in the result of the Write / Edit that caused it; a good edit adds nothing."""
    llm.add_tool_calls([("Write", {"file_path": "a.py", "content": BROKEN})])
    llm.add_tool_calls([("Edit", {"file_path": "a.py", "old_string": "def f(:", "new_string": "def f():"})])
    llm.add_tool_calls([("Write", {"file_path": "b.json", "content": "{'a': 1}"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    agent = Agent(registry, project, on_event=events.append)
    agent.run("t")

    broken, fixed, data = results(llm, 3)
    assert "\nDiagnostics for a.py:\na.py:1:7: SyntaxError: invalid syntax\n    def f(:" in broken
    assert "Diagnostics" not in fixed
    assert "\nDiagnostics for b.json:\nb.json:1:" in data and "invalid JSON" in data
    said = [e for e in events if e["type"] == "rule"]
    assert [(e["rule"], e["action"]) for e in said] == [("edit-diagnostics", "reminded")] * 2
    assert said[0]["detail"].startswith("a.py:1:7: SyntaxError: ")
    assert not agent.checks.latest()  # not a check the author ran: the verdict does not count it


@pytest.mark.parametrize("variable, value", [("FAMILIAR_RULES", "off"), ("FAMILIAR_DIAGNOSTICS", "off")])
def test_diagnostics_can_be_switched_off(llm, registry, project, monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    llm.add_tool_calls([("Write", {"file_path": "a.py", "content": BROKEN})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    Agent(registry, project).run("t")
    assert "Diagnostics" not in results(llm, 1)[0]


@pytest.mark.parametrize("setting", [True, False])
def test_the_setting_reaches_the_task_and_its_sub_agents(llm, registry, project, tmp_path, setting):
    """The edit_diagnostics setting (Settings → General) travels with the run; a writing sub-agent follows it."""
    from familiar.agent import ChatSession
    from familiar.server.runner import RunRequest
    from familiar.store import Store

    assert RunRequest(work_dir=str(project), task="t").edit_diagnostics is True  # on unless the page says off
    registry.models["test"].context_length = 100_000  # room for a sub-agent
    llm.add_tool_calls([("Task", {"instructions": "write a.py", "read_only": False})])
    llm.add_tool_calls([("Write", {"file_path": "a.py", "content": BROKEN})])  # the sub-agent
    llm.add_tool_calls([("finish", {"success": True, "summary": "wrote a.py"})])
    llm.add_tool_calls([("Write", {"file_path": "b.py", "content": BROKEN})])  # the task itself
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    store = Store(tmp_path / "chat.db")
    ChatSession(registry, project, store=store, isolate=False, edit_diagnostics=setting).run("t")
    store.close()
    results = {m["content"].split(" ", 2)[1]: m["content"] for r in llm.requests for m in r["messages"]
               if m["role"] == "tool" and m["content"].startswith("Wrote ")}
    assert set(results) == {"a.py", "b.py"}
    assert [("Diagnostics for" in results[name]) for name in ("a.py", "b.py")] == [setting, setting]


def test_a_read_only_agent_and_other_modes_get_none(llm, registry, project):
    llm.add_tool_calls([("Write", {"file_path": "notes/a.json", "content": "{"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    Agent(registry, project, mode="research").run("t")
    assert "Diagnostics" not in results(llm, 1)[0]
