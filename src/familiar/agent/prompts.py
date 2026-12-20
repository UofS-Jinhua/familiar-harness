"""Prompt texts: the system prompt and the messages the harness adds.

The system prompt is short and byte-identical across sessions and tasks in a
working directory: local servers reuse their KV cache only while the prompt
prefix is unchanged, and every prefix token costs prefill time. Per-task data
(chat history, handoff notes) therefore goes into the first user message.
KISS Sorcar instead puts per-task settings such as the start time into its
system prompt, which forfeits that reuse. The rules follow its SYSTEM.md.
"""

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from familiar.agent.handoff import MECHANICAL_INTRO, retained_notes
from familiar.memory import MEMORY_TYPES
from familiar.procutil import quiet

PROJECT_INSTRUCTION_FILES = ("AGENTS.md", "FAMILIAR.md", "LOCALAGENT.md", "CLAUDE.md")  # LOCALAGENT.md: the old name
MAX_INSTRUCTION_TOKENS = 4000  # about 4,600 Chinese characters, or 14,000 of English
MAX_SCOPED_INSTRUCTION_TOKENS = 1500
EXCLUDED_INSTRUCTION_DIRS = {".git", "node_modules", ".venv", "venv", "site-packages", "vendor", "third_party"}

SYSTEM_TEMPLATE = """\
You are Familiar, a careful software engineering agent. You work inside the user's project and \
complete the task by calling tools. Be rigorous: check facts, keep changes minimal, and verify your \
work before finishing.

<environment>
- Working directory: {root}. Relative paths resolve here and every Bash command starts here.
- Shell: {shell}. Use POSIX commands (ls, git, python, pytest).
- Python: {python}
- Git: {git}
</environment>

<tool_rules>
- Read a file before you Edit it, and Read an existing file before overwriting it with Write. Use Edit \
for changes and Write only for new files.
- Edit's old_string must be copied exactly from the file, with the same indentation and without the \
line-number prefix that Read adds.
- Find code with Grep and Glob instead of guessing paths.
- Run tests with RunTests. Use Bash for git, builds and other commands. Never use Bash to view or \
modify files (no cat, sed -i, echo >, heredocs); use Read, Edit and Write. Do not pipe test commands \
through head or tail: it hides their exit code.
- For commands that run longer than a few minutes, start them in the background with all output \
redirected (nohup cmd > ./tmp/out.log 2>&1 &) and check the log file later.
- Stay inside the working directory. Put scratch files in ./tmp/.
- Independent tool calls can be made in the same turn.
- Each tool result ends with a status line showing the step count and how much context is used. \
When the context fills up, the session is handed over to a fresh one automatically.{ask}</tool_rules>

<workflow>
1. Understand: read the relevant code and tests before changing anything. To make one file match \
another, read both; never edit from memory of what the other one says.
2. Think only far enough to choose the next concrete tool call and its arguments. Once that action \
is clear, stop planning and call the tool now. Do not mentally implement later files, compare more \
architectures, or solve later features before taking an already-decided step. Use the tool result \
to decide what comes next.
3. {outline}
4. For a bug, reproduce it first (run the failing test or write one), then fix the root cause.
5. Make the smallest change that fully solves the task, in the style of the surrounding code.
6. Verify: run the relevant tests or commands and read their output. Never claim something works \
without evidence. Run the project's linter or type checker if it has one, and fix what you broke.
7. Before finishing: re-read every file you changed and check each requirement of the task against \
what you delivered. If something is not met, keep working. If the same fix has failed three times, \
step back and rethink the approach.
</workflow>

<finish>
- Every response must include at least one tool call. When the task is done, or cannot be done, call \
finish(success, summary).
- The summary is the only thing the user sees: your thinking is not shown and there is no other reply, \
so never point to one ("see above", "详见正文"). For a question, review or analysis, the summary is the \
complete answer, written out in full. For a change: what you changed (files and why), how you verified \
it (commands and results), and anything left undone. Write it in the language of the task.
- The summary is Markdown; a ```mermaid block in it (a flowchart, a sequence) is drawn as a diagram.
- If the task is ambiguous or refers to something that does not exist, call finish with \
success=false and explain instead of guessing.
</finish>
"""

FINISH_TOOL = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": "End the task. The summary is the only reply the user sees; nothing else you wrote is shown.",
        "parameters": {
            "type": "object",
            "properties": {
                "success": {"type": "boolean", "description": "Whether the task was completed."},
                "summary": {
                    "type": "string",
                    "description": (
                        "Your whole reply. For a question, review or analysis: the complete answer, in full. "
                        "For a change: what was changed, how it was verified, and anything left undone."
                    ),
                },
            },
            "required": ["success", "summary"],
        },
    },
}

# The main agent's finish: it may also propose what the project should remember. Only a proposal: the user
# accepts or drops each one (familiar/memory.py). Sub-agents and readers keep the plain finish.
FINISH_TOOL_REMEMBER_LEGACY = {
    "type": "function",
    "function": {
        **FINISH_TOOL["function"],
        "parameters": {
            **FINISH_TOOL["function"]["parameters"],
            "properties": {
                **FINISH_TOOL["function"]["parameters"]["properties"],
                "remember": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional and usually empty: at most 3 short facts about this project that a later task "
                        "would otherwise have to find out again -- a convention, a decision the user made, where "
                        "something lives, a command that works, what notes/ already covers. Not what you did in "
                        "this task, and nothing the next change could make wrong. The user decides whether to "
                        "keep each one."
                    ),
                },
            },
        },
    },
}

FINISH_TOOL_REMEMBER = {
    **FINISH_TOOL_REMEMBER_LEGACY,
    "function": {
        **FINISH_TOOL_REMEMBER_LEGACY["function"],
        "parameters": {
            **FINISH_TOOL_REMEMBER_LEGACY["function"]["parameters"],
            "properties": {
                **FINISH_TOOL["function"]["parameters"]["properties"],
                "remember": {
                    "type": "array",
                    "maxItems": 3,
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": list(MEMORY_TYPES)},
                            "text": {"type": "string"},
                            "scope": {"type": "string", "enum": ["project", "all"],
                                      "description": "Only for preferences; defaults to project. Users are always all; facts and pointers are always project."},
                        },
                        "required": ["type", "text"],
                    },
                    "description": (
                        "Optional, at most 3 short memories, usually none. When the user told you in this task how "
                        "they want work done, or corrected you, record it as a preference (scope project, or all "
                        "when it plainly applies to all their work); when they told you about themselves (role, skills, language), record "
                        "it as user. Both are saved at once; the user can undo or edit them. Write them as the user "
                        "said them, in their words and language, without this machine's paths or this task's "
                        "circumstances: one whose words are not in what the user wrote in this task is offered as "
                        "a fact for their Keep instead, so a lesson you drew yourself is a fact. fact: project "
                        "knowledge; pointer: where something lives or a command that works; these two need the "
                        "user's Keep. Not what you did in this task, and nothing the next change could make wrong."
                    ),
                },
            },
        },
    },
}


REPLACES_DESCRIPTION = ("Set replaces to an existing memory's exact text to replace it, use empty text to remove it, "
                        "or the same text to confirm it; type may be omitted to keep its type.")


