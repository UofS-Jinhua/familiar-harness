"""A second pass over the work: one model writes, another reads the diff.

KISS Sorcar gets this by asking for it in the prompt ("use model A to code and
model B to review"). Here it is a switch on the run, because a small local model
does not reliably orchestrate that itself, and because the reviewer should be
unable to edit: it reads, runs tests, and reports.

The verdict is mechanical rather than parsed from prose: the reviewer ends with
``finish(success=True)`` when the change is good and ``finish(success=False)``
with a numbered list when it is not.
"""

import re
import threading

from familiar.agent.budget import Budget
from familiar.agent.taint import Taint, WebSources
from familiar.agent.loop import Agent, EventSink
from familiar.models.registry import Registry
from familiar.tools.shell import Approver

MAX_REVIEW_STEPS = 30


def step_review_setting(value: str | None) -> str:
    """Normalize the user setting once, when a run enters the program."""
    return value if value in ("off", "on") else "auto"


REVIEW_TASK = """\
You are reviewing another model's change before it is handed over. Do not edit anything.

# The task it was given
{task}

# What it changed (diff)
```diff
{diff}
```
{checks}{earlier}{carried}
# How to review
- Read the files it touched, and the callers or tests around them.
- Check every requirement of the task against what the diff actually does.
- Look for bugs it introduced, code it forgot to update, and claims it did not verify.
- **Run the tests with RunTests and read the output yourself.** A claim in the summary is not \
evidence. If they fail, that is the first finding. Only skip this if there is no test command at all.
- **Judge whether the tests prove anything.** A test that replaces the thing under test with a \
stub, asserts on the stub, or only checks that a function was called proves nothing; so does a test \
that would still pass with the change reverted. Say so when you see it, and say what the test should \
exercise instead (the real file, the real command, the real request). Faking a genuinely external \
dependency — a paid API, a remote host, the clock — is fine; faking the code under test is not.
- If the change adds behaviour and no test covers it, that is a finding.
- **A check that was made weaker is a finding unless something else now proves the same thing.** A deleted \
test, a loosened assertion or threshold, or a failing check turned into a printed note makes a failure \
disappear without fixing it; say what it used to prove.
- A failing test is only this change's fault if the diff explains it. Tests that fail in code the diff does not touch were most likely already failing; say so instead of blaming the change. You cannot run anything but the project's test command, so reason from the diff.
- **Try the one thing a user most needs from the result, the way a user would.** For a web page, open it with \
ViewPage (the built page such as dist/index.html, or a dev server that is still running) and do that one \
interaction with its steps: book a table, log out and in again, open the scene and look at what the task \
describes; read the app's state with eval. Otherwise run, with RunTests, a test that goes through the way a \
user reaches it (the command, the HTTP route). A passing suite alone is not this: tests often fake the browser, \
the clock or the time zone. In your summary say what you did, what you saw, and whether it worked; if you had \
no way to try it, write `Not verified:` and name it.

When you are done, call finish:
- No real problem: finish(success=true, summary="what you checked, and what you tried as a user").
- Otherwise: finish(success=false, summary=<numbered list; each item names the file and what is \
wrong, concretely enough to fix>). Report only real problems, not style preferences.\
"""

# One step's review (H3c): the step's acceptance, its own diff and the checks already run for it, in a few
# steps. Measured: given the whole task's review instructions (run the tests, read the callers, try the page)
# in 8 steps, 9 of 10 step reviews on a local model and 2 of 3 on a cloud one ran out of steps without a verdict.
STEP_REVIEW_TASK = """\
You are checking one step of another model's work before it moves on. Do not edit anything.

# The step to check
{steps}

# What this step changed (diff)
```diff
{diff}
```
{checks}{earlier}
# The whole task, for context only
{task}

# How to check
- Check only what this step's acceptance asks for, against the diff. The rest of the task is not this review's.
- The checks above already ran on the files as they are: read their output instead of running them again. \
Run something yourself only if the acceptance needs it and no check above covers it.
- Read only the files you need: those the diff touches, and a caller when the change depends on it.
- You have {max_steps} steps. Call finish by step {deadline} at the latest, with what you have.

Then call finish:
- The step does what its acceptance asks: finish(success=true, summary="what you checked; anything you could \
not check, after `Not verified:`").
- Otherwise: finish(success=false, summary=<numbered list; each item names the file and what is wrong>). Only \
real problems in this step.\
"""

