"""Numbers over many steps: how fast each model reads and writes, how much of its prompt it takes from
cache, how often its speculative drafts are accepted, and what the cloud cost.

A step's ``usage`` event already carries all of it (agent/loop.py ``_account``); this adds them up per
model, for one project or for everything, from the events the store keeps. Rates are weighted by the
work behind them (tokens over seconds summed), not averages of per-step rates, so a 3-token step does
not count as much as a 3,000-token one.
"""

import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from familiar.store import Store


@dataclass
class ModelStats:
    model: str
    local: bool
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    generated_tokens: int = 0  # ...of the steps whose generation speed is known
    generation_seconds: float = 0.0
    prefill_tokens: float = 0.0
    prefill_seconds: float = 0.0
    cache_prompt: int = 0  # prompt tokens of the steps whose cached share is known (reported or estimated)
    cached_tokens: int = 0
    cache_estimated: bool = False
    draft_tokens: int = 0
    draft_accepted: int = 0
    cost: float = 0.0
    ttft: float = 0.0
    ttft_steps: int = 0

    def add(self, e: dict[str, Any]) -> None:
        self.steps += 1
        prompt = int(e.get("prompt_tokens") or 0)
        completion = int(e.get("completion_tokens") or 0)
        cached = min(int(e.get("cached_tokens") or 0), prompt)
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.cost += float(e.get("cost") or 0)
        ttft, elapsed = e.get("ttft"), float(e.get("elapsed") or 0)
        if ttft is not None:
            self.ttft += float(ttft)
            self.ttft_steps += 1
        if e.get("tokens_per_second") and completion:
            self.generated_tokens += completion
            self.generation_seconds += completion / float(e["tokens_per_second"])
        elif ttft is not None and completion and elapsed > ttft:
            self.generated_tokens += completion
            self.generation_seconds += elapsed - float(ttft)
        rate = e.get("prefill_tokens_per_second")
        if rate:
            fresh = prompt - cached
            self.prefill_tokens += fresh
            self.prefill_seconds += fresh / float(rate)
        # A local server's cache share is known only from events written since it was estimated, and not at a
        # session's start; an older event's 0 means "not reported", not "nothing cached".
        if e.get("cache_known", not self.local):
            self.cache_prompt += prompt
            self.cached_tokens += cached
            self.cache_estimated = self.cache_estimated or bool(e.get("cache_estimated"))
        self.draft_tokens += int(e.get("draft_tokens") or 0)
        self.draft_accepted += int(e.get("draft_accepted") or 0)

    def to_dict(self) -> dict[str, Any]:
        def ratio(a: float, b: float) -> float | None:
            return a / b if b > 0 else None

        return {
            "model": self.model, "local": self.local, "steps": self.steps,
            "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
            "tokens_per_second": ratio(self.generated_tokens, self.generation_seconds),
            "prefill_tokens_per_second": ratio(self.prefill_tokens, self.prefill_seconds),
            "first_token_seconds": ratio(self.ttft, self.ttft_steps),
            "cache_hit": ratio(self.cached_tokens, self.cache_prompt), "cache_estimated": self.cache_estimated,
            "draft_tokens": self.draft_tokens, "draft_acceptance": ratio(self.draft_accepted, self.draft_tokens),
            "cost": self.cost,
        }


