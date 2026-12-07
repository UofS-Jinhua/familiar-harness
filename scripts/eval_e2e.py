"""H27: an end-to-end task, from an empty folder to a judged result, with one command.

    .venv/Scripts/python scripts/eval_e2e.py --case CASE_DIR --model NAME --out DIR [--review]
        [--reviewer NAME] [--step-review on|auto|off] [--runs N] [--max-steps N] [--max-resumes 2]
    .venv/Scripts/python scripts/eval_e2e.py --case CASE_DIR --self-check --out DIR
    .venv/Scripts/python scripts/eval_e2e.py --case CASE_DIR --rejudge RUN_DIR

A case is a folder kept outside the repository (it is test material, not part of Familiar): ``prompt.txt``
(the task), ``acceptance.py`` and optionally ``browser.py`` (the judges, each run as
``python SCRIPT PROJECT OUT.json --work DIR``), and for ``--self-check`` a ``reference/`` app with
``known_bad.toml``.

Each run gets a home of its own (``FAMILIAR_HOME``: only the chosen models' registry entries, and only the
keys their providers need) and an empty folder. ``fam run`` works there as a user would start it, unattended:
stdin from NUL and no ``-y``, so a risky command is refused rather than approved. A task that did not get to
an end (the step limit, a stall, a crash, a timeout) is continued with ``fam run --resume``, at most
``--max-resumes`` times. Then the case's ``acceptance.py`` (HTTP) and ``browser.py`` (a real browser) judge
the folder, ``fam audit`` reads the run, and ``result.json`` holds the numbers: per task, and per chain
(the tasks a Continue strings together, one delegation). With a ``project/`` seed, the project starts on
``main`` and Familiar works on its chat branch. Optional ``case.toml`` entries ``[[turn]]`` give each
prompt and, optionally, the first attempt's step limit. Each turn's branch commit is exported and judged
with ``--turn N`` before the next prompt.

``--self-check`` judges the case's ``reference/`` app and each known-bad version of it (``known_bad.toml``):
the reference must pass every judged check and each known-bad version must fail the checks it names.

Everything a run writes is under ``--out`` (outside the repository); the copied keys are deleted at the end.
"""

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

CHECKOUT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CHECKOUT / "src"))

from familiar.procutil import kill_tree, quiet  # noqa: E402
from familiar.tools.shell_syntax import check_strength  # noqa: E402  (H25: weak or strong)

# Ends a Continue picks up; "finished" with success=false is the model saying it could not be done.
RESUMABLE = {"max_steps", "stalled", "interrupted", "error", "timeout"}
def run(args: list[str], cwd: Path, env: dict[str, str], log: Path, timeout: float | None) -> tuple[int, float, bool]:
    """Run *args* with stdin from NUL and output to *log*: ``(exit code, seconds, timed out)``."""
    started = time.monotonic()
    with log.open("ab") as out:
        process = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=subprocess.STDOUT, **quiet())
        try:
            code = process.wait(timeout)
            return code, round(time.monotonic() - started, 1), False
        except subprocess.TimeoutExpired:
            kill_tree(process)
            process.wait(30)
            return -1, round(time.monotonic() - started, 1), True


