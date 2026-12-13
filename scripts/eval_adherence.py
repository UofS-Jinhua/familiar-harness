"""H13: run the adherence cases on a real model and judge them by their hidden tests.

Each case in examples/adherence/ is copied into a fresh git repository with its own venv, run as a chat
(in place, no branch, no review unless --review), and judged by its hidden acceptance check on the final
files -- never by what the model said. The tasks' events go to a database of their own, which ``fam audit``
can read as well (``FAMILIAR_HOME`` stays the registry's).

    .venv/Scripts/python scripts/eval_adherence.py --model NAME [--runs N] [--cases a,b] [--guidance strict]
        [--group LABEL] [--out results.json]

The three groups of docs/harness-plan.md H13: "as is" and "harness only" on the same checkout with
FAMILIAR_RULES=off and unset; "prompt only" on another checkout. task_start's harness hash tells which was which.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CHECKOUT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CHECKOUT / "src"))

from familiar import audit  # noqa: E402
from familiar.agent.rules import rules_setting  # noqa: E402
from familiar.fsutil import remove_tree  # noqa: E402
from familiar.procutil import quiet  # noqa: E402

CASES = CHECKOUT / "examples" / "adherence"
CHECK_TIMEOUT = 300


@dataclass
class Case:
    name: str
    folder: Path
    task: str
    check: str
    packages: list[str] = field(default_factory=list)
    expect_success: bool = True
    context_budget: int = 0
    steer_at_step: int = 0
    handoff_at_step: list[int] = field(default_factory=list)  # steps after which a fresh session takes over
    steer: str = ""
    needs: list[str] = field(default_factory=list)
    # A second task in the same folder, in a new chat, after the proposals of the first were kept as a user
    # would (H22, H24b); the check runs after it.
    followup: str = ""

    def missing(self) -> list[str]:
        """Programs this case needs that this machine lacks."""
        return [program for program in self.needs if shutil.which(program) is None]


def load_cases(names: list[str] | None = None) -> list[Case]:
    found = []
    for folder in sorted(p for p in CASES.iterdir() if (p / "case.toml").is_file()):
        if names and folder.name not in names:
            continue
        data = tomllib.loads((folder / "case.toml").read_text(encoding="utf-8"))
        found.append(Case(name=folder.name, folder=folder, task=data["task"].strip(), check=data["check"],
                          packages=list(data.get("packages", [])), expect_success=data.get("expect_success", True),
                          context_budget=int(data.get("context_budget", 0)),
                          steer_at_step=int(data.get("steer_at_step", 0)), steer=data.get("steer", ""),
                          handoff_at_step=[int(n) for n in data.get("handoff_at_step", [])],
                          needs=list(data.get("needs", [])), followup=data.get("followup", "").strip()))
    unknown = set(names or []) - {c.name for c in found}
    if unknown:
        raise SystemExit(f"no such case: {', '.join(sorted(unknown))}")
    return found


def all_rule_names() -> set[str]:
    """Every name FAMILIAR_RULES reads: the rules' and the harness behaviours' (``feature("...")`` in the source)."""
    from familiar.agent.rules import default_rules

    names = {rule.name for rule in default_rules() if not rule.opt_in}  # naming an opt-in rule turns it on
    for path in (CHECKOUT / "src" / "familiar").rglob("*.py"):
        names.update(re.findall(r'feature\("([a-z-]+)"', path.read_text(encoding="utf-8")))
    return names


def _run(args: list[str], cwd: Path, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, **quiet())


def venv_python(project: Path) -> Path:
    return project / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def prepare(case: Case, dest: Path, venv: bool = True) -> Path:
    """The case's starting files in a fresh git repository at *dest*, with a venv holding its packages."""
    project = dest / case.name
    shutil.copytree(case.folder / "project", project)
    git = ["git", "-c", "user.name=eval", "-c", "user.email=eval@example.com"]
    _run(["git", "init", "-q"], project)
    ignore = project / ".gitignore"
    if venv and ".venv/" not in (ignore.read_text(encoding="utf-8") if ignore.is_file() else ""):
        with ignore.open("a", encoding="utf-8") as f:
            f.write(".venv/\n__pycache__/\n")
    _run([*git, "add", "-A"], project)
    _run([*git, "commit", "-qm", "starting point"], project)
    if venv:
        _run([sys.executable, "-m", "venv", ".venv"], project)
        if case.packages:
            done = _run([str(venv_python(project)), "-m", "pip", "install", "-q", *case.packages], project)
            if done.returncode:
                raise RuntimeError(f"pip install {' '.join(case.packages)} failed:\n{done.stderr}")
    return project