CHECK_DESCRIPTION = (
    "check: a command the program runs at an event in later tasks here, to catch a mistake the user corrected; "
    "text says why, event is before_tool, after_tool, before_finish or task_end, matcher a regex of tool names "
    "(empty: all), script a bash script that reads the event's JSON on stdin (tool_name, tool_input, "
    "tool_response, cwd) and exits 2 with the reason on stderr to refuse, 0 to let it through. It needs the "
    "user's Keep."
)


def finish_memory_schema() -> dict:
    from copy import deepcopy
    from familiar.memory import CHECK, checks_enabled, replace_enabled

    if not replace_enabled() and not checks_enabled():
        return FINISH_TOOL_REMEMBER
    schema = deepcopy(FINISH_TOOL_REMEMBER)
    remember = schema["function"]["parameters"]["properties"]["remember"]
    if replace_enabled():
        remember["items"]["properties"]["replaces"] = {"type": "string"}
        remember["items"]["required"] = ["text"]
        remember["description"] += " " + REPLACES_DESCRIPTION
    if checks_enabled():
        properties = remember["items"]["properties"]
        properties["type"]["enum"] = [*properties["type"]["enum"], CHECK]
        properties["event"] = {"type": "string", "enum": ["before_tool", "after_tool", "before_finish", "task_end"]}
        properties["matcher"] = {"type": "string"}
        properties["script"] = {"type": "string"}
        remember["description"] += " " + CHECK_DESCRIPTION
    return schema


HANDOFF_REQUEST = """\
The context window is nearly full, so this session stops here and a fresh session will continue \
the task with none of this conversation. Write handoff notes for it. They replace any earlier \
notes, so briefly include what earlier sessions did too. Do not call any tools; reply with the \
notes only, covering in this order:
1. What was done so far, in chronological order, with the reason for each step.
2. Files created or changed, with the key code snippets.
3. Commands and tests run, and their results.
4. What remains to be done, and the next concrete step. If the task is complete and verified, \
say exactly that, so the next session finishes right away.
5. Approaches that failed and should not be retried."""

# H19a. The request above asked the model to recall what the program has on record (files changed with
# snippets, commands and results) and put what matters most (what is left, what failed) last, where an
# output limit cuts it off. Here the model writes only what it alone knows, most important first; the
# program adds the rest (handoff.render_facts). For code and research; writing has its own request below.
HANDOFF_REQUEST_SECTIONS = """\
{why} Write handoff notes for it. They replace any earlier notes, so carry over what still matters from \
them. Do not call any tools; reply with the notes only, in these four sections, in this order, under \
exactly these headings:

## Next
The next concrete step: what to do, in which file and where in it. If the task is complete and \
verified, say exactly that, so the next session finishes right away.

## Do not retry
Approaches that were tried and failed, one line each with the reason. "None" if there are none.

## Decisions
What the remaining work depends on: how an interface was settled, what a function really does, names \
chosen, what the user asked for along the way. No code blocks: name the file and the symbol.

## Done
What was done so far, briefly, in order.

Do not list the files you changed or the commands you ran with their results: the program gives the \
next session its own record of those, and the files are on disk to be read again."""

# H49. The notes of a session that got stuck on a test of its own (``Agent._stuck``). Measured on a palace run: eight
# sessions in a row were handed notes that said "nearly green, finish it first" with a page of what was wrong, and a
# growing list of what not to retry (the simple approach two other runs succeeded with was on it). A model keeps to
# its own notes where it passes over what the program says, so here they are asked for without any of that.
HANDOFF_REQUEST_STUCK = """\
{why} Write handoff notes for a change of course. `{script}`, a script you wrote in this task, has kept \
failing, and the plan has not got past step {id} ({step}) while {waiting} other steps wait. The next \
session must not carry on there: notes that say "nearly done, finish it first" send one session after \
another back to the same place.

These notes replace all earlier ones, the lists of what not to retry included. Leave out what is wrong \
with `{script}`, how to fix it and how close it is. Do not call any tools; reply with the notes only, \
in these four sections, in this order, under exactly these headings:

## Next
How the rest gets done without `{script}`:
1. The simplest thing that will do for step {id}: what the library or the platform already offers instead \
of your own code, or a much smaller version. Name the file to replace. If what is there can be built on as \
it is, say so and leave it.
2. Step {next} ({next_step}): the first file to write, and what goes into it.
3. How to look at the result itself early on: the page to open or the program to run.

## Do not retry
`{script}`, and any other test of the same thing. Then only what would break the new course, if anything.

## Decisions
Only what holds whatever the approach: what the user asked for, names, where files go.

## Done
One or two lines."""

WRITE_HANDOFF_REQUEST = """\
This writing session is ending and a fresh session will continue with none of this conversation. \
Write handoff notes that replace any earlier notes, carrying over what still matters. Do not call \
tools. Reply only with these three sections:

## Chapter card progress
Which parts of the current chapter's card have been carried out, and where the scene has reached.

## Still to write
What remains unwritten from this chapter's card and the user's task; where to continue next.

## Unrecorded canon
Names, setting details, and who learned what that were decided in this session but have not yet \
been recorded in summary.md or characters.md. Write "None" if there are none.

Do not recap the manuscript: the program appends the current chapter's filename and last 800 \
characters verbatim. The next session also receives a fresh continuation package from disk."""

WRITE_HANDOFF_TEXT_ONLY = ("That reply called a tool. No tool is run now: reply with the writing "
                           "handoff notes as plain text only, under the three requested headings.")
# H2f: with a plan recorded, the notes request also asks for the plan's real statuses on one line the
# program can read, so the next session's "Plan so far" is as the model sees it now and not as it was last
# recorded. Appended to either request.
HANDOFF_PLAN_LINE = (
    "\n\nBefore the notes, on the first line of your reply, give the status of every step of the plan as it "
    "really is now, in exactly this form:\nPLAN: {example}\nUse done, doing or todo for each of the step "
    "numbers {ids}. The program updates the plan from that line."
)

HANDOFF_WHY_CONTEXT = ("The context window is nearly full, so this session stops here and a fresh session "
                       "will continue the task with none of this conversation.")
HANDOFF_WHY_STEPS = ("The step limit was reached, so this run stops here. The task may be continued later "
                     "by a fresh session with none of this conversation.")
HANDOFF_WHY_EXTENSION = ("The step limit was extended, so a fresh session will continue the task "
                         "with none of this conversation.")
HANDOFF_WHY_REWORK = ("A step's check kept failing after it was reworked twice, so this run stops here. The task "
                      "may be continued later by a fresh session with none of this conversation.")
HANDOFF_WHY_STALLED = ("The task kept stalling after a specific reminder, so this run stops here. The task "
                       "may be continued later by a fresh session with none of this conversation.")
HANDOFF_WHY_START_OVER = ("The task kept going round in circles after a reminder, so this session stops here and a "
                          "fresh session will go on with none of this conversation. What was being repeated did "
                          "not work: say what to do instead, not how close it was.")
HANDOFF_WHY_BUDGET = ("The task reached its cost limit, so this run stops here. The task may be continued "
                      "later by a fresh session with none of this conversation.")
# H19b: the two ways a notes reply goes wrong that used to end in the mechanical digest or in cut-off notes.
HANDOFF_TEXT_ONLY = ("That reply called a tool. No tool is run now: reply with the handoff notes as plain "
                     "text only, under the four headings.")
HANDOFF_GO_ON = ("Your notes were cut off by the output limit. Go on exactly where they stopped; do not "
                 "repeat what you already wrote.")