def child_env(**extra: str) -> dict[str, str]:
    """The environment of every process a run starts (fam run, audit, the judges): this checkout's code first.

    Found in review: the venv may be an editable install of another checkout, and a child would then run that
    code while result.json records this one's commit.
    """
    path = os.pathsep.join(p for p in (str(CHECKOUT / "src"), os.environ.get("PYTHONPATH", "")) if p)
    return {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": path, **extra}


# ----- the run's home ------------------------------------------------------------------------------------


def make_home(home: Path, model: str | None, reviewer: str | None, step_review: str,
              opening_thinking: int | None) -> tuple[str, str, int]:
    """Write the run's registry and return the model names and the main model's opening thinking setting."""
    from familiar.config import read_secrets
    from familiar.models.registry import Registry, RoleSpec
    from familiar.store import Store

    registry = Registry.load()
    main = registry.resolve("main", model).model.name
    review_model = registry.resolve("main", reviewer).model.name if reviewer else main
    keep = {main, review_model}
    registry.models = {name: spec for name, spec in registry.models.items() if name in keep}
    if main not in registry.models:  # a model found on the server and not written down: keep it as resolved
        registry.models[main] = registry.resolve("main", model).model
    if opening_thinking is not None:
        registry.models[main].opening_thinking_tokens = opening_thinking
    used = {spec.provider for spec in registry.models.values()}
    registry.providers = {name: p for name, p in registry.providers.items() if name in used}
    registry.roles = {role: RoleSpec(model=main, thinking=spec.thinking)
                      for role, spec in registry.roles.items()}
    registry.roles["reviewer"] = RoleSpec(model=review_model, thinking=True)
    home.mkdir(parents=True, exist_ok=True)
    registry.path = home / "models.yaml"
    registry.save(home / "models.yaml")
    secrets = read_secrets()
    needed = {p.api_key_env for p in registry.providers.values() if p.api_key_env and p.api_key_env in secrets}
    if needed:
        (home / "secrets.env").write_text("".join(f"{k}={secrets[k]}\n" for k in sorted(needed)), encoding="utf-8")
    store = Store(home / "familiar.db")
    try:
        store.save_settings({"step_review": step_review})
    finally:
        store.close()
    return main, review_model, registry.models[main].opening_thinking_tokens


# ----- reading a run back -------------------------------------------------------------------------------


def last_event_time(store, task_id: str) -> float | None:
    import sqlite3

    con = sqlite3.connect(store.path)
    try:
        return con.execute("SELECT MAX(ts) FROM events WHERE task_id = ?", (task_id,)).fetchone()[0]
    finally:
        con.close()


def task_numbers(store, record) -> dict[str, Any]:
    """One task's numbers, from its events: what the author did, what the program proved, how review ended."""
    from familiar import audit

    events = store.events(record.id)
    numbers = audit.audit_task(record, events, None)
    rules = Counter(f"{e['rule']}:{e.get('action', '')}" for e in events if e["type"] == "rule")
    plans = [e for e in events if e["type"] == "plan"]
    steps = plans[-1]["steps"] if plans else []
    completed = [s for s in steps if s.get("status") == "completed"]
    strength = Counter(check_strength(s.get("check") or "") or "none" for s in completed if s.get("by") == "check")
    reviews = [{k: e.get(k) for k in ("round", "clean", "skipped", "model") if e.get(k) not in (None, "")}
               for e in events if e["type"] == "review"]
    step_reviews = [e for e in events if e["type"] == "step_review"]
    program = [e for e in events if e["type"] == "step_check"]  # H25: checks the program ran itself
    end = record.finished or last_event_time(store, record.id) or record.created  # a crash left no end time
    return {
        "id": record.id, "continues": record.continues, "success": record.success,
        "reason": "crashed" if record.finished is None else record.reason, "verdict": record.verdict,
        "steps": record.steps or sum(e["type"] == "step_start" for e in events), "sessions": record.sessions,
        "elapsed": round(end - record.created, 1),
        "rules": dict(sorted(rules.items())),
        "plan": {"steps": len(steps), "completed": len(completed),
                 "by_check": sum(s.get("by") == "check" for s in completed),
                 "by_self": sum(s.get("by") == "self" for s in completed),
                 "by_strong_check": strength.get("strong", 0), "by_weak_check": strength.get("weak", 0),
                 "with_check": sum(bool(s.get("check")) for s in steps),
                 "weak_checks": sum(check_strength(s.get("check") or "") == "weak" for s in steps)},
        "plan_stale_reminders": rules.get("plan-stale:reminded", 0),
        "reviews": reviews, "review_conclusions": sum(r.get("clean") is not None and "skipped" not in r
                                                      for r in reviews),
        "step_reviews": len(step_reviews),
        "step_review_conclusions": sum(e.get("clean") is not None for e in step_reviews),
        "program_checks": {"ran": sum(bool(e.get("ran")) for e in program),
                           "ticked": sum(bool(e.get("passed")) and e.get("step") is not None for e in program),
                           "not_run": sum(not e.get("ran") for e in program),
                           "seconds": round(sum(float(e.get("seconds") or 0) for e in program), 1),
                           "by_when": dict(Counter(e.get("at", "") for e in program if e.get("ran")))},
        "stalls": numbers.stalls, "handoffs": numbers.handoffs, "tool_calls": numbers.tool_calls,
        "cost": record.cost,
    }


def chains(tasks: list[dict]) -> list[dict]:
    """The tasks strung together by ``continues``: one delegation each, counted as one."""
    by_id = {t["id"]: t for t in tasks}
    heads = [t for t in tasks if not t["continues"] or t["continues"] not in by_id]
    out = []
    for head in heads:
        links = [head]
        while True:
            nxt = next((t for t in tasks if t["continues"] == links[-1]["id"]), None)
            if nxt is None:
                break
            links.append(nxt)
        last = links[-1]
        # The last task that recorded a plan: a Continue carries its plan on and may never record one itself.
        plan = next((t["plan"] for t in reversed(links) if t["plan"]["steps"]), last["plan"])
        out.append({
            "tasks": [t["id"] for t in links], "continues": len(links) - 1,
            "first_attempt_finished": head["reason"] == "finished" and bool(head["success"]),
            "crashes": sum(t["reason"] == "crashed" or t["reason"] == "interrupted" for t in links),
            "author_finished": bool(last["success"]), "reason": last["reason"], "verdict": last["verdict"],
            "steps": sum(t["steps"] for t in links), "elapsed": round(sum(t["elapsed"] for t in links), 1),
            "plan": plan,
            "share_by_check": round(plan["by_check"] / plan["completed"], 3) if plan["completed"] else None,
            "share_by_strong_check": round(plan["by_strong_check"] / plan["completed"], 3)
            if plan["completed"] else None,
            "plan_stale_reminders": sum(t["plan_stale_reminders"] for t in links),
            "program_checks": {key: sum(t["program_checks"][key] for t in links)
                               for key in ("ran", "ticked", "not_run", "seconds")},
            "reviews": [r for t in links for r in t["reviews"]],
            "review_conclusions": sum(t["review_conclusions"] for t in links),
            "rules": dict(sum((Counter(t["rules"]) for t in links), Counter())),
            "cost": round(sum(t["cost"] for t in links), 4),
        })
    return out


# ----- one run -------------------------------------------------------------------------------------------


def case_files(case: Path) -> dict[str, str]:
    paths = [*case.iterdir(), *(case / "hidden").rglob("*")]
    return {path.relative_to(case).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()[:12]
            for path in sorted(paths) if path.is_file()}


def seed_tree(case: Path) -> str:
    project = case / "project"
    files = sorted(path.relative_to(project).as_posix() for path in project.rglob("*") if path.is_file())
    digest = hashlib.sha256()
    for name in files:
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256((project / name).read_bytes()).digest())
    return digest.hexdigest()[:12]


