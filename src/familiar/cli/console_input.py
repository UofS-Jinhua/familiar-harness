"""One reader for the terminal's input while a task runs.

A line typed while the agent works is sent to it as a steering message,
unless a yes/no question (command approval) is waiting, in which case the
line answers the question. A single reader avoids two threads competing for
stdin.
"""

import queue
import sys
import threading
from collections.abc import Callable

from rich.console import Console

from familiar.tools.shell import EXTEND_TIMEOUT


def interactive() -> bool:
    """Whether stdin is a terminal someone can type into.

    ``isatty()`` alone is not enough on Windows: the NUL device (``< nul``, ``< /dev/null`` from Git Bash, a
    scheduled job's stdin) is a character device and passes it. Measured: three unattended ``fam run``s sat
    on "Allow remembering ...?" until their one-hour timeout. A real console has a console mode; NUL has none.
    """
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if sys.platform != "win32":
            return True
        import ctypes
        import msvcrt

        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()),
                                                          ctypes.byref(mode)))
    except (OSError, ValueError, AttributeError):
        return False


class ConsoleInput:
    """Routes stdin lines to a pending question or to ``on_message``."""

    def __init__(self, console: Console, on_message: Callable[[str], None]):
        self.console = console
        self.on_message = on_message
        self._lock = threading.Lock()
        self._answers: queue.Queue[str] | None = None
        self._once = threading.Lock()
        self._answered: dict[str, bool] = {}  # paid web and GPU answers are cached once per run

    def start(self) -> None:
        threading.Thread(target=self._pump, name="console-input", daemon=True).start()

    def _pump(self) -> None:
        for raw in sys.stdin:
            line = raw.rstrip("\r\n")
            with self._lock:
                answers = self._answers
            if answers is not None:
                answers.put(line)
            elif line.strip():
                self.on_message(line.strip())

    def _next_line(self, prompt: str, timeout: float | None = None) -> str:
        """Print *prompt* and take the next typed line as its answer, not as steering."""
        answers: queue.Queue[str] = queue.Queue()
        with self._lock:
            self._answers = answers
        try:
            self.console.print(prompt, end="")
            return answers.get(timeout=timeout)
        finally:
            with self._lock:
                self._answers = None

    def confirm(self, command: str, reason: str, kind: str = "command") -> bool | None:
        """Ask each command, global install or extension; cache paid web, GPU and hooks consent for the run."""
        if kind == "extend":
            try:
                answer = self._next_line(f"[yellow]{command}[/] ({EXTEND_TIMEOUT}s) [y/N] ", EXTEND_TIMEOUT)
            except queue.Empty:
                return None
            return answer.strip().lower() in ("y", "yes")
        if kind in ("command", "global_install"):
            return self._next_line(f"[yellow]Allow[/] [bold]{command}[/]? It {reason}. [y/N] ").strip().lower() in ("y", "yes")
        with self._once:  # sub-agents running side by side wait for the one answer
            if kind not in self._answered:
                self._answered[kind] = (
                    self._next_line(f"[yellow]Run these project hooks?[/]\n{command}\nThe {reason}. [y/N] ")
                    .strip().lower() in ("y", "yes") if kind == "hooks" else self.confirm(command, reason))
            return self._answered[kind]

    def ask(self, question: str, options: list[str]) -> str:
        """Put the agent's question to the user and wait for their answer (AskUser)."""
        self.console.print()
        self.console.print(f"[bold cyan]The agent asks:[/] {question}")
        for index, option in enumerate(options, 1):
            self.console.print(f"  {index}. {option}")
        answer = self._next_line("[cyan]your answer:[/] ").strip()
        if options and answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1]
        return answer