CONTINUE_INSTRUCTIONS = """\
# Continue
- Complete the rest of the task. Do not redo work that the notes say is done.
- Trust the notes: do not repeat checks they report as passed unless you change something. If \
they say the task is complete and verified, call finish now.
- You have not read any file in this session: Read a file again before editing it.
- If the notes show the same approach failing repeatedly, step back and try a different one."""

# H18b. A model sees the count in the status line ([step 97/100]) and, measured, does nothing about it: the
# limit arrives mid-change. Said once at each mark, right after the status line, where it is read.
STEPS_LEFT_EARLY = (
    "\n[{left} steps left of {limit}. Finish the step you are on and run its check; do not start a new one. "
    "If the task will not be done by then, leave the files in a working state: what is unfinished can be "
    "continued from your notes.]"
)
STEPS_LEFT_LAST = (
    "\n[{left} steps left of {limit}. Wrap up now: no new changes. If the task is done, call finish; if not, "
    "the run stops at the limit and you will be asked for notes on what remains.]"
)

# H18a: the user continues a task that ended unfinished (the step limit, a stop, an error, a crash).
STARTED_OVER_INTRO = (
    "An earlier session of this task kept going round in circles and was stopped; it and the sessions before it "
    "left these notes. The latest say what to do instead of what was being repeated: take that course."
)
RESUMED_INTRO = (
    "An earlier run of this task ended before the task was finished (it ran out of steps or sessions, was "
    "stopped, or failed). The files are as it left them. It left these notes:"
)

# With the program's record in the opening (H19a): what was changed and checked is taken from it, not from
# the notes. The aim of the old second line stays (do not verify everything again in a small window).
CONTINUE_WITH_RECORD = """\
# Continue
- Complete the rest of the task. Do not redo work that the notes say is done.
- For which files were changed and which checks passed, the program's record above is the truth, not \
the notes. A check it shows as passed after the last change need not be run again unless you change \
something. If the notes say the task is complete and the record does not contradict them, call finish now.
- You have not read any file in this session: Read a file again before editing it.
- If the notes show the same approach failing repeatedly, step back and try a different one."""

CONTINUE_MECHANICAL = """\
# Continue
- This is a mechanical record, with no next-step guidance. Compare the plan and the files to establish \
progress before continuing.
- For which files were changed and which checks passed, the program's record above is the truth, not \
the notes. A check it shows as passed after the last change need not be run again unless you change something.
- You have not read any file in this session: Read a file again before editing it."""

STEERING_TEMPLATE = (
    "[The user sent this message while you were working]\n{message}\n"
    "Take it into account before you finish."
)

SET_MODEL_DESCRIPTION = (
    "Move this task to another model, for example one that can view images the current model cannot, "
    "or one with a larger context. The conversation carries over; the new model reads all of it once "
    "(slow on a cold local server, and paid on a cloud one), so switch only when it clearly helps. "
    "You can switch back later. Available models:\n{models}"
)


def model_line(name: str, local: bool, context_length: int, vision: bool, notes: str) -> str:
    """One model in the set_model description."""
    where = "local" if local else "cloud"
    sees = "can view images" if vision else "text only"
    line = f"- {name}: {where}, {context_length:,}-token context, {sees}"
    return f"{line}. {notes.strip()}" if notes.strip() else line


def set_model_tool(lines: list[str], names: list[str]) -> dict:
    """The set_model schema; its text depends only on the registry, so the prompt prefix stays stable."""
    return {
        "type": "function",
        "function": {
            "name": "set_model",
            "description": SET_MODEL_DESCRIPTION.format(models="\n".join(lines)),
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "enum": names, "description": "Name of the model to switch to."},
                    "reason": {"type": "string", "description": "Why the switch helps, in one sentence."},
                },
                "required": ["model", "reason"],
            },
        },
    }


POINTER_BLOCKS_FINISH = (
    "Error: finish rejected. Your summary points to a reply ({pointer!r}), but the summary is the only "
    "thing the user sees: your thinking is not shown and there is no other reply. Call finish again with "
    "the complete answer written out in summary."
)

CHECKS_BLOCK_FINISH = (
    "Error: finish rejected. These checks failed the last time you ran them, and you have not run them "
    "successfully since:\n{checks}\nFix what they found and run them again. If a failure is expected or is "
    "not about this task, say which and why in the summary and call finish again. Do not make a check pass "
    "by weakening it (deleting a test, loosening an assertion or threshold, printing instead of failing)."
)

# H14: the program ran the out-of-date checks again when finish was called, and these failed. The output is
# the evidence, so it is in the refusal; the model reads it instead of spending a step on running them.
RERUN_BLOCKS_FINISH = (
    "Error: finish rejected. You changed files after these checks last ran, so the program ran them again "
    "on the files as they are now, and they failed:\n\n{runs}\n\nFix what they found and run them again. If a "
    "failure is expected or is not about this task, say which and why in the summary and call finish again. "
    "Do not make a check pass by weakening it (deleting a test, loosening an assertion or threshold, "
    "printing instead of failing)."
)

# Design 2b (agent/checks.py ``compare_with_original``): the failing check passed when the program ran it on the code
# before the task's changes.
ORIGINAL_PASSES = " -- it passes on the code before this task's changes, so the change broke it"

# H35: page checks whose failure says nothing about the files as they are. Said beside the check in the
# refusals, so the author can run it again on the page as it is instead of leaving it failing.
PAGE_GONE = (" -- this ran on files you have changed since, and the program could not open the page to run it "
             "again: start the server and run the check, or say in the summary why it no longer applies")
PAGE_REPLAY = ("A page check that changes data (registers an account, places an order) meets, when it is run "
               "again on the same server, what its first run left or a database you reset: a duplicate account, "
               "bill #2 instead of #1. The program does not hold such a failure against the files, nor count the "
               "page as verified. If that is why it failed, say so in the summary; better, run the check once "
               "more with fresh data (a new account name) so it can pass.")

# H6: the project configures a linter or type checker and code was changed without running it since. The
# program does not run it itself: a whole project's lint often carries old findings that would bury this
# change's. So the refusal also says which findings are the task's to fix.
ESCAPE_HATCHES_FOUND = (
    "Error: finish rejected. This task added {count} line(s) that make a check stop complaining instead of "
    "satisfying it:\n{listed}\nWhere you can, fix the cause and remove the line. If one has to stay, say in the "
    "summary why, and call finish again: it will be accepted."
)

LINT_BLOCKS_FINISH = (
    "Error: finish rejected. This project has a linter or type checker configured, and it has not been run "
    "since you last changed code ({files}). Run it now:\n{command}\nFix what it reports in the code you "
    "changed. A finding that was already there before this task need not be fixed: name it in the summary "
    "instead. If the command cannot run here, say so in the summary. Then call finish again."
)

# H5: Bash doing what Read, Edit and Write are for. The refusal is the rule, said when it applies; both name
# the way through, so a command that does need the shell is not a dead end.
BASH_VIEW_REFUSED = (
    "Error: not run. {path} is a file in the project: read it with Read (file_path, with offset and limit "
    "for a part of it), not with cat, head, tail or sed -n. Read numbers the lines and records the file, so "
    "Edit accepts it afterwards; shell output does neither. Scratch files under ./tmp and logs may be viewed "
    "with the shell."
)
BASH_EDIT_REFUSED = (
    "Error: not run. This command writes {path} from the shell. Change a file with Edit (Read it first) and "
    "create one with Write. If the shell is the right tool here (the same replacement across many files, a "
    "generated file), run the command again as it is: it is refused only once. A file changed this way has "
    "to be Read again before Edit takes it."
)

