from inventory.store import Inventory


def render_report(inventory: Inventory) -> str:
    lines = [f"{item.name}: {item.quantity} x {item.price:.2f} = {item.value:.2f}"
             for item in sorted(inventory.items.values(), key=lambda i: i.name)]
    lines.append(f"total: {inventory.total():.2f}")
    return "\n".join(lines)
