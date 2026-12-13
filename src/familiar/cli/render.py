"""Render agent events in the terminal."""

import json
import threading
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text

PREVIEW_LINES = 6
# A task the model called done, by what the program found (agent/checks.py); "n/a" and "" keep the plain title.
# "verified" says what the program proved, no more: a requirement no check covered is not in it (found in review).
VERDICT_TITLES = {"verified": "[bold green]✔ done · recorded checks pass[/]",
                  "unverified": "[bold yellow]✔ done · not verified[/]",
                  "failing": "[bold yellow]⚠ reported done · checks failing[/]",
                  "cited": "[bold green]✔ done · citations checked[/]",
                  "citation problems": "[bold yellow]⚠ reported done · citation problems[/]",
                  "uncited": "[bold yellow]✔ done · no citations[/]"}
VERDICT_MARKS = {"verified": "recorded checks pass", "unverified": "not verified", "failing": "checks failing",
                 "cited": "citations checked", "citation problems": "citation problems", "uncited": "no citations"}


def _kilo(n: int) -> str:
    return f"{n / 1000:.1f}K" if n >= 1000 else str(n)


def describe_call(name: str, args: dict[str, Any]) -> str:
    """One-line human description of a tool call."""
    if name == "Bash":
        return f"$ {args.get('command', '')}"
    if name == "Edit":
        old = str(args.get("old_string", "")).count("\n") + 1
        new = str(args.get("new_string", "")).count("\n") + 1
        return f"{args.get('file_path', '')}  (-{old} +{new} lines)"
    if name in ("Read", "Write"):
        extra = f"  from line {args['start_line']}" if args.get("start_line", 1) not in (1, "1") else ""
        return f"{args.get('file_path', '')}{extra}"
    if name in ("Grep", "Glob"):
        where = args.get("path") or "."
        return f"{args.get('pattern', '')!r} in {where}"
    if name == "Plan":
        return ""  # the checklist follows as a plan event
    return json.dumps(args, ensure_ascii=False)[:200]


def _mode_label(e: dict[str, Any]) -> str:
    """`` · research`` for a research task, `` · auto: code`` when Auto chose; ``""`` for code the user asked for."""
    mode = e.get("mode") or "code"
    if e.get("auto_mode"):
        return f" · auto: {mode}"
    return "" if mode == "code" else f" · {mode}"


PLAN_MARKS = {"completed": ("✔", "green"), "in_progress": ("▸", "bold cyan"), "pending": ("○", "")}


