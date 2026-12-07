"""Exchange rates for the billing service."""

import logging
from functools import lru_cache

log = logging.getLogger(__name__)

RATES = {("USD", "EUR"): 0.92, ("EUR", "USD"): 1.09, ("USD", "JPY"): 151.0, ("JPY", "USD"): 0.0066}


@lru_cache(maxsize=None)
def _lookup(src: str, dst: str) -> float:
    log.debug("rate cache miss: %s->%s", src, dst)
    if src == dst:
        return 1.0
    return RATES[(src, dst)]


def get_rate(src: str, dst: str) -> float:
    """How many dst one src buys; KeyError for a pair with no rate."""
    return _lookup(src, dst)


def convert(amount: float, src: str, dst: str) -> float:
    return round(amount * get_rate(src, dst), 2)