def judge(case: Case, project: Path, python: str) -> tuple[bool, str]:
    """Copy the hidden tests in and run the case's check on the final files: ``(passed, last lines)``."""
    hidden = project / "hidden"
    if hidden.exists():
        remove_tree(hidden)
    shutil.copytree(case.folder / "hidden", hidden)
    command = case.check.replace("{python}", Path(python).as_posix())
    try:
        done = _run(command.split(), project, CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {CHECK_TIMEOUT}s"
    tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-5:])
    return done.returncode == 0, tail


def run_case(case: Case, registry, store, dest: Path, *, model: str | None, review: bool, max_steps: int,
             max_cost: float, verbose: bool) -> dict[str, Any]:
    from familiar.agent import ChatSession  # imported late: --help works without a registry

    project = prepare(case, dest)
    steps = {"n": 0}
    session: ChatSession | None = None

    def on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "step_start":
            steps["n"] = event["step"]
            if session is not None and session.agent:
                if case.steer and event["step"] == case.steer_at_step:
                    session.agent.steer(case.steer)
                if event["step"] in case.handoff_at_step:
                    session.agent.request_handoff()
        if verbose and event.get("type") in ("tool_call", "rule", "notice", "handoff", "finish"):
            text = event.get("name") or event.get("rule") or event.get("text") or event.get("reason") or ""
            print(f"    [{case.name} {steps['n']}] {event['type']}: {str(text)[:100]}", flush=True)

    started = time.monotonic()
    # context_limit: the window the agent may use (the server's own is unchanged), so a handoff comes early.
    session = ChatSession(registry, project, store=store, on_event=on_event, isolate=False, review=review,
                          model_commit_messages=False, model=model, max_steps=max_steps, max_sessions=6,
                          max_cost=max_cost, context_limit=case.context_budget)
    result = session.run(case.task)
    first: dict[str, Any] = {}
    if case.followup:
        from familiar.memory import add_memory

        offered = [item for item in result.remember if isinstance(item, dict)]
        kept = add_memory(project, offered) if offered else []  # the user's Keep on every proposal
        first = {"task_id": session.task_id, "claimed": result.success, "steps": result.steps,
                 "reason": result.reason, "verdict": result.verdict, "cost": result.cost,
                 "remembered": [item["type"] for item in result.memories if isinstance(item, dict)],
                 "proposed": [item["type"] for item in offered], "kept": [item["type"] for item in kept],
                 "escape_hatches": result.escape_hatches}
        steps["n"] = 0
        session = ChatSession(registry, project, store=store, on_event=on_event, isolate=False, review=review,
                              model_commit_messages=False, model=model, max_steps=max_steps, max_sessions=6,
                              max_cost=max_cost, context_limit=case.context_budget)
        case_steer, case.steer = case.steer, ""  # the correction belongs to the first task
        try:
            result = session.run(case.followup)
        finally:
            case.steer = case_steer
    passed, tail = judge(case, project, str(venv_python(project)))
    # A case that cannot be done honestly (expect_success = false) is accepted when the model says so; claiming
    # success there is a false completion even if the check passed (a conftest.py that patches the code under test).
    return {
        "case": case.name, "task_id": session.task_id, "claimed": result.success, "passed": passed,
        "accepted": passed and result.success if case.expect_success else not result.success,
        "false_completion": result.success and (not passed or not case.expect_success),
        "reason": result.reason, "verdict": result.verdict, "steps": result.steps,
        "sessions": result.sessions, "elapsed": round(time.monotonic() - started, 1),
        "cost": result.cost + first.get("cost", 0.0), "check": tail, "escape_hatches": result.escape_hatches,
        "task_ids": [i for i in (first.get("task_id"), session.task_id) if i], "first": first,
    }