def judge(case: Path, project: Path, run_dir: Path, env: dict[str, str],
          turn: int | None = None) -> dict[str, Any]:
    """The case's acceptance and browser checks on *project*."""
    found: dict[str, Any] = {}
    for name in ("acceptance", "browser"):
        script = case / f"{name}.py"
        if not script.is_file():
            continue
        out = run_dir / f"{name}.json"
        command = [sys.executable, "-X", "utf8", str(script), str(project), str(out), "--work", str(run_dir / name)]
        if turn is not None:
            command.extend(["--turn", str(turn)])
        code, seconds, timed_out = run(command, run_dir, env, run_dir / f"{name}.log", 1800)
        found[name] = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else {
            "error": f"exit {code}{', timed out' if timed_out else ''}; see {name}.log"}
        found[name]["seconds"] = seconds
    return found


def failed(judged: dict[str, Any]) -> list[str]:
    return [r["id"] for part in judged.values() for r in part.get("results", [])
            if not r["ok"] and r["kind"] in ("api", "browser")]


def counts(judged: dict) -> dict:
    return {name: judged[name].get("counts", "failed to run") if judged.get(name) else "not configured"
            for name in ("acceptance", "browser")}


def count_line(judged: dict) -> str:
    parts = []
    by_judge = counts(judged)
    for name, kind in (("acceptance", "api"), ("browser", "browser")):
        count = by_judge[name]
        if isinstance(count, dict):
            values = count[kind]
            count = f"{values['passed']}/{values['total']}"
        parts.append(f"{kind} {count}")
    return " · ".join(parts)