def _same_folder(a: str, b: str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return a == b


def summarize(events: list[dict[str, Any]], is_local: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """Per-model totals of *events* (``usage`` events), the most used model first."""
    stats: dict[str, ModelStats] = {}
    for e in events:
        name = str(e.get("model") or "?")
        if name not in stats:
            stats[name] = ModelStats(name, is_local(e))
        stats[name].add(e)
    return [s.to_dict() for s in sorted(stats.values(), key=lambda s: -s.steps)]


RANGES = ("today", "7d", "30d", "all")
HOUR, DAY = 3600, 86400


def _day_start(ts: float) -> float:
    return datetime.fromtimestamp(ts).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def usage_stats(rows: list[tuple[float, dict[str, Any]]], since: float, now: float, hourly: bool,
                is_local: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """Totals, a trend series and per-model numbers of the ``usage`` events in *rows* (``(time, event)``).

    Input is split three ways: what the server read fresh, what it took from its cache, and the output. A
    local server that does not report its cache counts its whole prompt as fresh (only the Monitor's cache hit
    uses its estimate). The series has one bucket per hour (*hourly*) or per local day, from *since* to *now*.
    """
    totals = {"steps": 0, "fresh": 0, "cached": 0, "output": 0, "reasoning": 0, "cost": 0.0}
    buckets: dict[float, dict[str, Any]] = {}
    start = since if since else (rows[0][0] if rows else now)
    key = (lambda ts: ts // HOUR * HOUR) if hourly else _day_start
    at = key(start)
    while at <= now:
        buckets[at] = {"start": at, "fresh": 0, "cached": 0, "output": 0, "cost": 0.0, "steps": 0}
        at = at + HOUR if hourly else _day_start(at + DAY + HOUR)  # an hour over, for a day of 25 hours
    for ts, e in rows:
        prompt = int(e.get("prompt_tokens") or 0)
        cached = min(int(e.get("cached_tokens") or 0), prompt) if not e.get("cache_estimated") else 0
        output = int(e.get("completion_tokens") or 0)
        cost = float(e.get("cost") or 0)
        totals["steps"] += 1
        totals["fresh"] += prompt - cached
        totals["cached"] += cached
        totals["output"] += output
        totals["reasoning"] += int(e.get("reasoning_tokens") or 0)
        totals["cost"] += cost
        bucket = buckets.get(key(ts))
        if bucket is not None:
            bucket["fresh"] += prompt - cached
            bucket["cached"] += cached
            bucket["output"] += output
            bucket["cost"] += cost
            bucket["steps"] += 1
    totals["tokens"] = totals["fresh"] + totals["cached"] + totals["output"]
    return {"totals": totals, "bucket": "hour" if hourly else "day", "series": list(buckets.values()),
            "models": summarize([e for _, e in rows], is_local)}


def monitor(store: Store, work_dir: str = "", local_models: set[str] | None = None,
            now: float | None = None, period: str = "7d", scope: str = "project") -> dict[str, Any]:
    """The Monitor view: per-model numbers for the project at *work_dir*, cloud spending, and the usage over
    *period* (one of ``RANGES``) of the project or of everything (*scope* ``all``).

    Args:
        local_models: Names of the registry's models on local providers, for events written before
            ``usage`` said where it ran (then a model with no cost counts as local).
    """
    now = time.time() if now is None else now
    midnight = _day_start(now)
    local_models = local_models or set()

    def is_local(e: dict[str, Any]) -> bool:
        if "local" in e:
            return bool(e["local"])
        return e.get("model") in local_models or not e.get("cost")

    rows = store.usage_events()
    matches = {folder: bool(work_dir) and _same_folder(folder, work_dir) for folder in {f for _, f, _ in rows}}
    project = [e for _, folder, e in rows if matches[folder]]
    spend = {"project": 0.0, "today": 0.0, "last_30_days": 0.0, "all": 0.0}
    for ts, folder, e in rows:
        cost = float(e.get("cost") or 0)
        if not cost:
            continue
        spend["all"] += cost
        spend["today"] += cost if ts >= midnight else 0.0
        spend["last_30_days"] += cost if ts >= now - 30 * 86400 else 0.0
    spend["project"] = sum(float(e.get("cost") or 0) for e in project)
    period = period if period in RANGES else "7d"
    since = {"today": midnight, "7d": _day_start(now - 6 * DAY), "30d": _day_start(now - 29 * DAY), "all": 0.0}[period]
    chosen = [(ts, e) for ts, folder, e in rows if ts >= since and (scope == "all" or matches[folder])]
    usage = {"period": period, "scope": "all" if scope == "all" else "project", "since": since,
             **usage_stats(chosen, since, now, period == "today", is_local)}
    return {"work_dir": work_dir, "models": summarize(project, is_local), "steps": len(project), "spend": spend,
            "all_models": summarize([e for _, _, e in rows], is_local), "usage": usage}