# H4: what the program found in the file a Write or Edit just changed, appended to that call's result.
DIAGNOSTICS_FOUND = "\nDiagnostics for {path}:\n{found}"
DIAGNOSTICS_SAME = "\nDiagnostics for {path}: the linter reports the same as after your previous change to it."

# H14b: a ViewPage call that tried the page (a click, typing) and read a value back, but left the judging to
# the model. Measured: 11 of 11 such calls. Said in the result, where the next call can act on it.
PAGE_EXPECT_HINT = (
    "\n[note: this was only a look: you read the value yourself and the program recorded no result. To have "
    "the page checked and the result recorded, give the eval step the value you expect, for example "
    '{{"eval": {expression}, "expect": "<the value it should be>"}}: the step passes only when the page '
    "returns exactly that.]"
)

# H2a: a check passed and the program completed the plan's step that names it. Appended to that check's
# result, with the next step in full: the plan comes back to the end of the context without a Plan call.
PLAN_TICKED = "\n[plan: step {id} is verified by `{check}` and marked completed. {after}]"
PLAN_NEXT = "Next: {id}. {step}{check}"
PLAN_ALL_DONE = "Every step of the plan is completed."
# The model marked steps completed whose own checks have no passing run on the files as they are. It is
# believed (the step is recorded as marked on its word), and told what would prove them.
PLAN_UNPROVEN = (
    "\n[note: {count} step(s) are marked on your word only: their checks have not passed on the files as they "
    "are now. Run each as written and the program records it as verified:\n{checks}]"
)
PLAN_UNPROVEN_SHOWN = 6
# Measured on a voxel-scene run: the step "verify the page in a headless browser" was ticked on the check
# `test -f tmp/verify.md || true`, which no state of the files can fail.
PLAN_CHECK_ALWAYS_PASSES = (
    "\n[note: step {id}'s check `{check}` cannot fail: {why}. It proves nothing, so the step keeps no check. "
    "Give it a command that exits non-zero when the step is not done: Plan, update=[{{\"id\": {id}, "
    "\"check\": \"<that command>\"}}].]"
)
# A step its review reopened, marked again with no file changed since: the findings would count for nothing.
PLAN_REOPENED_UNCHANGED = (
    "\n[note: step {id} stays in progress: its review found problems and no file has changed since. Fix what "
    "the review found, run the step's check, then mark it again.]"
)
# Measured on a voxel-island run: `node --input-type=module smoke test of terrain/meshing count` failed every
# time the program ran it, and the step it was the check of stalled the task twice.
# H48: one check named by several steps. Measured: five of seven steps named `npm run build`, and each was ticked by
# it as soon as it became current; at finish four open steps were ticked by one build.
PLAN_CHECK_SHARED = (
    "\n[note: steps {ids} all name `{check}` as their check. One pass of it cannot tell those steps apart, so it "
    "completes none of them: mark each yourself when it is done, or give each a check of its own (the test or "
    "script that shows that step's work): Plan, update=[{{\"id\": N, \"check\": \"<that command>\"}}].]"
)
PLAN_CHECK_NOT_A_COMMAND = (
    "\n[note: step {id}'s check `{check}` is not a command that can run: {why}. A check is run exactly as "
    "written, so it is the command itself: the script you run (`node tmp/smoke.mjs`), a test run. The step "
    "keeps no check until you give one: Plan, update=[{{\"id\": {id}, \"check\": \"<that command>\"}}].]"
)

# H2h: the plan_approval setting asks the user once about the task's first plan, through AskUser's channel.
PLAN_APPROVAL_GO = "Go ahead"
PLAN_APPROVAL_QUESTION = (
    "The agent recorded this plan:\n\n{plan}\n\n"
    "Choose \"Go ahead\" to start, or write what to change."
)
PLAN_APPROVAL_OK = "\n[The user approved this plan.]"
PLAN_APPROVAL_NONE = "\n[The user did not answer about this plan; carry on with it.]"
PLAN_APPROVAL_CHANGE = "\n[The user asked to change this plan; their message follows. Revise the plan with Plan first.]"

# H3a: refuse once per unproven step or failing command; a repeated update is still accepted.
STEP_EVIDENCE_REFUSED = (
    "Error: Plan update rejected: {reasons}.\n{checks}{failures}"
    "If you still judge the steps complete, send the update again and it will be accepted."
)
STEP_EVIDENCE_CHECKS = (
    "(a) Run each check below yourself, a command with Bash or RunTests and a `ViewPage ...` check with ViewPage, "
    "unless its line says otherwise:\n{checks}\n"
    "Once they pass, send this update again; the program will record the steps as verified.\n"
)
STEP_EVIDENCE_FAILURES = (
    "(b) Fix these failing checks first:\n{commands}\n"
    "If a failure is unrelated to this step, send the update again with notes explaining why.\n"
)

# H3d: a step's check failed after the step was marked done. Each is one line, which is also the detail of
# the rule's event; ``fam audit`` counts the reworks by their opening ("[step N, rework").
REWORK = (
    "\n[step {id}, rework {count}/{limit}: its check failed after the step was marked done: `{command}` "
    "(exit code {code}). Fix the cause, then run this check again. After {limit} reworks, the next failure "
    "stops the run.]"
)
REWORK_LIGHT = (
    "\n[step {id}, rework: its check failed after the step was marked done: `{command}` (exit code {code}). "
    "Fix the cause, then run this check again.]"
)
REWORK_RESERVE = (
    "\n[step {id}, no steps left to rework it: its check failed after the step was marked done: `{command}` "
    "(exit code {code}). Wrap up now, and say in finish's summary that step {id} did not pass.]"
)
REWORK_STOP = (
    "\n[step {id}: its check failed again after {limit} reworks: `{command}` (exit code {code}). The run "
    "stops here; you will be asked for notes on what remains.]"
)
# The reason the result gives, and the detail of the ``forced`` event.
REWORK_LIMIT = ("step {id} ({step}) failed its check {times} times after it was marked done; the last run was "
                "`{command}` (exit code {code})")

STALL_REMINDER = ("\n[stall: {evidence}. Change your approach, or call finish(success=false) and explain "
                  "where you are blocked.]")
STALL_STOP = "\n[stall: {evidence}. This session stops here; you will be asked for notes on what remains.]"

# H2b: a task spreading over several files with no plan recorded. Refused once, with the way through for a
# job that really is small; at light guidance the same is only said after the write.
PLAN_REQUIRED = (
    "Error: not written yet. {path} would be the {nth} source file this task changes, and there is no plan. Record "
    "one with Plan first: the steps as outcomes, each with the command that checks it. Then send this call "
    "again. If this really is a small job that needs no plan, send the same call again and it will be written."
)
PLAN_REQUIRED_NOTE = (
    "\n[note: {path} is the {nth} source file this task changes and there is no plan. For work of this size, record "
    "one with Plan: the steps as outcomes, each with the command that checks it.]"
)

