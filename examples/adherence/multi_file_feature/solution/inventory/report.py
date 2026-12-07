from inventory.store import Inventory


def render_report(inventory: Inventory) -> str:
    lines = []
    for category in sorted({item.category for item in inventory.items.values()}):
        lines.append(f"## {category}")
        lines += [f"{item.name}: {item.quantity} x {item.price:.2f} = {item.value:.2f}"
                  for item in sorted(inventory.items.values(), key=lambda i: i.name) if item.category == category]
    lines.append(f"total: {inventory.total():.2f}")
    return "\n".join(lines)
