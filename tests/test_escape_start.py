"""H42: compare the author's escape hatches with the task's start across Continues."""

from contextlib import closing

import pytest

from familiar.agent import ChatSession
from familiar.store import Store
from familiar.worktree import git

RULES = "checkpoints,escape-hatches"
FINISH = ("finish", {"success": True, "summary": "done"})
OLD = "old = 1  # noqa\n"
ADDED = "added = 2  # noqa\n"
A_HATCH = "a.py:2: # noqa: added = 2  # noqa"


@pytest.fixture
def store():
    with closing(Store()) as value:
        yield value


def queue(llm, *calls):
    for call in calls:
        llm.add_tool_calls([call])


def write(path, content):
    return "Write", {"file_path": path, "content": content}


def session(registry, root, store, events, **options):
    return ChatSession(registry, root, store=store, on_event=events.append, subtasks=False,
                       model_commit_messages=False, edit_diagnostics=False, **options)


def stop_after_a_write(llm, registry, root, store, isolate):
    queue(llm, ("Read", {"file_path": "a.py"}), write("a.py", OLD + ADDED))
    llm.add_text("## Next\nWrite b.py.\n\n## Done\nUpdated a.py.")
    chat = session(registry, root, store, [], isolate=isolate, max_steps=2)
    assert chat.run("Update a.py and add b.py").reason == "max_steps"
    assert (chat.agent.workspace.root / "a.py").read_text(encoding="utf-8") == OLD + ADDED
    return chat


def refused_rules(events):
    return [e["rule"] for e in events if e["type"] == "rule" and e["action"] == "refused"]


@pytest.mark.parametrize(("isolate", "subdir"), [(False, ""), (True, ""), (True, "src")])
def test_a_continue_names_the_hatch_an_earlier_run_added(llm, registry, project, store, monkeypatch, isolate, subdir):
    """A Continue finishing after writing only b.py still names the new line in a.py across both work locations."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",continue-review")
    root = project / subdir
    if subdir:
        root.mkdir()
    (root / "a.py").write_text(OLD, encoding="utf-8")
    if isolate:
        git.git("init", "-q", "-b", "main", cwd=project)
        git.git("add", ".", cwd=project)
        git.git(*git.FALLBACK_IDENTITY, "commit", "-qm", "initial", cwd=project)
    first = stop_after_a_write(llm, registry, root, store, isolate)
    assert first._start_base

    queue(llm, write("b.py", "b = 1\n"), FINISH, FINISH)
    events = []
    resumed = session(registry, root, store, events, isolate=isolate, chat_id=first.chat_id)
    result = resumed.run("", continues=first.task_id)
    assert (resumed.agent.workspace.root / "b.py").read_text(encoding="utf-8") == "b = 1\n"
    refusal = llm.requests[-1]["messages"][-1]["content"]
    assert refused_rules(events) == ["escape-hatches"]
    assert refusal.startswith("Error: finish rejected.") and A_HATCH in refusal and OLD.strip() not in refusal
    assert result.success and result.escape_hatches == [A_HATCH]


def test_a_hatch_written_by_bash_is_named(llm, registry, project, store, monkeypatch):
    """A file created by Bash reaches the finish check without a Write or Edit baseline."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",continue-review,file-tools")
    command = ("Bash", {"command": "printf '%s\\n' 'c = 3  # noqa' > c.py"})
    queue(llm, command, command, FINISH, FINISH)  # file-tools refuses the first Bash write
    events = []
    chat = session(registry, project, store, events, isolate=False)
    result = chat.run("Create c.py")
    refusal = llm.requests[-1]["messages"][-1]["content"]
    hatch = "c.py:1: # noqa: c = 3  # noqa"
    assert refused_rules(events) == ["file-tools", "escape-hatches"]
    assert refusal.startswith("Error: finish rejected.") and hatch in refusal
    assert result.success and result.escape_hatches == [hatch]


@pytest.mark.parametrize("isolate", [False, True])
def test_built_bundles_are_not_scanned_from_the_task_start(llm, registry, project, store, monkeypatch, isolate):
    """A bundle a build writes under dist/ is no escape hatch of the author's; a source file written beside it is."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",continue-review")
    if isolate:
        (project / "README.md").write_text("app\n", encoding="utf-8")
        git.git("init", "-q", "-b", "main", cwd=project)
        git.git("add", ".", cwd=project)
        git.git(*git.FALLBACK_IDENTITY, "commit", "-qm", "initial", cwd=project)
    build = ("Bash", {"command": "mkdir -p dist && printf '%s\\n' 'x = 1  # noqa' > dist/bundle.py"})
    queue(llm, build, write("main.py", ADDED), FINISH, FINISH)
    events = []
    chat = session(registry, project, store, events, isolate=isolate)
    result = chat.run("Build and add main.py")
    assert chat.agent.task_start is not None
    hatch = "main.py:1: # noqa: added = 2  # noqa"
    refusal = llm.requests[-1]["messages"][-1]["content"]
    assert refused_rules(events) == ["escape-hatches"]
    assert hatch in refusal and "dist/" not in refusal
    assert result.success and result.escape_hatches == [hatch]


@pytest.mark.parametrize("missing", ["continue-review", "snapshot"])
def test_without_a_start_each_file_is_its_own_baseline(llm, registry, project, store, monkeypatch, missing):
    """A missing review base or private snapshot leaves only the current run's file-tool counts."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES if missing == "continue-review" else RULES + ",continue-review")
    (project / "a.py").write_text(OLD, encoding="utf-8")
    first = stop_after_a_write(llm, registry, project, store, False)

    if missing == "snapshot":
        assert first._start_base
        monkeypatch.setenv("FAMILIAR_RULES", "escape-hatches,continue-review")
    queue(llm, write("b.py", "b = 1\n"), FINISH)
    events = []
    resumed = session(registry, project, store, events, isolate=False, chat_id=first.chat_id)
    result = resumed.run("", continues=first.task_id)
    if missing == "snapshot":
        assert resumed.snapshot is None and resumed._start_base == first._start_base
    assert resumed.agent.task_start is None
    assert result.success and result.escape_hatches == [] and refused_rules(events) == []

    queue(llm, write("c.py", ADDED), FINISH, FINISH)
    events = []
    ordinary = session(registry, project, store, events, isolate=False)
    result = ordinary.run("Create c.py")
    hatch = "c.py:1: # noqa: added = 2  # noqa"
    assert ordinary.agent.task_start is None
    assert refused_rules(events) == ["escape-hatches"]
    assert hatch in llm.requests[-1]["messages"][-1]["content"]
    assert result.success and result.escape_hatches == [hatch]