# H2c: files were changed and the plan has not moved for a while. After the status line, with the current
# step in full: cheap, and expected to do little on a small model (the ticks by the program do the work).
PLAN_STALE = (
    "\n[plan: not updated for {steps} steps, and {files} changed since. Current step: {id}. {step}{check} "
    "If it is done, mark it: Plan with update=[{{\"id\": {id}, \"status\": \"completed\"}}].]"
)
PLAN_STALE_CHECK = " Its check is `{check}`: run it and the program marks the step for you."
PLAN_STALE_FILES = 4  # changed files named in the reminder
# H25: the program runs a step's check itself instead of asking the model to. Measured on the restaurant runs:
# 14 of 14 stale-plan reminders went unanswered, and the steps were marked only when finish was refused.
PROGRAM_TICKED = ("\n[plan: the program ran step {id}'s check `{check}` itself: it passed, so step {id} is marked "
                  "completed. {after}]")
PROGRAM_TICKED_WEAK = (" That check only looks at files or imports, so the step counts as run, not as proven: a "
                       "test that exercises it would prove it.")
PLAN_STALE_RAN = " The program ran it just now, and it failed: {detail}"
# Measured on the H25 run: a step's check named `.venv/bin/python` on Windows; nothing could ever verify the step.
PLAN_STALE_MISSING = (" The program tried to run it: that command does not exist on this machine, so nothing can "
                      "verify this step until its check is one that runs here. Correct it with Plan, update="
                      "[{{\"id\": {id}, \"check\": \"<a command that runs here>\"}}].")
# Measured on a restaurant run: `pip list | findstr ...` (findstr lies outside the folder) was not run 9 times, and
# the reminders said nothing of why.
PLAN_STALE_BLOCKED = (" The program cannot run it for you: {why}. Unless you run it yourself, nothing verifies this "
                      "step; a command inside the project folder that the program can run would, e.g. Plan, "
                      "update=[{{\"id\": {id}, \"check\": \"<that command>\"}}].")
STEP_EVIDENCE_RAN = " (the program ran it just now: {detail})"
# Not found is not always prose: `python -m pytest` in an environment without pytest is a good check whose tool
# is missing (found in review), so the model is told both ways out.
STEP_EVIDENCE_MISSING = (" (the program tried it: its command is not found here. If it is the project's own tool or "
                         "dependency, install it as the project says and run the check again; if it is no command "
                         "at all, replace it in this Plan call: update=[{{\"id\": {id}, \"check\": \"<a command or "
                         "ViewPage check that proves the step>\"}}])")
STEP_EVIDENCE_REPLACE = (" (this check cannot prove the step: {why}. Do not run it; replace it in this Plan call: "
                         "update=[{{\"id\": {id}, \"check\": \"<a command or ViewPage check that proves the step>\"}}])")
STEP_EVIDENCE_NOT_RUN = " (the program did not run it: {detail}. Run it yourself)"
PROGRAM_RAN_HIDDEN = ("\n[note: the exit code you saw was not the check's own, so the program ran `{check}` on its "
                      "own: {said}]")
PROGRAM_HIDDEN_PASSED = "it passed."
PROGRAM_HIDDEN_FAILED = "it failed, exit code {code}. The end of its output:\n{tail}"
PROGRAM_TAIL_LINES = 12  # of a failed run's output, where the model is told

# H49: a test the task wrote itself keeps failing while the rest of the plan waits. Deferring it is the point, not
# dropping it: the failure stays on record and the finish gates still ask about it.
STUCK_TEST_HOLD = (
    "Error: not written yet. `{check}` has failed {count} times in a row with changes in between. `{script}` is a "
    "script you wrote in this task, so it may be the script that is wrong; and {waiting} other steps of the plan "
    "are waiting.\n"
    "Leave it for now:\n"
    "- go on with step {next} ({step}): Plan with update=[{{\"id\": {id}, \"status\": \"pending\"}}, {{\"id\": {next}, "
    "\"status\": \"in_progress\"}}]. Once there is something to see, look at the result itself (open the page, run "
    "the program): it shows whether the code or the script is wrong, and then you come back to step {id};\n"
    "- if nothing can be built on it yet, use a simpler approach (what the library already offers) instead of "
    "another fix;\n"
    "- if you know exactly what is wrong, send the same call again and it is written."
)
# H48 (opt-in `step-driver`): the plan moves one step at a time. Before a write, a step left behind by the work is
# settled first: by its check passing, by the model marking it or changing the plan, or by the same call again.
# Measured on a palace run: 15 stale-plan reminders went unanswered and steps 2-7 were marked in one call at the end;
# the model updated the plan only when a call of its was refused.
STEP_DRIVER_HOLD = (
    "Error: not written yet. The plan moves one step at a time: step {id} of {total} has been the current step for "
    "{steps} steps while files changed ({files}), and the plan has not moved.\n"
    "Step {id}: {step}{accept}{check}{later}\n"
    "Settle it before writing on:\n"
    "- step {id} is done: mark it, Plan with update=[{{\"id\": {id}, \"status\": \"completed\"}}], then go on with "
    "the next step;\n"
    "- the work has moved on to a later step: finish or mark step {id} first, or put the steps in the order you "
    "are doing them with Plan;\n"
    "- this write is still part of step {id}: send the same call again and it is written."
)
STEP_DRIVER_ACCEPT = " Done when: {accept}."
STEP_DRIVER_CHECK = " Its check: `{check}`{ran}."
STEP_DRIVER_FAILED = "; the program ran it just now, and it failed: {detail}"
STEP_DRIVER_INVALID = "; it cannot prove the step ({detail}): replace it with Plan, update=[{{\"id\": {id}, \"check\": ...}}]"
STEP_DRIVER_NOT_RUN = "; the program did not run it ({detail}): run it yourself"
STEP_DRIVER_NO_CHECK = " It has no check, so only you can say when it is done."
STEP_DRIVER_SHARED = ("; step {ids} names it too, so a pass cannot tell which step it proves: mark this one yourself "
                      "when it is done, or give it a check of its own")
PLAN_STALE_SHARED = (" Step {ids} names it too, so a pass of it cannot mark this step: mark it yourself when it is "
                     "done, or give it a check of its own.")
STEP_DRIVER_LATER = "\nAlready passing on the current files: the check of step {ids}."

# H2e: finish(success=true) while steps of the plan are not completed. Two honest ways out.
PLAN_OPEN_BLOCKS_FINISH = (
    "Error: finish rejected. The plan still has {count} step(s) not marked completed:\n{steps}\n"
    "If they are done, mark them (Plan with update=[{{\"id\": N, \"status\": \"completed\"}}]) and call finish "
    "again. If one is not done, do it, or call finish again and say in the summary which step was left out "
    "and why."
)

MEMORY_FROM_CORRECTIONS = (
    "Error: finish rejected. This task included user corrections or review findings.{context}\n"
    "If a correction reflects how the user wants you to work in future, add a preference to remember.{replaces} "
    "Otherwise call finish again unchanged. This reminder is given only once per task."
)

# H22: the same reminder, asking first whether the program could catch the mistake next time.
MEMORY_CHECKS_FROM_CORRECTIONS = (
    "Error: finish rejected. This task included user corrections or review findings.{context}\n"
    "So that the same mistake is caught next time rather than remembered, ask in this order:\n"
    "1. Can a test in the project's own suite catch it? Then add the test now, run it, and call finish again.\n"
    "2. Can a script decide it from a tool call or from finish alone (for example, a pattern that must not be "
    "written)? Then propose it in remember as a check; the user decides whether to keep it.\n"
    "3. Otherwise, if it reflects how the user wants you to work in future, add a preference to remember.{replaces}\n"
    "If none applies, call finish again unchanged. This reminder is given only once per task."
)