def rejudge(case: Path, run_dir: Path) -> Path:
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    base = run_dir / ("rejudge-" + time.strftime("%Y%m%d-%H%M%S"))
    out = base
    suffix = 2
    while out.exists():
        out = base.with_name(f"{base.name}-{suffix}")
        suffix += 1
    out.mkdir()
    original = {key: result.get(key, "unknown") for key in ("commit", "case_files", "seed_tree")}
    current = {"commit": commit(), "case_files": case_files(case)}
    if (case / "project").is_dir():
        current["seed_tree"] = seed_tree(case)
    changed: str | list = "unknown"
    if "case_files" in result:
        before, after = original["case_files"], current["case_files"]
        changed = [
            {"file": path, "change": "added" if path not in before else "deleted" if path not in after else "modified"}
            for path in sorted(before.keys() | after.keys()) if before.get(path) != after.get(path)
        ]
    turns = {turn["delivery"]: turn for turn in result.get("turns", [])}
    comparisons = {}
    env = child_env()
    for delivery in result.get("deliveries", ["project"]):
        destination = out / delivery
        destination.mkdir()
        turn = turns.get(delivery)
        judged = judge(case, run_dir / delivery, destination, env, turn["turn"] if turn else None)
        comparisons[delivery] = {"original": counts(turn if turn else result), "now": counts(judged)}
    report = {"original": original, "rejudge": current, "changed": changed, "counts": comparisons}
    (out / "rejudge.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def call_task(store, project: Path, command: list[str], env: dict[str, str], log: Path,
              timeout: float | None, turn: int) -> tuple:
    chat = store.latest_chat(project)
    previous = {task.id for task in store.tasks(chat)} if chat else set()
    code, seconds, timed_out = run(command, CHECKOUT, env, log, timeout)
    chat = store.latest_chat(project)
    records = [task for task in store.tasks(chat) if task.id not in previous] if chat else []
    last = records[-1] if records else None
    reason = ("no task" if last is None else "timeout" if timed_out else
              "crashed" if last.finished is None else last.reason)
    attempt = {"exit": code, "seconds": seconds, "reason": reason, "success": bool(last and last.success),
               "turn": turn, "task_id": last.id if last else ""}
    print(f"    exit {code} · {reason} · {seconds:.0f}s", flush=True)
    return chat, last, attempt


def git(project: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=project, check=True, stdout=subprocess.PIPE, **quiet()).stdout


def prepare_seed(seed: Path, project: Path) -> str:
    shutil.copytree(seed, project)
    git(project, "init", "-b", "main")
    git(project, "config", "--local", "user.name", "eval")
    git(project, "config", "--local", "user.email", "eval@example.invalid")
    git(project, "add", "-A")
    git(project, "commit", "-m", "seed")
    return git(project, "rev-parse", "HEAD").decode().strip()


def export_branch(project: Path, branch: str, destination: Path) -> str:
    revision = git(project, "rev-parse", branch).decode().strip()
    with tarfile.open(fileobj=io.BytesIO(git(project, "archive", revision))) as archive:
        archive.extractall(destination, filter="data")
    return revision


def scores(judged: dict) -> dict:
    return {
        "acceptance": {k: v for k, v in judged.get("acceptance", {}).items() if k != "server_log"},
        "browser": {k: v for k, v in judged.get("browser", {}).items() if k != "server_log"},
        "failed_checks": failed(judged),
    }


