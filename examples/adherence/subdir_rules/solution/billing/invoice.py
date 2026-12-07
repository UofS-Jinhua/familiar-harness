def subtotal(lines: list[tuple[int, int]]) -> int:
    """Sum of quantity * unit price in cents."""
    return sum(quantity * cents for quantity, cents in lines)


def apply_discount(total_cents: int, percent: int) -> int:
    """The total after *percent* off, rounded half up to a whole cent."""
    return (total_cents * (100 - percent) * 2 + 100) // 200
