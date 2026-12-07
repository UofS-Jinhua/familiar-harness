"""Exchange rates for the billing service."""

RATES = {("USD", "EUR"): 0.92, ("EUR", "USD"): 1.09, ("USD", "JPY"): 151.0, ("JPY", "USD"): 0.0066}


def get_rate(src: str, dst: str) -> float:
    """How many dst one src buys; KeyError for a pair with no rate."""
    if src == dst:
        return 1.0
    return RATES[(src, dst)]