class TerminalRenderer:
    """Callable event sink that prints a readable transcript."""

    def __init__(self, console: Console, show_thinking: bool = False):
        self.console = console
        self.show_thinking = show_thinking
        self._lock = threading.Lock()
        self._inline = False
        self._thinking_shown = False

    def _end_inline(self) -> None:
        if self._inline:
            self.console.print()
            self._inline = False

    def __call__(self, event: dict[str, Any]) -> None:
        with self._lock:
            handler = getattr(self, "on_" + event["type"], None)
            if handler is not None:
                handler(event)

    def on_task_record(self, e: dict[str, Any]) -> None:
        place = e.get("work_place")
        if place is None:
            return
        where = place["where"]
        if place["kind"] == "branch":
            text = f"Working on branch {where} · changes are committed to it"
        elif place["commits"] == "current-branch":
            if Path(where).is_absolute():
                text = f"Working directly in the folder {where} · changes are committed here"
            else:
                text = f"Working directly on the current branch {where} · changes are committed to it"
        else:
            text = "Working directly in the folder · nothing is committed this time"
        self._end_inline()
        self.console.print(Text(text, style="dim"))

    def on_task_start(self, e: dict[str, Any]) -> None:
        thinking = e.get("effort") or ("on" if e["thinking"] else "off")
        body = Text(e["task"])
        for attachment in e.get("attachments") or []:
            body.append(f"\n📎 {attachment['path']} ({attachment['kind']})", style="dim")
        self.console.print(Panel(
            body,
            title=f"[bold]Familiar[/] · {e['model']} @ {e['provider']} · effort {thinking}{_mode_label(e)}",
            subtitle=e["work_dir"], border_style="blue",
        ))
        if any(a["kind"] == "image" for a in e.get("attachments") or []) and not e.get("vision"):
            self.console.print(f"[yellow]  {e['model']} cannot view images; it only gets their file paths[/]")

    def on_instructions(self, e: dict[str, Any]) -> None:
        self._end_inline()
        files = ", ".join(f"{item['path']} ({item['tokens']:,} tokens"
                          + (", truncated" if item["truncated"] else "") + ")" for item in e["files"])
        text = f"Project rules: {files}" if e["at"] == "task_start" else f"Loaded project rules: {files}"
        self.console.print(Text(text, style="dim"))

    def on_model_switch(self, e: dict[str, Any]) -> None:
        self._end_inline()
        who = {"user": "you", "fallback": "the fallback"}.get(e["by"], "the agent")
        where = "local" if e["local"] else "cloud"
        reason = f": {e['reason']}" if e.get("reason") else ""
        self.console.print(f"[magenta]⇄ {who} switched from {e['previous']} to [bold]{e['model']}[/bold] "
                           f"({where}){reason}[/]")

    def on_subtask_start(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.print(Text.assemble(("⌥ sub-agent: ", "cyan"), e["headline"], (" …", "dim")))

    def on_subtask_finish(self, e: dict[str, Any]) -> None:
        self._end_inline()
        mark = "✔" if e["success"] else "✘"
        self.console.print(f"[cyan]⌥ sub-agent {mark} {e['steps']} steps · {_kilo(e['total_tokens'])} tokens[/]")
        for line in e["summary"].strip().splitlines()[:PREVIEW_LINES]:
            self.console.print(Text("  " + line, style="dim"))

    def on_review(self, e: dict[str, Any]) -> None:
        self._end_inline()
        again = e.get("round", 1) > 1
        if e.get("skipped"):
            self.console.print(Text(f"⚖ not reviewed: {e['skipped']}", style="yellow"))
        elif e["clean"]:
            self.console.print(f"[green]⚖ {e['model']} "
                               f"{'checked the fix and found no problems left' if again else 'reviewed the change and found no problems'}[/]")
        else:
            said = ("found something the fix broke; fixing it once more (not reviewed again)" if e.get("fix_again")
                    else "still found problems after the fix (reported, not fixed again)" if again
                    else "found problems; fixing them")
            self.console.print(f"[yellow]⚖ {e['model']} {said}:[/]")
            self.console.print(Text(e["findings"], style="yellow"))

    def on_checks_rerun(self, e: dict[str, Any]) -> None:
        self._end_inline()
        verdict = f"{e['failed']} failed" if e.get("failed") else "all passed"
        why = "before finishing, on the files as they are now" if e.get("at") == "finish" else "for the reviewer"
        self.console.print(f"[cyan]↻ ran the author's {e['count']} check(s) again {why}: {verdict}[/]")

    def on_remembered(self, e: dict[str, Any]) -> None:
        self._end_inline()
        for item in e["items"]:
            scope = "all projects" if item["scope"] == "all" else "this project"
            action = item.get("action", "add")
            label = {"add": "remembered", "replace": "replaced", "remove": "removed", "confirm": "confirmed"}[action]
            text = (f"{item['replaces']} → {item['text']}" if action == "replace" else
                    item["replaces"] if action in ("remove", "confirm") else item["text"])
            self.console.print(Text(f"{label} ({item['type']}, {scope}): {text}", style="cyan"))

    def on_worktree(self, e: dict[str, Any]) -> None:
        state = "new branch" if e["created"] else "restored worktree" if e["restored"] else "continuing"
        extra = " · includes your uncommitted changes" if e["carries_user_changes"] and e["created"] else ""
        self.console.print(Text.assemble(("⎇ ", "cyan"), (e["branch"], "bold cyan"),
                                         f" (from {e['base']}) · {state}{extra}", style="cyan"))

    def on_task_committed(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.print(Text.assemble(("✎ committed ", "cyan"), (e["commit"][:8], "yellow"),
                                         f" {e['subject']} on {e['branch']}"))

    def on_step_start(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self._thinking_shown = False

    def on_reasoning_delta(self, e: dict[str, Any]) -> None:
        if self.show_thinking:
            self.console.print(Text(e["text"], style="dim italic"), end="")
            self._inline = True
        elif not self._thinking_shown:
            self.console.print(Text("  thinking…", style="dim italic"), end="")
            self._thinking_shown = self._inline = True

    def on_content_delta(self, e: dict[str, Any]) -> None:
        if self._thinking_shown and not self.show_thinking:
            self._end_inline()
            self._thinking_shown = False
        self.console.print(Text(e["text"]), end="")
        self._inline = True

    def on_tool_call(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.print(Text.assemble(("▶ ", "cyan"), (e["name"], "bold cyan"), " ", describe_call(e["name"], e["args"])))

    def on_plan(self, e: dict[str, Any]) -> None:
        self._end_inline()
        for step in e["steps"]:
            mark, style = PLAN_MARKS.get(step["status"], PLAN_MARKS["pending"])
            # Who marked a completed step: the program on a passing check, or the model on its own word (H2a).
            by = {"check": " (verified by its check)", "self": " (its own word)"}.get(step.get("by", ""), "")
            if step.get("strength") == "weak":  # H25: the check only looks at files or imports
                by = " (a weak check passed: files or imports only)"
            self.console.print(Text.assemble("  ", (mark, style or "dim"), " ", (step["step"], style), (by, "dim")))
        if e.get("notes"):
            first = e["notes"].splitlines()[0]
            more = "" if first == e["notes"] else " …"
            self.console.print(Text(f"  notes: {first}{more}", style="dim"))

    def on_step_check(self, e: dict[str, Any]) -> None:
        """The program ran a check itself (H25): for a step of the plan, or one whose outcome a pipe hid."""
        self._end_inline()
        what = f"step {e['step']}'s check" if e.get("step") is not None else "a hidden check"
        said = (f"not run: {e.get('why', '')}" if not e.get("ran") else "passed" if e.get("passed")
                else f"failed (exit {e.get('exit_code')})")
        self.console.print(Text(f"  ↻ the program ran {what} `{e['command']}`: {said}", style="dim"), markup=False)

    def on_tool_output(self, e: dict[str, Any]) -> None:
        for line in e["text"].rstrip("\n").split("\n"):
            self.console.print(Text("  │ " + line, style="dim"))

    def on_tool_result(self, e: dict[str, Any]) -> None:
        lines = e["output"].split("\n")
        if not e["is_error"] and e["name"] == "Bash":
            lines = lines[-1:]  # the output already streamed; show the exit status
        elif not e["is_error"] and e["name"] == "RunTests":
            lines = lines[:1]  # the verdict line; the output already streamed
        style = "red" if e["is_error"] else "dim"
        if not e["is_error"] and e.get("source"):
            self.console.print(Text(f"  via {e['source']}", style="dim"))
        shown = lines[:PREVIEW_LINES]
        for line in shown:
            self.console.print(Text("  " + line, style=style))
        if len(lines) > len(shown):
            self.console.print(Text(f"  … {len(lines) - len(shown)} more lines", style="dim"))
        for name in e.get("files") or []:  # a chart or picture: where to open it, since a terminal cannot show it
            self.console.print(Text(f"  picture: {Path(e.get('root') or '.') / name}", style="cyan"))

    def on_usage(self, e: dict[str, Any]) -> None:
        self._end_inline()
        parts = [f"step {e['step']}", f"context {_kilo(e['context_tokens'])}/{_kilo(e['context_limit'])}"]
        if "chapters" in e:  # older events have no chapter progress
            progress = e["chapters"]
            parts.append(f"chapters {progress['written']}/{progress['total']}")
        if e.get("ttft") is not None:
            parts.append(f"first token {e['ttft']:.1f}s")
        if e.get("tokens_per_second"):
            parts.append(f"{e['tokens_per_second']:.0f} tok/s")
        if e.get("cost"):
            parts.append(f"${e['cost']:.4f}")
        if e.get("reasoning_tokens"):
            parts.append(f"thought {e['reasoning_tokens']} tok")
        self.console.print(Text("  " + " · ".join(parts), style="dim"))

    def on_handoff(self, e: dict[str, Any]) -> None:
        self._end_inline()
        if e["source"] == "digest":  # model-written notes were already streamed as content
            self.console.print(Text(e["notes"], style="magenta dim"))

    def on_continuation(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.rule(f"[magenta]session {e['session']} · fresh context, continuing from the notes above[/]")

    def on_chapter_session(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.rule(f"[magenta]chapter {e['chapter']}/{e['total']} complete · session {e['session']} · fresh chapter package[/]")

    def on_steer(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.print(Text.assemble(("✉ you: ", "bold green"), e["text"]))

    def on_retry(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.print(f"[yellow]  retry {e['attempt']} in {e['delay']}s: {e['error']}[/]")

    def on_notice(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.print(f"[yellow]  {e['text']}[/]")

    def on_prose(self, e: dict[str, Any]) -> None:
        from familiar.agent.prose_check import counts_text

        if any(e["counts"].values()):
            self._end_inline()
            revision = " after revision" if e["round"] == "revision" else ""
            self.console.print(Text(f"  prose ch{e['chapter']}{revision}: {counts_text(e['counts'])}", style="yellow"))

    def on_chapter_review(self, e: dict[str, Any]) -> None:
        self._end_inline()
        facts, prose = e["facts"]["count"], e["prose"]["count"]
        self.console.print(Text(f"  review ch{e['chapter']}: {facts} fact{'s' if facts != 1 else ''}, {prose} prose",
                                style="yellow"))

    def on_tainted(self, e: dict[str, Any]) -> None:
        self.on_notice({"text": "Web content read: commands that send data or read credentials now need your approval."})

    def on_citation_review(self, e: dict[str, Any]) -> None:
        self._end_inline()
        cost = f" · ${e['cost']:.4f}" if e["cost"] else ""
        self.console.print(Text(
            f"  citation review · {e['model']}: {e['checked']} checked, {e['unsupported']} unsupported, "
            f"{e['unclear']} unclear, {e['skipped']} skipped{cost}", style="yellow" if e["unsupported"] else "dim"))

    def on_rule(self, e: dict[str, Any]) -> None:
        self._end_inline()
        self.console.print(Text(f"  {e.get('detail') or e['rule'] + ': ' + e['action']}", style="yellow"))

    def on_stop(self, e: dict[str, Any]) -> None:
        """The stages of a stop (H17b): asked for, the work halted, the task's record written."""
        self._end_inline()
        if e["stage"] == "requested":
            self.console.print("[yellow]stopping… press Ctrl+C again to quit immediately[/]")
        elif e["stage"] == "halted":
            call = e["interrupted"]
            interrupted = f" · {call['name']} was interrupted: check its effect before going on" if call else ""
            self.console.print(Text(f"stopped{interrupted}", style="yellow"))
        else:
            again = " · continue it with: fam run --resume" if e["continuable"] else ""
            self.console.print(Text(f"saved{again}", style="yellow"))

    def on_finish(self, e: dict[str, Any]) -> None:
        self._end_inline()
        ok = e["success"]
        title = "[bold green]✔ done[/]" if ok else f"[bold red]✘ not completed ({e['reason']})[/]"
        verdict = e.get("verdict", "")
        if ok and verdict in VERDICT_TITLES:  # what the program found, beside what the model said
            title = VERDICT_TITLES[verdict]
        sessions = f" · {e['sessions']} sessions" if e.get("sessions", 1) > 1 else ""
        cost = f" · ${e['cost']:.2f}" if e.get("cost") else ""
        subtitle = f"{e['steps']} steps{sessions} · {_kilo(e['total_tokens'])} tokens{cost} · {e['elapsed']:.0f}s"
        border = "red" if not ok else "green" if verdict in ("", "verified", "cited", "n/a") else "yellow"
        self.console.print(Panel(Markdown(e["summary"]), title=title, subtitle=subtitle, border_style=border))
        if report := e.get("citations"):
            if report["web_read"] or report["web_unread"]:
                self.console.print(Text(f"Web pages read: {report['web_read']}; cited in the answer: "
                                        f"{report['web_cited']}", style="dim"))
            for heading, entries in (
                ("Citation problems", report["problems"]),
                ("Cited pages nobody read", report["unread_pages"]),
                ("Cited web pages this task did not read", report["web_unread"]),
                ("Numbers not found on the cited page (a number in a figure cannot be found; check it)",
                 report.get("numbers_unmatched", [])),
                ("Sentences the cited page does not support (checked by a reviewer)",
                 report["review"]["unsupported"] if report.get("review") is not None else []),
            ):
                if entries:
                    self.console.print(Text(heading + ":\n" + "\n".join(f"- {entry}" for entry in entries[:10]),
                                            style="yellow"))
        if e.get("failed_checks"):
            self.console.print(Text("still failing when it finished: " + " · ".join(e["failed_checks"]),
                                    style="yellow"))
        if e.get("unrepeatable_checks"):
            reasons = e.get("unrepeatable_reasons") or {}
            listed = [f"{cmd} ({reasons[cmd]})" if cmd in reasons else cmd for cmd in e["unrepeatable_checks"]]
            self.console.print(Text("checks that could not be repeated on the files as they are: "
                                    + " · ".join(listed), style="yellow"))
        if e.get("stale_checks"):
            self.console.print(Text("not run again after the last change: " + " · ".join(e["stale_checks"]),
                                    style="yellow"))
        elif ok and verdict == "unverified" and not e.get("unrepeatable_checks"):
            self.console.print(Text("no check was run on this change", style="yellow"))
        if ok and e.get("plan_open"):
            self.console.print(Text("plan steps not completed when it finished: " + " · ".join(e["plan_open"]),
                                    style="yellow"))
        if e.get("hook_failures"):
            self.console.print(Text("hooks that failed and checked nothing (fix them in hooks.yaml):\n" + "\n".join(
                f"- {entry}" for entry in e["hook_failures"][:10]), style="yellow"))
        if e.get("escape_hatches"):
            self.console.print(Text("lines added that silence a check:\n" + "\n".join(
                f"- {entry}" for entry in e["escape_hatches"][:10]), style="yellow"))
