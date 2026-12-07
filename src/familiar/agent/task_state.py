"""The persisted review and check state a Continue carries from the previous task."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Closure:
    """What a Continue carries of a plan's reviews and checks (``tasks.state``): who may close what is in
    docs/architecture.md. Keys are step ids."""

    dropped: dict[int, tuple[str, str]] = field(default_factory=dict)
    reopened: list[int] = field(default_factory=list)
    open_findings: dict[int, str] = field(default_factory=dict)
    unreviewed: list[int] = field(default_factory=list)
    reopen_base: dict[int, str] = field(default_factory=dict)
    review_rounds: dict[int, int] = field(default_factory=dict)


def read_closure(state: dict[str, Any]) -> Closure:
    """Read review and check state, including records written before these fields were saved."""
    return Closure(
        dropped={int(n): tuple(entry) for n, entry in state.get("dropped_checks", {}).items()},
        reopened=[int(n) for n in state.get("reopened", [])],
        open_findings={int(n): finding for n, finding in state.get("open_findings", {}).items()},
        unreviewed=[int(n) for n in state.get("unreviewed", [])],
        reopen_base={int(n): base for n, base in state.get("reopen_base", {}).items()},
        review_rounds={int(n): count for n, count in state.get("review_rounds", {}).items()},
    )


def closure_state(closure: Closure) -> dict[str, Any]:
    """Write only the populated fields in their stored form."""
    state = {
        "dropped_checks": {str(n): list(entry) for n, entry in closure.dropped.items()},
        "reopened": sorted(closure.reopened),
        "open_findings": {str(n): finding for n, finding in closure.open_findings.items()},
        "unreviewed": list(closure.unreviewed),
        "reopen_base": {str(n): base for n, base in closure.reopen_base.items()},
        "review_rounds": {str(n): count for n, count in closure.review_rounds.items()},
    }
    return {key: value for key, value in state.items() if value}
