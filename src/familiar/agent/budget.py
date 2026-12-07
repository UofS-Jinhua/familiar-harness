"""A task's cost limit, shared by every agent that works on it (docs/harness-plan.md H10a).

``ChatSession`` makes one ``Budget`` per task and hands it to the main agent, its sub-agents and its
reviewers, as it does ``Workspace.background``; each agent's ``_account`` adds what its requests cost. The
task's cost is what the budget has counted. Local models are free, so only cloud requests move it.
"""

import threading
from typing import Any

DEFAULT_MAX_COST = 1.0  # USD: a fuse; a measured cloud task costs a few cents
REMIND_AT = 0.8  # from this share of the limit on, the status line shows the budget


def max_cost_setting(value: Any) -> float:
    """The user's ``max_cost`` in USD, read once where a run enters the program.

    Not set: the default. A negative number or a value that is not a number: no limit (0).
    """
    if value is None:
        return DEFAULT_MAX_COST
    try:
        cost = float(value)
    except (TypeError, ValueError):
        return 0.0
    return cost if cost > 0 else 0.0


def dollars(amount: float) -> str:
    """$1.00; an amount under a cent with four decimals ($0.0021)."""
    return f"${amount:.2f}" if amount >= 0.01 else f"${amount:.4f}"


class Budget:
    """What one task has spent, against its limit (0: no limit)."""

    def __init__(self, limit: float = 0.0):
        self.limit = limit
        self.spent = 0.0
        self._reminded = False
        self._lock = threading.Lock()  # read-only sub-agents may run at the same time

    def add(self, cost: float) -> bool:
        """Count *cost*; ``True`` the one time the spending first reaches ``REMIND_AT`` of the limit."""
        with self._lock:
            self.spent += cost
            if self._reminded or not self.near():
                return False
            self._reminded = True
            return True

    def near(self) -> bool:
        return self.limit > 0 and self.spent >= REMIND_AT * self.limit

    def reached(self) -> bool:
        return self.limit > 0 and self.spent >= self.limit