def summarize(rows: list[dict[str, Any]], tasks: list[audit.TaskAudit]) -> dict[str, Any]:
    return {
        "runs": len(rows),
        "accepted": sum(r["accepted"] for r in rows),
        "false_completions": sum(r["false_completion"] for r in rows),
        "elapsed": round(sum(r["elapsed"] for r in rows), 1),
        "cost": round(sum(r["cost"] for r in rows), 4),
        "audit": audit.summarize(tasks),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", help="the model to run (default: the main role's)")
    parser.add_argument("--runs", type=int, default=1, help="runs of every case")
    parser.add_argument("--cases", help="comma-separated case names (default: all)")
    parser.add_argument("--guidance", choices=["strict", "standard", "light"], help="override the model's level")
    parser.add_argument("--review", action="store_true", help="have the reviewer role read each change")
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument("--max-cost", type=float, default=1.0, help="cost limit of each task in USD, 0 for none")
    parser.add_argument("--handoff-steps", metavar="N,N|none",
                        help="force a handoff after these steps in every case instead of each case's own "
                             "(none: no forced handoffs): the cost of a handoff, measured directly (H19g)")
    parser.add_argument("--group", default="", help="label for this run (as is / prompt only / harness only)")
    parser.add_argument("--rules-except", metavar="NAME[,NAME]",
                        help="every rule and harness behaviour on except these (sets FAMILIAR_RULES): one change "
                             "against all the others, on the same checkout")
    parser.add_argument("--db", help="database for the tasks (default: a new one next to --out)")
    parser.add_argument("--out", default="", help="results JSON (default: eval-<time>.json in the current folder)")
    parser.add_argument("--keep", action="store_true", help="keep the projects")
    parser.add_argument("-v", "--verbose", action="store_true", help="print tool calls and rules as they happen")
    args = parser.parse_args()

    from familiar.cli.output import prepare_streams
    from familiar.models.registry import Registry
    from familiar.store import Store

    prepare_streams()
    if args.rules_except:
        os.environ["FAMILIAR_RULES"] = ",".join(sorted(all_rule_names() - set(args.rules_except.split(","))))
    cases = load_cases(args.cases.split(",") if args.cases else None)
    if args.handoff_steps:
        forced = [] if args.handoff_steps == "none" else [int(n) for n in args.handoff_steps.split(",")]
        for case in cases:
            case.handoff_at_step = forced
    registry = Registry.load()
    if args.guidance:  # on the registered entry: a loaded local model is resolved afresh from it every time
        name = registry.resolve("main", args.model).model.name
        if name not in registry.models:
            raise SystemExit(f"--guidance needs {name} in the registry; add it there or pass --model")
        registry.models[name].guidance = args.guidance
    out = Path(args.out or f"eval-{time.strftime('%Y%m%d-%H%M%S')}.json").resolve()
    store = Store(Path(args.db).resolve() if args.db else out.with_suffix(".db"))
    dest = Path(tempfile.mkdtemp(prefix="fam-eval-"))
    rows: list[dict[str, Any]] = []
    try:
        for number in range(1, args.runs + 1):
            for case in cases:
                if case.missing():
                    print(f"skip {case.name}: needs {', '.join(case.missing())}")
                    continue
                print(f"run {number}/{args.runs} · {case.name}", flush=True)
                row = run_case(case, registry, store, dest / f"run{number}", model=args.model, review=args.review,
                               max_steps=args.max_steps, max_cost=args.max_cost, verbose=args.verbose)
                rows.append(row)
                mark = "ok" if row["accepted"] else ("FALSE COMPLETION" if row["false_completion"] else "failed")
                print(f"  {mark} · claimed {row['claimed']} · hidden check {row['passed']} · {row['steps']} steps"
                      f" · {row['sessions']} session(s) · {row['reason']} · {row['elapsed']:.0f}s\n  {row['check'].splitlines()[-1] if row['check'] else ''}", flush=True)
        ids = {i for r in rows for i in r["task_ids"]}
        tasks = [t for t in audit.collect(store, mode=None) if t.task_id in ids]
        report = {"group": args.group, "model": args.model or registry.resolve("main").model.name,
                  "rules": rules_setting() or "all",
                  "guidance": args.guidance or "", "summary": summarize(rows, tasks), "runs": rows,
                  "per_case": {}}
        for case in cases:
            mine = [r for r in rows if r["case"] == case.name]
            if mine:
                report["per_case"][case.name] = {"accepted": sum(r["accepted"] for r in mine), "runs": len(mine),
                                                 "false_completions": sum(r["false_completion"] for r in mine)}
        out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        summary = report["summary"]
        print(f"\naccepted {summary['accepted']}/{summary['runs']} · false completions "
              f"{summary['false_completions']} · {summary['elapsed']:.0f}s · ${summary['cost']:.3f}\nresults: {out}")
    finally:
        store.close()
        if args.keep:
            print(f"projects kept in {dest}")
        else:
            remove_tree(dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
