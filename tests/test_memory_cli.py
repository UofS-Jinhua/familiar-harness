"""Real terminal output and stdin for direct memories and proposal consent."""

import subprocess
import sys
import re

import pytest
from conftest import rules_except

from familiar.memory import memory_path, read_memory, read_user_memory, user_memory_path
from familiar.procutil import quiet

pytestmark = pytest.mark.usefixtures("facts_wait_for_keep")  # the Keep flow for facts and pointers


@pytest.fixture(autouse=True)
def said_unchecked(monkeypatch):
    """These tests store memories; whether the user said them is tests/test_memory_said.py's (H32)."""
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("memory-said"))


def test_unattended_cli_remembers_direct_items_without_asking(llm, registry, project):
    registry.save()
    llm.add_tool_calls([("finish", {"success": True, "summary": "done", "remember": [
        {"type": "preference", "text": "pytest first"},
        {"type": "user", "text": "Python developer"},
        {"type": "pointer", "text": "pytest -x"},
    ]})])
    result = subprocess.run([sys.executable, "-c", "from familiar.cli.main import main; raise SystemExit(main())",
                             "run", "-w", str(project), "--no-worktree", "--max-cost", "0", "small change"],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=30, **quiet())
    assert result.returncode == 0, result.stderr
    assert "remembered (preference, this project): pytest first" in result.stdout
    assert "remembered (user, all projects): Python developer" in result.stdout
    assert "(pointer) pytest -x" in result.stdout and "[y/N]" not in result.stdout
    assert read_memory(project) == [{"type": "preference", "text": "pytest first", "scope": "project"}]
    assert read_user_memory() == [{"type": "user", "text": "Python developer", "scope": "all"}]
    for path in (memory_path(project), user_memory_path()):
        assert re.search(r"<!-- familiar: \d{4}-\d\d-\d\d \d\d:\d\d -->", path.read_text(encoding="utf-8"))
    assert "<!--" not in result.stdout


def test_cli_proposal_question_includes_type_and_requires_yes(project):
    (project / "Makefile").write_text("check", encoding="utf-8")
    script = """
import sys
from familiar.cli.console_input import ConsoleInput
from familiar.cli.main import _offer_memory, console
from familiar.memory import clean_proposals
reader = ConsoleInput(console, lambda message: None)
reader.start()
_offer_memory(sys.argv[1], clean_proposals([{'type': 'pointer', 'text': 'Use Makefile'}]), reader)
"""
    process = subprocess.Popen([sys.executable, "-u", "-c", script, str(project)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", **quiet())
    try:
        output = ""
        while "later tasks here." not in output:
            char = process.stdout.read(1)
            assert char, output
            output += char
        assert 'Allow remembering (pointer) "Use Makefile"?' in output
        remaining, _ = process.communicate("y\n", timeout=15)
        assert process.returncode == 0, output + remaining
        assert read_memory(project) == [{"type": "pointer", "text": "Use Makefile", "scope": "project"}]
        assert ", files: Makefile -->" in memory_path(project).read_text(encoding="utf-8")
        assert "<!--" not in output + remaining
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