# A step without a written acceptance is judged by what its text says it achieves.
STEP_NO_ACCEPT = "(none written: judge by the outcome the step's text names)"


def step_scope(step) -> str:
    """A plan step as a reviewer is shown it: what it is judged by, its acceptance, and the check to prove it.

    Measured: in the runs reviewed, all nine steps under review had no acceptance written, so the reviewer had
    nothing to check without the step's own check and the rule for a missing acceptance.
    """
    return (f"Step {step.id}: {step.text}\nAccept: {step.accept or STEP_NO_ACCEPT}"
            + (f"\nIts check: `{step.check}`" if step.check else ""))

# Asked instead of handoff notes when a reviewer reaches its step limit (Agent.last_word): nobody continues a
# review, so the last request gets the verdict. Measured: a reviewer's notes at its limit said "the evidence is
# complete, only finish remains", and the review counted as giving no verdict.
REVIEW_LAST_WORD = """\
You have no steps left. Give your verdict now from what you have read and run. Reply in text, no tool call. \
The first line is exactly `VERDICT: clean` or `VERDICT: problems`. For problems, a numbered list follows, \
each item naming the file and what is wrong. End with a line `Not verified:` naming what you could not check, \
if anything."""
VERDICT_LINE = re.compile(r"^[*`\s]*VERDICT:\s*(clean|problems)\b[*`.\s]*$", re.IGNORECASE)
LAST_WORD_MARK = "Its last word:"  # how Agent puts the last word into a step-limit summary


def read_verdict(text: str) -> tuple[bool, str] | None:
    """``(clean, findings)`` from a reviewer's text, or ``None`` when it gives no verdict.

    Only the first line that says anything counts (a verdict quoted further down is not the reviewer's); a
    `problems` verdict needs at least one finding besides what it could not verify.
    """
    lines = [line for line in text.strip().splitlines() if line.strip()]
    found = VERDICT_LINE.match(lines[0]) if lines else None
    if found is None:
        return None
    rest = "\n".join(lines[1:]).strip()
    if found.group(1).lower() == "clean":
        return True, rest or "the reviewer found no problem in what it had time to check"
    findings = [line for line in lines[1:] if not line.strip().lower().startswith("not verified:")]
    return (False, rest) if findings else None

FIX_TASK = """\
A reviewer read your changes and found problems. Fix them.

# The original task
{task}

# What the reviewer found
{findings}

Fix each item, verify as usual, then finish with what you changed."""

# The author's own checks, run again by the program just now: their real output, not the author's report.
CHECKS_RERUN = """
# The checks the author ran, run again just now
These are the commands the author used to check its work, run again by the program (not by the author) \
on the files as they are now. Read the output yourself: a check that passes while it prints a failure, or \
that no longer tests what the task needs, is a finding.

{runs}
"""

# The second look, after the author fixed the first findings: those come first.
EARLIER_FINDINGS = """
# What you found the first time
You reviewed this change before; the author has since tried to fix these. Check each one first: is it \
really fixed, or did the failure only stop showing (a check weakened, a case no longer exercised)? \
Then review the rest as usual. If the fix itself broke something that worked before -- a regression -- \
begin that item with `REGRESSION:`; only then does the author get one more pass.

{findings}
"""

# A step an earlier review found problems in, looked at again (its diff runs from where that review saw it, when
# that checkpoint is still there).
STEP_EARLIER_FINDINGS = """
# What an earlier review of this step found
The author has since tried to fix these. Check each one first: is it really fixed, or did the failure only stop \
showing? Then the rest of the step as usual.

{findings}
"""