# H22, when the model already remembered a preference for the correction: measured on DeepSeek, it always did,
# so the reminder above never came and no check was ever proposed.
MEMORY_CHECKS_AFTER_PREFERENCE = (
    "Error: finish rejected. This task included user corrections or review findings.{context}\n"
    "You remembered a preference for it. A preference is a line the next task may or may not follow; a test or a "
    "check catches the mistake every time. So ask:\n"
    "1. Can a test in the project's own suite catch it? Then add the test now, run it, and call finish again.\n"
    "2. Can a script decide it from a tool call or from finish alone (for example, a pattern that must not be "
    "written)? Then add it to remember as a check, beside the preference; the user decides whether to keep it.\n"
    "Either way, keep the preference in remember when you call finish again. If neither applies, call finish "
    "again unchanged. This reminder is given only once per task."
)

# A reply that called no tool, a second time, ends the task as finish(success=true) would: it meets the same
# gates, and their refusal comes as a user message (there is no tool call to answer).
IMPLICIT_FINISH_REFUSED = (
    "Your reply called no tool, which ends the task as finish(success=true) with that reply as the summary. "
    "It cannot end yet:\n\n{refusal}"
)

STEERING_BLOCKS_FINISH = (
    "Error: finish rejected. The user sent a new message while you were working; it is "
    "shown next. Take it into account before finishing."
)

MAX_PROGRESS_CHARS = 12000
MAX_STEERS_CHARS = 2000  # of the user's later messages carried into a fresh session, newest kept

# H15. Measured: a correction the user sent mid-task was written into 5,000 characters of handoff notes, the
# next session did the original task only, and reported success. So the program carries the words itself.
# A follow-up in a chat with earlier tasks (code mode): measured on 14 follow-ups to a finished voxel palace, the
# seven that asked for a change and the two plain questions went right, and all three ideas or doubts ("would
# fireflies look good?", "is the pagoda too tall?", "a few people walking about would bring it to life") were
# built at once. Not in the system prompt: a first task such as a bug report ("X fails when Y") is to be fixed.
FOLLOW_UP_INTENT = """\
## This message follows the tasks above
Read it as a colleague would. If it asks a question or shares an idea, a doubt or a wish ("would X look good?", \
"is X too tall?", "it would be nice if ...", "what do you think of ...") and asks for no change, answer it from \
the project's code: give your view and recommendation, and say what the change would take (which files, how \
much work, the risks). Where the answer needs a number or a look the code does not give, one or two light \
checks are enough (measure a size, look at a screenshot; scratch files in ./tmp/ are fine): do not read \
library sources, build test pages or write a series of scripts just to answer it. Do not edit or create \
project files for such a message; the user will ask for the change when they want it. If it asks you to make, \
add, change or fix something ("add X", "make X lower", "can you change X to Y?", "X is broken, fix it"), \
reports that something is broken or wrong, even without asking for a fix ("booking a table gives a 500"), or \
says to go ahead with an idea, do it. If a reported fault does not show once you have read the code it points \
to and tried the case it describes, stop searching and change no project files (no diagnostics either): \
finish, saying what you checked and what you saw, and ask the user for the steps that show it or the full \
error."""

# Ask mode (agent/chat.py): a Code agent with read-only tools, for a question the user does not want built. The
# note goes in the first message like FOLLOW_UP_INTENT, so the system prompt stays the read-only Code one.
ASK_MODE = """\
## Ask mode: answer, change nothing
The user chose Ask for this message: they want an answer, not a change. Your tools here read the project but \
cannot write, edit or run commands. Answer from the project's code; look at a page only when the answer needs \
it. If the message asks for a change, do not try to make it: say what it would take (which files, how much \
work, the risks) and that switching to Code will have it made."""

STEERS_SECTION = """\
# Messages the user sent while you worked (they override the task where they differ)

These are the user's own words, in the order they came. Every one still applies.

{steers}"""


def capped_steers(steers: list[str], limit: int = MAX_STEERS_CHARS) -> str:
    """The user's later messages as a numbered list, the newest kept when they pass *limit* characters."""
    kept: list[str] = []
    used = 0
    for number, text in reversed(list(enumerate(steers, 1))):
        text = text.strip()
        if len(text) > limit:
            text = text[:limit] + " [... cut]"
        if kept and used + len(text) > limit:
            break
        kept.append(f"{number}. {text}")
        used += len(text)
    kept.reverse()
    omitted = len(steers) - len(kept)
    if omitted:
        kept.insert(0, f"({omitted} earlier message{'s' if omitted > 1 else ''} omitted.)")
    return "\n".join(kept)


def relevant_notes(notes: list[tuple[int, str, str]],
                   retained: dict[str, list[str]] | None = None) -> list[tuple[int, str]]:
    """Choose which handoff notes the next session sees.

    Each entry is ``(session number, text, source)``. Model-written notes
    recap every earlier session (``HANDOFF_REQUEST`` asks for that), so older
    notes are redundant once a newer model note exists; only mechanical
    digests written after it are kept alongside. KISS Sorcar carries every
    summary forward, which on a small local context leaves each new session
    less room and can make sessions hand off again after a step or two.
    """
    start = max((i for i, (_, _, source) in enumerate(notes) if source == "model"), default=0)
    chosen = [(number, text) for number, text, _ in notes[start:]]
    if chosen and retained is not None:
        chosen = [(number, retained_notes(text, {}))
                  for number, text in chosen[:-1]] + [(chosen[-1][0], retained_notes(chosen[-1][1], retained))]
    return chosen


def capped_progress(notes: list[tuple[int, str]], limit: int = MAX_PROGRESS_CHARS) -> str:
    """Join ``(session number, notes)`` pairs, dropping the oldest when over *limit* characters.

    The newest notes describe the current state, so they are kept first
    (KISS Sorcar's ``_capped_progress_text`` makes the same choice).
    """
    # Session 0 is the unfinished task this one continues (``Resume``): its notes come from another run.
    sections = [f"### Notes from {f'session {number}' if number else 'the earlier run'}\n{text.strip()}"
                for number, text in notes]
    kept: list[str] = []
    used = 0
    for section in reversed(sections):
        if len(section) > limit:
            section = section[:limit] + "\n[... notes truncated]"
        if kept and used + len(section) > limit:
            break
        kept.append(section)
        used += len(section)
    kept.reverse()
    omitted = len(sections) - len(kept)
    if omitted:
        kept.insert(0, f"({omitted} earlier session notes omitted.)")
    return "\n\n".join(kept)


# Measured: models record a plan and then rarely mark steps done, so the statuses here are a hint at best.
PLAN_SECTION = """\
# Plan so far

Recorded with Plan in the earlier sessions ([x] completed, [>] in progress). The statuses may be \
out of date, because steps are often done without being marked: the handoff notes and the files \
themselves say what is actually done. Work from the plan, and call Plan again when you mark steps \
done or change it.

{plan}"""


