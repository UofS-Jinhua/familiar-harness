"""H24b: a verification script that passed is offered as a project skill, and kept only on the user's word."""

import shlex
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from familiar.agent import Agent, ChatSession
from familiar.memory import VERIFIER, clean_proposals
from familiar.procutil import quiet
from familiar.server import create_app
from familiar.skills import add_verifier, load_skills
from familiar.store import Store

PY = shlex.quote(Path(sys.executable).as_posix())
FINISH = ("finish", {"success": True, "summary": "Added the endpoint; tmp/check_app.py passes."})
SCRIPT = "import sys\nprint('ok')\nsys.exit(0)\n"


def queue(llm, *calls):
    for call in calls:
        llm.add_tool_calls([call])


def run(registry, project, store, task="Add the endpoint and check it"):
    events = []
    chat = ChatSession(registry, project, store=store, isolate=False, subtasks=False, model_commit_messages=False,
                       approver=lambda *_args, **_kwargs: True)
    chat.on_event = events.append
    result = chat.run(task)
    return chat, result, next(e for e in events if e["type"] == "finish")


def test_a_passing_script_is_offered_kept_as_a_skill_and_runs_from_there(llm, registry, project):
    queue(llm, ("Write", {"file_path": "tmp/check_app.py", "content": SCRIPT}),
          ("Bash", {"command": f"{PY} tmp/check_app.py"}), FINISH)
    with closing(Store()) as store:
        chat, result, finish = run(registry, project, store)
        assert result.success
        [offered] = finish["remember"]
        assert offered == {"type": VERIFIER, "text": "Checks the work of a task like: Add the endpoint and check it",
                           "scope": "project", "name": "verify-app", "file": "check_app.py",
                           "command": f"{PY} tmp/check_app.py", "script": SCRIPT}
        # The program's ./tmp cleanup (H7) still removes the file: the proposal carries the script itself.
        assert not (project / "tmp" / "check_app.py").exists()
        assert load_skills(project) == [] or all(s.source != "project" for s in load_skills(project))

        with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
            kept = client.post("/api/memory", headers={"Authorization": "Bearer t0ken"},
                               json={"chat_id": chat.chat_id, "task_id": chat.task_id, "facts": [offered]})
            assert kept.status_code == 200
            again = client.post("/api/memory", headers={"Authorization": "Bearer t0ken"},
                                json={"chat_id": chat.chat_id, "facts": [offered]})
            assert again.status_code == 400 and "already exists" in again.json()["detail"]

    [skill] = [s for s in load_skills(project) if s.source == "project"]
    assert skill.name == "verify-app" and skill.description == offered["text"]
    assert (skill.folder / "check_app.py").read_text(encoding="utf-8") == SCRIPT
    kept_command = f"{PY} .familiar/skills/verify-app/check_app.py"
    assert kept_command in skill.body
    done = subprocess.run(shlex.split(kept_command), cwd=project, capture_output=True, text=True, check=False, **quiet())
    assert done.returncode == 0 and done.stdout.strip() == "ok"


@pytest.mark.parametrize("case", ["failing", "not created", "a test", "inline code", "rules off"])
def test_nothing_is_offered_unless_a_script_this_task_wrote_passed(llm, registry, project, monkeypatch, case):
    path, command = "tmp/check_app.py", f"{PY} tmp/check_app.py"
    calls = [("Write", {"file_path": path, "content": SCRIPT})]
    if case == "failing":
        calls[0] = ("Write", {"file_path": path, "content": "import sys\nsys.exit(1)\n"})
    elif case == "not created":
        (project / "tmp").mkdir()
        (project / path).write_text("x = 1\n", encoding="utf-8")
        calls = [("Read", {"file_path": path}), ("Edit", {"file_path": path, "old_string": "x = 1", "new_string": SCRIPT})]
    elif case == "a test":
        path, command = "tests/test_app.py", f"{PY} tests/test_app.py"
        calls = [("Write", {"file_path": path, "content": SCRIPT})]
    elif case == "inline code":
        command = f"{PY} -c \"print('ok')\""
    else:
        monkeypatch.setenv("FAMILIAR_RULES", "memory-types")
    queue(llm, *calls, ("Bash", {"command": command}), FINISH, FINISH)
    with closing(Store()) as store:
        _, _, finish = run(registry, project, store)
    assert not any(item["type"] == VERIFIER for item in finish.get("remember", []))


def test_the_model_cannot_write_a_verifier_itself(llm, registry, project):
    forged = {"type": VERIFIER, "text": "x", "name": "verify-x", "file": "x.py", "command": "python x.py",
              "script": "print(1)"}
    queue(llm, ("finish", {"success": True, "summary": "done", "remember": [forged]}))
    events = []
    Agent(registry, project, on_event=events.append).run("t")
    assert "remember" not in next(e for e in events if e["type"] == "finish")


def test_keep_takes_back_only_what_was_offered_and_never_overwrites(project):
    good = {"type": VERIFIER, "text": "Checks it", "name": "verify-x", "file": "x.py", "command": "python tmp/x.py",
            "script": "print(1)\n"}
    said = []
    bad = [{**good, "name": "../escape"}, {**good, "file": "../x.py"}, {**good, "script": ""},
           {**good, "file": "x.exe"}]
    assert clean_proposals(bad, project, report=said.append) == [] and len(said) == 4
    assert clean_proposals([good], project) == [{**good, "scope": "project"}]
    add_verifier(project, "verify-x", "Checks it", "x.py", "python tmp/x.py", "print(1)\n")
    with pytest.raises(ValueError, match="already exists"):
        add_verifier(project, "verify-x", "Other", "x.py", "python tmp/x.py", "print(2)\n")
    assert (project / ".familiar/skills/verify-x/x.py").read_text(encoding="utf-8") == "print(1)\n"