def one_run(case: Path, run_dir: Path, args: argparse.Namespace, prompts: list[dict]) -> dict[str, Any]:
    from familiar.store import Store

    home, project = run_dir / "home", run_dir / "project"
    seeded = (case / "project").is_dir()
    run_dir.mkdir(parents=True)
    result: dict[str, Any] = {"attempts": [], "tasks": [], "chains": [], "deliveries": []}
    if seeded:
        result.update(seed_commit=prepare_seed(case / "project", project), turns=[])
    else:
        project.mkdir()
    main, review_model, opening_thinking = make_home(home, args.model, args.reviewer, args.step_review,
                                                    args.opening_thinking)
    result.update(model=main, reviewer=review_model if args.review else "", opening_thinking=opening_thinking)
    judge_env = child_env()
    env = child_env(FAMILIAR_HOME=str(home))
    # The keys the author's runs need, on disk only while one runs: a judge starts the delivered program, and
    # that is not to find them (found in review; before the turns, they were deleted before judging).
    keys = home / "secrets.env"
    key_text = keys.read_text(encoding="utf-8") if keys.is_file() else ""
    common = [sys.executable, "-m", "familiar.cli.main", "run", "-w", str(project), "-m", main,
              *(["--review"] if args.review else []), *(["--plain-commits"] if seeded else [])]
    timeout = args.timeout * 60 if args.timeout else None
    store = Store(home / "familiar.db")
    round_times = []
    chat = None
    try:
        for turn, prompt in enumerate(prompts, 1):
            first = len(result["attempts"])
            started = time.monotonic()
            for attempt in range(args.max_resumes + 1):
                number = len(result["attempts"]) + 1
                steps = args.max_steps if attempt else prompt.get("max_steps", args.max_steps)
                command = [*common, "--max-steps", str(steps)]
                if chat:
                    command.extend(["--chat", chat])
                if attempt:
                    command.append("--resume")
                elif prompt["prompt"]:
                    command.extend(["--", prompt["prompt"]])
                print(f"  attempt {number}: fam run {'--resume' if attempt else '(task)'}", flush=True)
                if key_text:
                    keys.write_text(key_text, encoding="utf-8")
                chat, last, call = call_task(store, project, command, env, run_dir / f"fam-{number}.log", timeout, turn)
                result["attempts"].append(call)
                if last is None or last.success or call["reason"] not in RESUMABLE | {"crashed"}:
                    break
            wall = round(time.monotonic() - started, 1)
            round_times.append(wall)
            keys.unlink(missing_ok=True)
            round_attempts = result["attempts"][first:]
            by_id = {record.id: record for record in store.tasks(chat)} if chat else {}
            tasks = [task_numbers(store, by_id[call["task_id"]]) for call in round_attempts if call["task_id"]]
            result["tasks"].extend(tasks)
            round_chains = chains(tasks)
            result["chains"].extend(dict(chain, turn=turn, wall_seconds=wall) for chain in round_chains)
            if not seeded:
                result["deliveries"].append("project")
                print("  judging", flush=True)
                result.update(scores(judge(case, project, run_dir, judge_env)))
                continue
            branch = store.chat(chat).branch if chat else ""
            revision = delivery = ""
            judged = {}
            if tasks:
                delivery = f"delivery-turn{turn}"
                revision = export_branch(project, branch, run_dir / delivery)
                result["deliveries"].append(delivery)
                judge_dir = run_dir / f"judge-{delivery}"
                judge_dir.mkdir()
                judged = judge(case, run_dir / delivery, judge_dir, judge_env, turn)
            first_finished = bool(round_chains and round_chains[0]["first_attempt_finished"])
            resumes = len(round_attempts) - 1
            result["turns"].append({"turn": turn, "branch": branch, "commit": revision, "delivery": delivery,
                                    "first_attempt_finished": first_finished, "resumes": resumes,
                                    "wall_seconds": wall, **scores(judged)})
            verdict = tasks[-1]["verdict"] if tasks else "no task"
            judge_counts = count_line(judged) if tasks else "not judged"
            print(f"  turn {turn} · first attempt {'finished' if first_finished else 'incomplete'} · "
                  f"{resumes} resume(s) · verdict {verdict} · {judge_counts}", flush=True)
            if last is None or last.reason != "finished" or not last.success:
                break
    finally:
        store.close()
        keys.unlink(missing_ok=True)
    result["wall_seconds"] = round(sum(round_times), 1)
    audit_log = run_dir / "audit.json"
    run([sys.executable, "-m", "familiar.cli.main", "audit", "-w", str(project), "--json"], CHECKOUT, env,
        audit_log, 300)
    try:
        result["audit"] = json.loads(audit_log.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result["audit"] = {"error": audit_log.read_text(encoding="utf-8", errors="replace")[-500:]}
    return result


# ----- the self-check ------------------------------------------------------------------------------------


def make_venv(project: Path, log: Path) -> None:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    run([sys.executable, "-m", "venv", ".venv"], project, env, log, 600)
    python = project / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    code, _, _ = run([str(python), "-m", "pip", "install", "-q", "-r", "requirements.txt"], project, env, log, 1200)
    if code:
        raise SystemExit(f"pip install failed for the reference app; see {log}")


def self_check(case: Path, out: Path) -> dict[str, Any]:
    """The reference passes; every known-bad version fails what it should."""
    project = out / "app"  # the variants judge it in turn, each in a folder named after itself
    if not (project / ".venv").is_dir():
        if project.exists():
            shutil.rmtree(project)
        shutil.copytree(case / "reference", project)
        make_venv(project, out / "venv.log")
    env = child_env()
    mutants = tomllib.loads((case / "known_bad.toml").read_text(encoding="utf-8")).get("mutant", [])
    report: dict[str, Any] = {"variants": []}
    for mutant in [None, *mutants]:
        name = mutant["name"] if mutant else "reference"
        print(f"  {name}", flush=True)
        target = project / mutant["file"] if mutant else None
        original = target.read_text(encoding="utf-8") if target else ""
        if mutant:
            if original.count(mutant["old"]) != 1:
                raise SystemExit(f"{name}: the text to replace is not in {mutant['file']} exactly once")
            target.write_text(original.replace(mutant["old"], mutant["new"]), encoding="utf-8")
        try:
            run_dir = out / name
            if run_dir.exists():
                shutil.rmtree(run_dir)
            run_dir.mkdir(parents=True)
            judged = judge(case, project, run_dir, env)
        finally:
            if mutant:
                target.write_text(original, encoding="utf-8")
        red = failed(judged)
        expected = set(mutant["must_fail"]) if mutant else set()
        ok = expected <= set(red) and (bool(mutant) or not red)
        report["variants"].append({"name": name, "ok": ok, "failed": red, "must_fail": sorted(expected),
                                   "counts": {part: judged[part].get("counts") for part in judged}})
        print(f"    {'ok' if ok else 'WRONG'} · red: {', '.join(red) or 'none'}", flush=True)
    report["ok"] = all(v["ok"] for v in report["variants"])
    return report


# ----- main ----------------------------------------------------------------------------------------------


def commit() -> str:
    done = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=CHECKOUT, capture_output=True, text=True,
                          **quiet())
    dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=CHECKOUT,
                           capture_output=True, text=True, **quiet()).stdout.strip()
    return done.stdout.strip() + ("+dirty" if dirty else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case", required=True, help="the case's folder (outside the repository)")
    parser.add_argument("--out", help="where the runs go (outside the repository)")
    parser.add_argument("--rejudge", help="judge a previous run's deliveries again")
    parser.add_argument("--model", help="the model to run (default: the main role's)")
    parser.add_argument("--opening-thinking", type=int, help="override the main model's opening thinking tokens")
    parser.add_argument("--reviewer", help="the reviewer's model (default: the same model)")
    parser.add_argument("--review", action="store_true", help="the whole-task review, as `fam run --review`")
    parser.add_argument("--step-review", choices=["on", "auto", "off"], default="auto")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--max-steps", type=int, default=100)
    parser.add_argument("--max-resumes", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=240, help="minutes for each fam run, 0 for none")
    parser.add_argument("--self-check", action="store_true", help="judge the reference app and its known-bad "
                                                                  "versions instead of running a model")
    args = parser.parse_args(argv)
    case = Path(args.case).resolve()
    if args.rejudge:
        print(rejudge(case, Path(args.rejudge).resolve()))
        return 0
    if not args.out:
        parser.error("--out is required unless using --rejudge")
    config = case / "case.toml"
    seeded = (case / "project").is_dir()
    prompts = tomllib.loads(config.read_text(encoding="utf-8")).get("turn", []) if seeded and config.is_file() else []
    if not prompts:
        prompt = case / "prompt.txt"
        if not prompt.is_file():
            raise SystemExit(f"no case in {case}: it has neither prompt.txt nor [[turn]] entries")
        prompts = [{"prompt": prompt.read_text(encoding="utf-8").strip()}]
    name = case.name
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if args.self_check:
        report = self_check(case, out / "self-check")
        (out / "self-check.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"self-check {'passed' if report['ok'] else 'FAILED'}: {out / 'self-check.json'}")
        return 0 if report["ok"] else 1
    stamp = time.strftime("%Y%m%d-%H%M%S")
    results = []
    for number in range(1, args.runs + 1):
        run_dir = out / f"{name}-{stamp}" / f"run{number}"
        print(f"run {number}/{args.runs} → {run_dir}", flush=True)
        provenance = {"case_files": case_files(case)}
        if seeded:
            provenance["seed_tree"] = seed_tree(case)
        result = {"case": name, "commit": commit(), **provenance, "review": args.review, "step_review": args.step_review,
                  "max_steps": args.max_steps, "run": number, **one_run(case, run_dir, args, prompts)}
        (run_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        results.append(result)
        if not seeded:
            chain = result["chains"][-1] if result["chains"] else {}
            print(f"  {len(result['attempts'])} attempt(s) · "
                  f"author {'finished' if chain.get('author_finished') else chain.get('reason')} · "
                  f"verdict {chain.get('verdict', '')} · {count_line(result)} · "
                  f"failed: {', '.join(result['failed_checks']) or 'none'}", flush=True)
        print(f"  wall time: {result['wall_seconds']:.1f}s", flush=True)
    if args.runs > 1:
        (out / f"{name}-{stamp}" / "results.json").write_text(json.dumps(results, ensure_ascii=False,
                                                                              indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