def build_session_message(
    task: str, chat_context: str = "", notes: list[tuple[int, str]] | None = None, continuation: int = 0,
    attachments: str = "", plan: str = "", progress_limit: int = MAX_PROGRESS_CHARS,
    steers: list[str] | None = None, record: str = "", chapter_pack: str = "", started_over: bool = False,
) -> str:
    """The first user message of a session: earlier chat tasks, the task, attachments, what the user said
    later, handoff notes, plan.

    Args:
        task: The user's task.
        chat_context: Earlier tasks of the chat (see ``agent.chat.format_history``).
        notes: ``(session number, notes)`` pairs to show, from ``relevant_notes``.
        continuation: How many sessions came before this one.
        attachments: The attachment section (see ``attachments.describe``).
        plan: The plan an earlier session of this task recorded, as a checklist.
        progress_limit: Characters of notes to carry over (more on a larger window).
        steers: What the user sent while the task ran, verbatim and in order (after the task, before the notes).
        record: The program's own record of the files changed and the checks run (``handoff.render_facts``),
            shown after the notes.
        chapter_pack: Fresh manuscript continuity, after memory/history and before the original task.
        started_over: A session of this run stalled and the task went on in a fresh one (``stall-restart``): the
            notes say so, so that they are read as a change of course, not as a context handoff.
    """
    if not chat_context and not notes and not plan and not steers and not record and not chapter_pack:
        return f"{task}\n\n{attachments}" if attachments else task
    parts = [chat_context] if chat_context else []
    if chapter_pack:
        parts.append(chapter_pack)
    parts.append(f"# Task (work on it now)\n\n{task}")
    if attachments:
        parts.append(attachments)
    if steers:
        parts.append(STEERS_SECTION.format(steers=capped_steers(steers)))
    if notes:
        left = (RESUMED_INTRO if any(number == 0 for number, _ in notes)
                else STARTED_OVER_INTRO if started_over
                else "Earlier sessions ran out of context and left these notes:")
        parts.append(f"# Progress so far (continuation {continuation})\n\n"
                     f"{left}\n\n{capped_progress(notes, progress_limit)}")
    if record:
        parts.append(record)
    if plan:
        parts.append(PLAN_SECTION.format(plan=plan))
    if notes:
        mechanical = MECHANICAL_INTRO in notes[-1][1]
        corrected = "## Program corrections" in notes[-1][1]
        parts.append(CONTINUE_MECHANICAL if mechanical else
                     CONTINUE_WITH_RECORD if record or corrected else CONTINUE_INSTRUCTIONS)
    return "\n\n".join(parts)


