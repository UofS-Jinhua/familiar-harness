"""H7: working directly in a folder, the program deletes the ./tmp files the task made; the prompt no longer asks."""

import subprocess
from contextlib import closing

from familiar.agent import ChatSession
from familiar.agent.prompts import SYSTEM_TEMPLATE
from familiar.procutil import quiet
from familiar.scratch import Scratch
from familiar.store import Store

FINISH = ("finish", {"success": True, "summary": "done"})


def write(path, text="x\n"):
    return ("Write", {"file_path": path, "content": text})


def run(llm, registry, project, tmp_path, script, **kwargs):
    for call in script:
        llm.add_tool_calls([call])
    events = []
    with closing(Store(tmp_path / "t.db")) as store:
        result = ChatSession(registry, project, store=store, on_event=events.append, **kwargs).run("try it")
    return result, [e["text"] for e in events if e["type"] == "notice" and "scratch" in e["text"]]


def test_only_what_the_task_added_is_deleted(llm, registry, project, tmp_path):
    (project / "tmp" / "old").mkdir(parents=True)
    (project / "tmp" / "keep.txt").write_text("before\n", encoding="utf-8")
    (project / "tmp" / "old" / "log.txt").write_text("before\n", encoding="utf-8")
    result, notices = run(llm, registry, project, tmp_path, [
        write("tmp/a.py"), write("tmp/new/deep/b.log"), write("tmp/old/c.txt"),
        ("Read", {"file_path": "tmp/keep.txt"}), write("tmp/keep.txt", "changed\n"), write("main.py"), FINISH],
        isolate=False)
    assert result.success
    left = sorted(p.relative_to(project).as_posix() for p in (project / "tmp").rglob("*"))
    assert left == ["tmp/keep.txt", "tmp/old", "tmp/old/log.txt"]
    assert (project / "tmp" / "keep.txt").read_text(encoding="utf-8") == "changed\n" and (project / "main.py").exists()
    assert notices == ["deleted 3 scratch file(s) this task made in ./tmp: tmp/a.py, tmp/new/deep/b.log, tmp/old/c.txt"]


def test_a_tmp_folder_the_task_made_goes_too(llm, registry, project, tmp_path):
    result, notices = run(llm, registry, project, tmp_path, [write("tmp/a.py"), FINISH], isolate=False)
    assert result.success and not (project / "tmp").exists() and len(notices) == 1


def test_kept_when_the_task_can_be_continued_or_the_switch_is_off(llm, registry, project, tmp_path, monkeypatch):
    result, notices = run(llm, registry, project, tmp_path, [write("tmp/a.py"), write("tmp/b.py")],
                          isolate=False, max_steps=1)
    assert not result.success and (project / "tmp" / "a.py").exists() and notices == []
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    result, notices = run(llm, registry, project, tmp_path, [write("tmp/c.py"), FINISH], isolate=False)
    assert result.success and (project / "tmp" / "c.py").exists() and notices == []


def test_a_worktree_is_left_alone(llm, registry, project, tmp_path):
    git = lambda *args: subprocess.run(["git", *args], cwd=project, check=True, capture_output=True, **quiet())  # noqa: E731
    git("init", "-q")
    (project / "main.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "main.py")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "start")
    result, notices = run(llm, registry, project, tmp_path, [write("tmp/a.py"), FINISH])
    assert result.success and notices == [] and not (project / "tmp").exists()  # the work was in the worktree


def test_scratch_take_and_clean_on_its_own(tmp_path):
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / "kept").write_text("1", encoding="utf-8")
    scratch = Scratch.take(tmp_path)
    (tmp_path / "tmp" / "made").write_text("2", encoding="utf-8")
    (tmp_path / "tmp" / "empty").mkdir()
    assert scratch.clean() == ["tmp/made"]
    assert sorted(p.name for p in (tmp_path / "tmp").iterdir()) == ["kept"]
    assert Scratch.take(tmp_path / "missing").clean() == []


def test_the_prompt_leaves_these_to_the_program():
    for gone in ("delete them before finishing", "delete the scratch files", "stop the servers"):
        assert gone not in SYSTEM_TEMPLATE
    assert "Put scratch files in ./tmp/." in SYSTEM_TEMPLATE
    # Measured (H7): without these three a model tried more, and the rules refused it more; they stay.
    for kept in ("Never use Bash to view or modify files", "head or tail", "linter or type checker"):
        assert kept in SYSTEM_TEMPLATE