# What the step reviews leave to the task's review (chat.py): steps none of them read, findings none settled.
CARRIED = """
# Left to this review by the step reviews
{items}

Check these with the rest: a finding above stands until the change shows it fixed.
"""
CARRIED_UNREVIEWED = "{step}\nNo step review read it: its work was done under an earlier step."
CARRIED_OPEN = "{step}\nIts step review found this, and no later review settled it:\n{findings}"
CARRIED_GONE_STEP = ("Step {id} (no longer in the plan: the plan was replaced after this review; "
                     "judge the finding against the change as it is now)")

# Marks a finding of the second look as broken by the fix (chat.py gives the author one more pass for it).
REGRESSION_MARK = "REGRESSION:"

FIX_REGRESSION_TASK = """\
Your fix for the reviewer's findings broke something that worked before. Fix that; fix the other items \
too if they are quick.

# The original task
{task}

# What the reviewer found after your fix
{findings}

This is the last pass and nobody reviews it again, so check it yourself: run the checks that cover what \
you change, then finish with what you changed."""


def review_changes(
    registry: Registry,
    workspace,
    task: str,
    diff: str,
    *,
    role: str = "reviewer",
    on_event: EventSink | None = None,
    stop_event: threading.Event | None = None,
    approver: Approver | None = None,
    task_model: str | None = None,
    earlier: str = "",
    checks: str = "",
    steps: str = "",
    carried: str = "",
    max_steps: int = MAX_REVIEW_STEPS,
    model: str | None = None,
    task_budget: Budget,
    task_taint: Taint,
    task_sources: WebSources,
) -> tuple[bool | None, str, str]:
    """Read the diff with the reviewer's model. Returns ``(clean, findings, model name)``.

    ``clean`` is ``None`` when the reviewer gave no verdict (an error, the step limit, a stop); findings
    then says why, and it is not something for the author to fix.

    A ``reviewer`` role left at ``auto`` reviews on the task's own model when that is local
    (``Registry.helper``); naming a model -- a cloud one, say -- gives a cross-vendor review.
    *earlier* is a first review's findings, for the second look after the author fixed them; *checks* is the
    output of the author's checks run again (``CheckLog.rerun``); *steps*, when given, makes it one step's review
    (``STEP_REVIEW_TASK``; *earlier* is then its first review's findings). *carried* is what the step reviews left
    to the task's review (``CARRIED``). The review is paid from *task_budget*, the task's own (H10a). At its step
    limit the reviewer is asked for its verdict (``REVIEW_LAST_WORD``); one that gives none counts as no verdict.
    """
    helper, thinking = registry.helper(role, task_model)
    model = model or helper
    agent = Agent(registry, workspace, role=role, model=model, thinking=thinking, on_event=on_event,
                  max_steps=max_steps, max_sessions=1, last_word=REVIEW_LAST_WORD, stop_event=stop_event,
                  read_only=True, approver=approver, task_budget=task_budget, task_taint=task_taint,
                  task_sources=task_sources)
    looked = STEP_EARLIER_FINDINGS if steps else EARLIER_FINDINGS
    extra = {"checks": CHECKS_RERUN.format(runs=checks) if checks else "",
             "earlier": looked.format(findings=earlier) if earlier else ""}
    try:
        result = agent.run(STEP_REVIEW_TASK.format(task=task, steps=steps, diff=diff, max_steps=max_steps,
                                                   deadline=max(1, max_steps - 2), **extra) if steps
                           else REVIEW_TASK.format(task=task, diff=diff, carried=carried, **extra))
        if result.reason in ("max_steps", "implicit_finish"):
            # Its last word at the step limit, or a reply in text instead of finish: read for a verdict, never
            # taken as clean on its own (an implicit finish counted as a pass, whatever the text listed).
            said = result.summary.split(LAST_WORD_MARK, 1)[-1] if result.reason == "max_steps" else result.summary
            verdict = read_verdict(said)
            if verdict is not None:
                return (*verdict, agent.resolved.model.name)
            return None, f"the review did not finish ({result.reason}): {result.summary.strip()[:300]}", \
                agent.resolved.model.name
        if result.reason != "finished":
            return None, f"the review did not finish ({result.reason}): {result.summary.strip()[:300]}", \
                agent.resolved.model.name
        return result.success, result.summary.strip(), agent.resolved.model.name
    finally:
        agent.close()