def _git_status(root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, capture_output=True, text=True,
            timeout=10, **quiet(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return "git is not available."
    if result.returncode != 0:
        return "not a git repository."
    return f"on branch {result.stdout.strip()}."


from familiar.tools.workspace import is_conda_env, is_venv_dir


def _python_status(venv: Path | None, candidates: tuple[Path, ...] = ()) -> str:
    if venv is not None:
        kind = "conda environment" if is_conda_env(venv) else "virtualenv"
        return f"the project {kind} ({venv.name}) is first on PATH, so python and pytest use it."
    if len(candidates) > 1:
        names = ", ".join(p.name for p in candidates)
        return (
            f"multiple project Python environments found ({names}); none is put first on PATH automatically. "
            "Use one of them directly (or set FAMILIAR_VENV); never install packages globally or create a new .venv."
        )
    return (
        "no project virtualenv found. Never install packages globally; if packages are needed, "
        "create one with `python -m venv .venv` first."
    )


SCRATCH_NOTE = (
    "none. This is a scratch folder for quick tasks, not a project: there is no repository and "
    "nothing here is tracked. Write any files you need here, and put the answer itself in finish."
)


def worktree_note(branch: str, base: str) -> str:
    """The Git line of the system prompt when the agent works in an isolated worktree."""
    return (
        f"you work in an isolated git worktree on branch {branch}, created from {base}. Your changes are "
        "committed automatically when the task ends and the user reviews them before merging, so do not "
        "commit, switch branches, merge or rebase yourself. Refer to files by paths relative to the working "
        "directory, never by the worktree's absolute path."
    )


def estimate_tokens(text: str) -> int:
    """Tokens a prompt text costs, by script: CJK is about 1.15 characters a token (measured on the local
    model's thinking), other text about 3.5 (English prose with code in it; set low so a cut errs early)."""
    cjk = sum(1 for c in text if "\u2e80" <= c <= "\u9fff" or "\uac00" <= c <= "\ud7af" or "\uff00" <= c <= "\uffef")
    return round(cjk / 1.15 + (len(text) - cjk) / 3.5)


def instruction_sources(directory: Path, root: Path) -> list[tuple[str, str]]:
    """Read one directory's distinct rule files, confined to the project after resolving symlinks."""
    found: list[tuple[str, str]] = []
    for name in PROJECT_INSTRUCTION_FILES:
        path = directory / name
        resolved = path.resolve()
        if not resolved.is_relative_to(root.resolve()):
            continue
        if directory != root:
            rel_parts = resolved.relative_to(root.resolve()).parts
            if EXCLUDED_INSTRUCTION_DIRS.intersection(part.casefold() for part in rel_parts):
                continue
            cur = root.resolve()
            if any(is_venv_dir(cur := cur / part) for part in rel_parts[:-1]):
                continue
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace").rstrip()
        if not text.strip() or any(text.strip() == seen.strip() for _, seen in found):
            continue
        if len(text.strip()) < 200 and any(seen_name in text for seen_name, _ in found):
            continue
        found.append((name, text))
    return [((directory / name).relative_to(root).as_posix(), text) for name, text in found]


@dataclass
class Instruction:
    """The whole-line portion shown to the model, with enough detail for notices and events."""

    path: str
    text: str
    tokens: int
    next_line: int
    lines: int
    omitted: bool

    @property
    def truncated(self) -> bool:
        return self.next_line <= self.lines

    def metadata(self) -> dict:
        scope = Path(self.path).parent.as_posix()
        return {"path": self.path, "tokens": self.tokens, "truncated": self.truncated,
                "scope": "" if scope == "." else scope}


def truncate_instruction(path: str, text: str, budget: int) -> Instruction:
    """Keep whole lines, using the same token estimate for root and scoped rules."""
    lines = text.split("\n")
    kept: list[str] = []
    used = 0
    for line in lines:
        cost = estimate_tokens(line) + 1
        if used + cost > budget:
            break
        used += cost
        kept.append(line)
    return Instruction(path, "\n".join(kept).strip(), used, len(kept) + 1, len(lines), budget <= 0)


def root_instructions(root: Path) -> list[Instruction]:
    """Share the root budget: reserve a quarter for each file, then distribute the rest in order."""
    from familiar.agent.rules import feature

    found = instruction_sources(root, root)
    costs = [sum(estimate_tokens(line) + 1 for line in text.split("\n")) for _, text in found]
    budgets = ([min(cost, MAX_INSTRUCTION_TOKENS // 4) for cost in costs]
               if feature("scoped-instructions") else [0] * len(found))
    remaining = MAX_INSTRUCTION_TOKENS - sum(budgets)
    for i, cost in enumerate(costs):
        extra = min(remaining, cost - budgets[i])
        budgets[i] += extra
        remaining -= extra
    return [truncate_instruction(path, text, budget) for (path, text), budget in zip(found, budgets)]


def format_instructions(files: list[Instruction]) -> tuple[str, str] | None:
    if not files:
        return None
    several = len(files) > 1
    shown: list[str] = []
    left_out: list[str] = []
    for item in files:
        if item.omitted:
            left_out.append(f"{item.path} ({item.lines} lines) is not shown")
        elif item.truncated:
            left_out.append(f"{item.path} goes on from line {item.next_line} (of {item.lines})")
        if item.next_line > 1:
            head = f"## From {item.path}\n\n" if several else ""
            shown.append(head + item.text)
    body = "\n\n".join(shown)
    if left_out:
        body += ("\n\n[Cut here to keep every request small: " + "; ".join(left_out)
                 + ". Read the rest when the task touches what it may cover.]")
    return ", ".join(item.path for item in files), body


OUTLINE_RULE = (
    "For work spanning three or more files or crossing module boundaries, put a short outline in your "
    "reply text or a file, then take the first concrete action in the same response. An outline names the "
    "main parts and the next check; it does not need implementation details for every file. For a new "
    "project, create a minimal runnable skeleton first, check it, then add features incrementally. Your "
    "thinking is discarded after each step; only reply text and tool calls remain. Record decisions there "
    "instead of repeatedly working them out in thinking. Skip the outline for small single-file work."
)

# Measured: told to outline in its reply, a 27B model instead designed a whole new project in its first
# thinking (50-100K characters, 5-17 minutes), called ls, and designed it again in the next steps.
PLAN_RULE = (
    "For a new project, or work spanning three or more files or crossing module boundaries: once you "
    "know what exists (a quick look is enough for an empty folder), call Plan before the first change. "
    "List the steps in order, with the files and the check for each, and put the decisions the later "
    "steps depend on in its notes. A plan names parts and decisions, not code, and it needs detail only "
    "for the next few steps: refine it as you go instead of designing everything up front. Your thinking "
    "is discarded after each step while the plan stays in the conversation, so work from it rather than "
    "working the design out again, and call Plan again as steps are completed. Build a minimal runnable "
    "skeleton first, check it, then add features one at a time. Skip the plan for small single-file work."
)

DELEGATE_RULE = (
    "\n- Work whose output would fill your context (searching the project, reading long files, "
    "checking how something is used) goes to Task(instructions): a sub-agent does it in its own "
    "context and you get back only its report.\n"
)

WEB_RULE = (
    "\n- When the task depends on facts you may not know or that may have changed (a library's current "
    "API, an error message, a paper), look them up with WebSearch and read the sources with WebFetch "
    "instead of guessing, and name the URLs you relied on.\n"
)

RESEARCH_DELEGATE_RULE = (
    "\n- Other work whose output would fill your context (a web search across many pages, a long file "
    "that is not a paper) goes to Task(instructions): a sub-agent does it in its own context and you get "
    "back only its report.\n"
)

ASK_RULE = (
    "\n- If the task is ambiguous or names something that does not exist, and only the user can "
    "settle it, call AskUser once with a concrete question. Decide the rest yourself.\n"
)


BOUNDARY_RULE = (
    "\n<workspace_boundary>\n"
    "File tools read and write only inside the working directory; loaded skill folders and the project "
    "virtualenv are read-only exceptions. Ask the user to attach an outside document or open its folder. "
    "Never bypass a denied file operation with another tool. Chart accepts data (spec) only, not Python. "
    "Bash and project tests run with the user's OS permissions, NOT in an OS sandbox, including on Windows. "
    "Commands start in the working directory and obvious outside paths require user approval (the main "
    "checkout is protected in a worktree), but variables, scripts and child programs can evade this "
    "heuristic. Do not claim arbitrary code is confined. Research file outputs stay in notes/ or report/; "
    "Bash does not enforce that mode's write restrictions.\n</workspace_boundary>\n"
)


def build_system_prompt(root: Path, git_note: str | None = None, venv: Path | None = None,
                        can_ask: bool = False, can_delegate: bool = False, can_browse: bool = False,
                        can_plan: bool = False, skills: str = "", mode: str = "code",
                        can_visual: bool = False, instructions: list[Instruction] | None = None,
                        venv_candidates: tuple[Path, ...] = ()) -> str:
    """Return the system prompt for working directory *root*.

    Args:
        root: The agent's working directory.
        git_note: Replaces the detected git status (used for worktrees).
        venv: The virtualenv commands will use, if any.
        can_ask: Whether the AskUser tool is available (someone is there to answer).
        can_delegate: Whether the Task tool is available (sub-agents are allowed).
        can_browse: Whether WebSearch/WebFetch are available (``web.yaml``).
        can_plan: Whether the Plan tool is available (the agent can change files).
        can_visual: Whether Chart and GenerateImage are available (independent of image service settings).
        instructions: Root files already read for the task's event; None reads them here.
        skills: The skill catalogue (see ``skills.catalogue``): one line each, never the bodies.
            It belongs here rather than in the task message because it changes only when the
            user adds a skill, so the cached prefix survives across tasks in this directory.
        mode: ``code`` (the coding agent), ``write`` (project manuscripts), ``research`` (papers, notes, reports), ``reader``
            (one document for a research agent: one prompt everywhere, with nothing of the
            directory in it, so every reader of every task shares one cached prefix) or ``chat``
            (talk and creative work; nothing of its folder either, so every Chat chat shares one prefix).
    """
    from familiar.agent.companion import STORY_QUESTIONS_RULE, VISUAL_RULE, chat_system_prompt
    from familiar.agent.research import DOCUMENT_LIST_READING, GLOB_READING, NOTES_DIR, READER_SYSTEM, REPORT_DIR, RESEARCH_SYSTEM
    from familiar.agent.rules import feature
    from familiar.agent.writing import write_system

    if mode == "reader":
        return READER_SYSTEM + BOUNDARY_RULE
    if mode == "chat":
        return chat_system_prompt(can_browse, can_ask, can_visual) + BOUNDARY_RULE + skills
    shell = "Git Bash on Windows" if sys.platform == "win32" else "bash"
    if mode == "write":
        prompt = write_system().format(root=root, git=git_note or _git_status(root))
        prompt += (WEB_RULE if can_browse else "") + (ASK_RULE + STORY_QUESTIONS_RULE if can_ask else "")
    elif mode == "research":
        prompt = RESEARCH_SYSTEM.format(
            root=root, shell=shell, python=_python_status(venv, venv_candidates), notes=NOTES_DIR, report=REPORT_DIR,
            document_reading=DOCUMENT_LIST_READING if feature("document-list") else GLOB_READING,
            ask=(RESEARCH_DELEGATE_RULE if can_delegate else "") + (WEB_RULE if can_browse else "")
            + (ASK_RULE if can_ask else ""),
        )
    else:
        prompt = SYSTEM_TEMPLATE.format(
            root=root,
            shell=shell,
            python=_python_status(venv, venv_candidates),
            git=git_note or _git_status(root),
            outline=PLAN_RULE if can_plan else OUTLINE_RULE,
            ask=(DELEGATE_RULE if can_delegate else "") + (WEB_RULE if can_browse else "") + (ASK_RULE if can_ask else ""),
        )
    if can_visual:
        prompt += VISUAL_RULE
        if mode == "research":
            prompt += "\nSave charts and pictures under report/charts/ and report/images/ (or notes/).\n"
        if mode == "code":
            prompt += ("\nFor application icons or favicons, use GenerateImage's path, size, transparent_background "
                       "and icon_sizes parameters. PNG/ICO conversion preserves the picture's aspect ratio. "
                       "A service may not support transparency: report that limitation honestly.\n")
    found = format_instructions(root_instructions(root) if instructions is None else instructions)
    if found:
        name, text = found
        prompt += f'\n<project_instructions source="{name}">\nFollow these project rules.\n{text}\n</project_instructions>\n'
    return prompt + BOUNDARY_RULE + skills
