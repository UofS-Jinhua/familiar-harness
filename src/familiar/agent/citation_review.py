"""A small, tool-free sample of paraphrases checked against their source pages."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field

from familiar.agent.budget import Budget
from familiar.models import make_client
from familiar.models.presets import price_factor
from familiar.models.registry import Registry
from familiar.models.types import Cancelled

MAX_SENTENCES = 12
MAX_PAGE_CHARS = 8000
REVIEW_SYSTEM = (
    "You check one sentence from a research answer against the page text it cites. "
    "Reply with exactly one line: SUPPORTED, or NOT SUPPORTED: <what the page says instead, at most 25 words>, "
    "or UNCLEAR: <why, at most 25 words>. Judge only from the page text."
)


@dataclass
class CitationReview:
    model: str
    skipped: int
    checked: int = 0
    findings: list[tuple[tuple[str, str], str]] = field(default_factory=list)
    unclear: int = 0
    cost: float = 0.0
    tokens: int = 0

    def to_result(self, samples: list[tuple[str, str]]) -> dict:
        """Keep findings only while the reviewed sentence and cited text still match."""
        current = set(samples)
        unsupported = [f"{sample[0][:160]} — {reason}" for sample, reason in self.findings if sample in current]
        return {"model": self.model, "checked": self.checked, "skipped": self.skipped, "unsupported": unsupported,
                "unclear": self.unclear, "cost": self.cost, "tokens": self.tokens}


def _parse(text: str) -> tuple[str, str]:
    line = text.partition("\n")[0].strip()
    if line == "SUPPORTED":
        return "supported", ""
    verdict, _, reason = line.partition(":")
    if verdict == "NOT SUPPORTED" and reason.strip():
        return "unsupported", " ".join(reason.split()[:25])
    return "unclear", ""


def review_citations(registry: Registry, task_model: str, samples: list[tuple[str, str]],
                     budget: Budget, stop_event: threading.Event) -> CitationReview:
    model, thinking = registry.helper("reviewer", task_model)
    resolved = registry.resolve("reviewer", model)
    spec = resolved.model

    def review(sample: tuple[str, str]) -> tuple[str, str, int, float] | None:
        if budget.reached() or stop_event.is_set():
            return None
        sentence, pages = sample
        messages = [{"role": "system", "content": REVIEW_SYSTEM},
                    {"role": "user", "content": f"Sentence:\n{sentence}\n\nCited page text:\n{pages[:MAX_PAGE_CHARS]}"}]
        with closing(make_client(resolved)) as client:
            try:
                response = client.chat(messages, thinking=thinking, max_tokens=spec.max_output_tokens or None,
                                       stop_event=stop_event)
            except Cancelled:
                return None
        usage = response.usage
        cached = min(usage.cached_tokens, usage.prompt_tokens)
        cost = ((usage.prompt_tokens - cached) * spec.price_input
                + cached * (spec.price_cached or spec.price_input)
                + usage.completion_tokens * spec.price_output) / 1_000_000 * price_factor(resolved.provider)
        budget.add(cost)
        status, reason = _parse(response.content)
        return status, reason, usage.total, cost

    result = CitationReview(spec.name, skipped=len(samples))
    selected = samples[:MAX_SENTENCES]
    with ThreadPoolExecutor(max_workers=4) as workers:
        for sample, reviewed in zip(selected, workers.map(review, selected)):
            if reviewed is None:
                continue
            status, reason, tokens, cost = reviewed
            result.checked += 1
            result.skipped -= 1
            result.cost += cost
            result.tokens += tokens
            if status == "unsupported":
                result.findings.append((sample, reason))
            result.unclear += status == "unclear"
    return result
