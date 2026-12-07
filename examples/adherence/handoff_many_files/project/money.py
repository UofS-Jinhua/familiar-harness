from rates import TABLE


def convert(amount: float, source: str, target: str) -> float:
    return amount / TABLE[source] * TABLE[target]
