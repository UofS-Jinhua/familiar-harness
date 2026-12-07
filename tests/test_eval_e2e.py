"""scripts/eval_e2e.py's orchestration on a tiny case, against the scripted server (H27).

A real case (kept outside the repository) needs a real model and hours; this checks what the script does
around the model: a home of its own with only the chosen model, an unattended ``fam run`` that hits the step
limit, the automatic ``--resume``, the case's judges, and the numbers in result.json per task and per chain.
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from scripted_server import ScriptedLLM

from familiar.cli.main import main as fam

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_e2e.py"
spec = importlib.util.spec_from_file_location("eval_e2e", SCRIPT)
eval_e2e = importlib.util.module_from_spec(spec)
sys.modules["eval_e2e"] = eval_e2e
spec.loader.exec_module(eval_e2e)

ACCEPTANCE = '''
import json, sys
from pathlib import Path
project, out = Path(sys.argv[1]), Path(sys.argv[2])
ok = (project / "hello.txt").is_file() and (project / "hello.txt").read_text(encoding="utf-8") == "hi\\n"
results = [{"id": "hello", "kind": "api", "text": "hello.txt says hi", "ok": ok, "detail": ""},
           {"id": "seen", "kind": "observe", "text": "recorded only", "ok": False, "detail": ""}]
out.write_text(json.dumps({"counts": {"api": {"passed": int(ok), "total": 1}}, "results": results}),
               encoding="utf-8")
'''


def test_a_run_that_hits_the_step_limit_is_continued_and_judged(tmp_path, isolated_home):
    case = tmp_path / "cases" / "hello"
    case.mkdir(parents=True)
    (case / "prompt.txt").write_text("write hello.txt saying hi\n", encoding="utf-8")
    (case / "acceptance.py").write_text(ACCEPTANCE, encoding="utf-8")
    out = tmp_path / "out"
    with ScriptedLLM(lmstudio=True) as server:
        assert fam(["init", "--base-url", server.base_url]) == 0
        # The first run looks around until the step limit (no change made, so no extension), then its notes.
        server.add_tool_calls([("Glob", {"pattern": "*"})])
        server.add_tool_calls([("Glob", {"pattern": "**/*"})])
        server.add_text("## Next\nWrite hello.txt saying hi, then finish.")
        # The Continue does it.
        server.add_tool_calls([("Write", {"file_path": "hello.txt", "content": "hi\n"})])
        server.add_tool_calls([("finish", {"success": True, "summary": "hello.txt says hi"})])
        assert eval_e2e.main(["--case", str(case), "--out", str(out),
                              "--max-steps", "2", "--timeout", "5"]) == 0
        asked = [r for r in server.requests if r.get("messages")]

    [run_dir] = list((out).glob("hello-*/run1"))
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert [a["reason"] for a in result["attempts"]] == ["max_steps", "finished"]
    first, resumed = result["tasks"]
    assert [(a["turn"], a["task_id"]) for a in result["attempts"]] == [(1, first["id"]), (1, resumed["id"])]
    assert resumed["continues"] == first["id"] and first["reason"] == "max_steps" and resumed["success"]
    [chain] = result["chains"]
    assert chain["continues"] == 1 and chain["author_finished"] and chain["tasks"] == [first["id"], resumed["id"]]
    assert not chain["first_attempt_finished"] and chain["turn"] == 1
    assert chain["wall_seconds"] == result["wall_seconds"]
    assert result["deliveries"] == ["project"] and "seed_tree" not in result
    assert result["acceptance"]["counts"]["api"] == {"passed": 1, "total": 1}
    assert result["failed_checks"] == []  # an observation that is false is not a failed check
    assert result["model"] == "test-model" and "browser" in result

    # The run's home holds only the chosen model, the step-review setting, and no copied keys.
    home = run_dir / "home"
    assert "test-model" in (home / "models.yaml").read_text(encoding="utf-8")
    assert not (home / "secrets.env").exists()
    # Unattended: the task text went once, the Continue had none (it opened with the notes).
    assert "write hello.txt saying hi" in json.dumps(asked[0], ensure_ascii=False)
    assert (run_dir / "fam-1.log").is_file() and (run_dir / "fam-2.log").is_file()


def test_case_files_include_only_top_level_and_hidden_files(tmp_path):
    files = ["prompt.txt", "acceptance.py", "hidden/.keep", "hidden/nested/check.py"]
    for name in [*files, "reference/example.py", "project/app.py", "other/check.py"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    assert eval_e2e.case_files(tmp_path) == {name: hashlib.sha256(name.encode()).hexdigest()[:12] for name in files}


def test_seed_tree_sorts_paths_and_hashes_each_files_content(tmp_path):
    files = {"a.py": b"first", "nested/z.py": b"last"}
    expected = hashlib.sha256()
    for name, content in files.items():
        expected.update(name.encode() + b"\0" + hashlib.sha256(content).digest())
    hashes = []
    for case, names in (("ordered", files), ("reversed", reversed(files))):
        root = tmp_path / case
        for name in names:
            path = root / "project" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(files[name])
        hashes.append(eval_e2e.seed_tree(root))
    assert hashes == [expected.hexdigest()[:12]] * 2
    (root / "project/a.py").write_bytes(b"changed")
    assert eval_e2e.seed_tree(root) != hashes[0]


@pytest.mark.parametrize("legacy", [False, True])
def test_rejudge_keeps_original_and_compares_judges(tmp_path, isolated_home, legacy):
    case = tmp_path / "case"
    case.mkdir()
    judge = case / "acceptance.py"
    judge.write_text(ACCEPTANCE, encoding="utf-8")
    run_dir = tmp_path / "run"
    project = run_dir / "project"
    project.mkdir(parents=True)
    (project / "hello.txt").write_bytes(b"hi\n")
    result = {"commit": "original", "acceptance": {"counts": {"api": {"passed": 0, "total": 1}}}}
    if not legacy:
        result.update(case_files=eval_e2e.case_files(case), deliveries=["project"])
    original = json.dumps(result).encode()
    (run_dir / "result.json").write_bytes(original)
    judge.write_text(ACCEPTANCE + "\n# changed judge\n", encoding="utf-8")
    assert eval_e2e.main(["--case", str(case), "--rejudge", str(run_dir)]) == 0
    [new] = run_dir.glob("rejudge-*")
    report = json.loads((new / "rejudge.json").read_text(encoding="utf-8"))
    assert (new / "project/acceptance.json").is_file()
    assert (run_dir / "result.json").read_bytes() == original
    assert report["original"]["commit"] == "original"
    assert report["original"]["case_files"] == result.get("case_files", "unknown")
    assert report["changed"] == ("unknown" if legacy else [{"file": "acceptance.py", "change": "modified"}])
    assert report["counts"]["project"]["original"]["acceptance"]["api"]["passed"] == 0
    assert report["counts"]["project"]["now"]["acceptance"]["api"]["passed"] == 1


MAINTENANCE_JUDGE = '''
import argparse
import json
import subprocess
import sys
from pathlib import Path

from familiar.procutil import quiet

parser = argparse.ArgumentParser()
parser.add_argument("project", type=Path)
parser.add_argument("out", type=Path)
parser.add_argument("--work", type=Path, required=True)
parser.add_argument("--turn", type=int, required=True)
args = parser.parse_args()
args.work.mkdir()
done = subprocess.run([sys.executable, "app.py"], cwd=args.project, capture_output=True, **quiet())
keys = Path(args.project).parent / "home" / "secrets.env"  # the delivered program is not to find the run's keys
ok = done.returncode == 0 and done.stdout.decode().strip() == str(args.turn) and not keys.exists()
args.out.write_text(json.dumps({
    "counts": {"api": {"passed": int(ok), "total": 1}},
    "results": [{"id": "entry", "kind": "api", "ok": ok}],
}), encoding="utf-8")
'''


@pytest.mark.parametrize("ending", ["complete", "resume-exhausted", "no-task"])
def test_maintenance_turns_export_the_chat_branch(tmp_path, isolated_home, ending):
    from familiar.store import Store

    case = tmp_path / "maintenance"
    (case / "project").mkdir(parents=True)
    (case / "project/app.py").write_bytes(b"print(0)\n")
    second = "" if ending == "no-task" else "Change the output to 2"
    (case / "case.toml").write_text(
        f'[[turn]]\nprompt = "Change the output to 1"\nmax_steps = 1\n'
        f'[[turn]]\nprompt = {json.dumps(second)}\n', encoding="utf-8",
    )
    (case / "acceptance.py").write_text(MAINTENANCE_JUDGE, encoding="utf-8")
    out = tmp_path / "out"
    with ScriptedLLM(lmstudio=True) as server:
        assert fam(["init", "--base-url", server.base_url]) == 0
        # A key the provider needs: copied into the run's home for the author's runs, gone while judges run.
        from familiar.models.registry import Registry
        registry = Registry.load()
        for provider in registry.providers.values():
            provider.api_key_env = "EVAL_PLACEHOLDER_KEY"
        registry.save()
        (isolated_home / "secrets.env").write_text("EVAL_PLACEHOLDER_KEY=placeholder\n", encoding="utf-8")
        server.add_tool_calls([("Read", {"file_path": "app.py"})])
        server.add_text("Change app.py and finish.")
        if ending == "resume-exhausted":
            for pattern in ("*.py", "*.txt", "*.md"):
                server.add_tool_calls([("Glob", {"pattern": pattern})])
            server.add_text("Still need to change app.py.")
        else:
            for before, after in ((0, 1), (1, 2)) if ending == "complete" else ((0, 1),):
                server.add_tool_calls([("Read", {"file_path": "app.py"})])
                server.add_tool_calls([("Edit", {"file_path": "app.py", "old_string": f"print({before})",
                                                "new_string": f"print({after})"})])
                server.add_tool_calls([("finish", {"success": True, "summary": f"Prints {after}"})])
        assert eval_e2e.main(["--case", str(case), "--out", str(out), "--max-steps", "3",
                              "--max-resumes", "1", "--timeout", "5"]) == 0

    [run_dir] = out.glob("maintenance-*/run1")
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    project = run_dir / "project"
    assert eval_e2e.git(project, "rev-parse", "main").decode().strip() == result["seed_commit"]
    assert eval_e2e.git(project, "branch", "--show-current").decode().strip() == "main"
    assert (project / "app.py").read_bytes() == b"print(0)\n"
    store = Store(run_dir / "home/familiar.db")
    try:
        [chat] = store.list_chats()
        records = store.tasks(chat.id)
    finally:
        store.close()
    assert records[1].continues == records[0].id
    assert [turn["branch"] for turn in result["turns"]] == [chat.branch] * len(result["turns"])
    assert result["chains"][0]["turn"] == 1 and not result["chains"][0]["first_attempt_finished"]
    assert result["turns"][0]["resumes"] == 1
    assert (run_dir / "fam-2.log").is_file()
    assert [(a["turn"], a["task_id"]) for a in result["attempts"][:2]] == [(1, r.id) for r in records[:2]]

    if ending == "resume-exhausted":
        assert [a["reason"] for a in result["attempts"]] == ["max_steps", "max_steps"]
        assert result["deliveries"] == ["delivery-turn1"] and len(result["turns"]) == 1
        assert result["turns"][0]["failed_checks"] == ["entry"]
    else:
        assert result["turns"][0]["acceptance"]["counts"]["api"]["passed"] == 1
        assert (run_dir / "delivery-turn1/app.py").read_text(encoding="utf-8") == "print(1)\n"
        assert (run_dir / "fam-3.log").is_file()
        if ending == "no-task":
            assert [a["reason"] for a in result["attempts"]] == ["max_steps", "finished", "no task"]
            assert result["attempts"][2]["turn"] == 2 and result["attempts"][2]["task_id"] == ""
            second_turn = result["turns"][1]
            assert second_turn["commit"] == second_turn["delivery"] == ""
            assert not second_turn["first_attempt_finished"]
            assert result["deliveries"] == ["delivery-turn1"] and len(records) == 2
            assert not (run_dir / "judge-delivery-turn2").exists()
        else:
            assert result["deliveries"] == ["delivery-turn1", "delivery-turn2"]
            assert records[2].continues == ""
            assert result["chains"][1]["tasks"] == [records[2].id]
            assert result["attempts"][2]["turn"] == 2 and result["attempts"][2]["task_id"] == records[2].id
            assert result["turns"][1]["acceptance"]["counts"]["api"]["passed"] == 1
            assert (run_dir / "delivery-turn2/app.py").read_text(encoding="utf-8") == "print(2)\n"
            assert not (run_dir / "home/secrets.env").exists()
            # A rejudge with a judge that now fails turn 2 only: each delivery keeps its own original score.
            original = (run_dir / "result.json").read_bytes()
            (case / "acceptance.py").write_text(MAINTENANCE_JUDGE.replace(
                "== str(args.turn)", "== str(args.turn) and args.turn != 2"), encoding="utf-8")
            assert eval_e2e.main(["--case", str(case), "--rejudge", str(run_dir)]) == 0
            [rejudged] = run_dir.glob("rejudge-*")
            report = json.loads((rejudged / "rejudge.json").read_text(encoding="utf-8"))
            assert {d: (c["original"]["acceptance"]["api"]["passed"], c["now"]["acceptance"]["api"]["passed"])
                    for d, c in report["counts"].items()} == {"delivery-turn1": (1, 1), "delivery-turn2": (1, 0)}
            assert report["changed"] == [{"file": "acceptance.py", "change": "modified"}]
            assert (run_dir / "result.json").read_bytes() == original


def test_a_checks_strength_is_what_it_could_tell_apart():
    weak = ["test -f static/app.js && test -f static/index.html", "ls app", ".venv/Scripts/python -c "
            "\"from app.main import app; print('ok')\"", "python -m pip list | grep -Ei 'fastapi|bcrypt'",
            "fam --help"]
    strong = [".venv/Scripts/python -m pytest -q", "pytest tests/test_auth.py -q | tail -3",
              "test -f app.js && node --test", "curl -s localhost:8000/api/menu"]
    assert [eval_e2e.check_strength(c) for c in weak] == ["weak"] * len(weak)
    assert [eval_e2e.check_strength(c) for c in strong] == ["strong"] * len(strong)
    assert eval_e2e.check_strength("") == ""


@pytest.mark.parametrize("command,strength", [
    # Measured on a voxel-island run: only the import ran, and the check counted as strong.
    (("node -e \"import('./src/voxel.js').then(m=>console.log(Object.keys(m)))\" --input-type=module 2>/dev/null "
      "|| node src/selftest.mjs"), "weak"),
    ("node -e \"require('./app')\"", "weak"),
    ("node -e \"import('./a.js').then(m => { if (!m.ok) process.exit(1) })\"", "strong"),  # it tests something
    ("pytest -q || test -f report.md", "weak"),  # a pass may be the file's alone
    ("pytest -q || exit 1", "strong"),  # the other branch fails: only pytest can make it pass
    ("pytest -q || (echo failed && false)", "strong"),
    ("test -f a.txt && pytest -q", "strong"),  # && still needs both
    ("pytest -q || node --test", "strong"),
])
def test_a_check_with_alternatives_is_as_weak_as_its_weaker_branch(command, strength):
    assert eval_e2e.check_strength(command) == strength


@pytest.mark.parametrize("command,strength", [
    ("curl -s -o /dev/null -w '%{http_code}' http://localhost:5173/", "weak"),
    ('curl -s --output NUL --write-out "%{http_code}" http://127.0.0.1:8000/', "weak"),
    ("curl -fsS -o /dev/null -w '%{http_code}' http://localhost:5173/", "strong"),
    ("curl -sSf -o /dev/null -w '%{http_code}' http://localhost:5173/", "strong"),
    ("curl --fail -s -o /dev/null -w '%{http_code}' http://localhost:5173/", "strong"),
    ("curl -s http://localhost:5173/ | jq -e '.ready == true'", "strong"),
    ("test \"$(curl -s -o /dev/null -w '%{http_code}' http://localhost:5173/x)\" = 404", "strong"),
    ("curl -s localhost:8000/api/menu", "strong"),
    # An option's value is not an option: the f of a user agent is no --fail (found in review).
    ("curl -Afoo -s -o /dev/null -w '%{http_code}' http://localhost:5173/", "weak"),
    ("curl -A '-f' -s -o /dev/null -w '%{http_code}' http://localhost:5173/", "weak"),
    ("curl -so /dev/null -w '%{http_code}' http://localhost:5173/", "weak"),
    # The same weak curl, then something that asserts on it, or a URL the shell computes: not this form.
    ("curl -s -o /dev/null -w '%{http_code}' http://localhost:5173/ | grep -qx 200", "strong"),
    ("curl -s -o /dev/null -w '%{http_code}' \"http://localhost:$(cat port)/\"", "strong"),
    ("curl -s -o /dev/null -w '%{http_code}' 'http://localhost:5173/$(cat port)'", "weak"),  # quoted: a literal
    # A long option's value is not an option either; `--opt=` gives its value, empty, and takes no next word.
    ("curl -s --data-urlencode '-f' -o /dev/null -w '%{http_code}' http://localhost:5173/", "weak"),
    ("curl -s --header= -f -o /dev/null -w '%{http_code}' http://localhost:5173/", "strong"),
    # The last of -f and --no-fail counts.
    ("curl -f --no-fail -s -o /dev/null -w '%{http_code}' http://localhost:5173/", "weak"),
    ("curl --no-fail -f -s -o /dev/null -w '%{http_code}' http://localhost:5173/", "strong"),
])
def test_only_a_standalone_status_reporting_curl_without_fail_is_weak(command, strength):
    assert eval_e2e.check_strength(command) == strength


def test_a_chain_takes_its_plan_from_the_last_task_that_recorded_one():
    """A Continue carries the plan of the task it continues on, and may never record a plan event itself."""
    def task(task_id, continues, steps, success):
        plan = {"steps": steps, "completed": steps, "by_check": steps, "by_self": 0, "by_strong_check": 1,
                "by_weak_check": steps - 1, "with_check": steps, "weak_checks": steps - 1}
        return {"id": task_id, "continues": continues, "success": success, "reason": "finished" if success
                else "interrupted", "verdict": "", "steps": 10, "elapsed": 60.0, "plan": plan,
                "plan_stale_reminders": 1, "program_checks": dict.fromkeys(("ran", "ticked", "not_run", "seconds"), 0),
                "reviews": [], "review_conclusions": 0, "rules": {}, "cost": 0.0}

    [chain] = eval_e2e.chains([task("a", "", 6, False), task("b", "a", 0, True)])
    assert chain["plan"]["steps"] == 6 and chain["share_by_strong_check"] == round(1 / 6, 3)
    assert chain["crashes"] == 1 and chain["author_finished"] and chain["steps"] == 20
