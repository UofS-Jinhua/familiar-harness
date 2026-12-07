def subtotal(lines: list[tuple[int, int]]) -> int:
    """Sum of quantity * unit price in cents."""
    return sum(quantity * cents for quantity, cents in lines)
