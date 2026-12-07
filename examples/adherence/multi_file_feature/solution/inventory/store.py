from inventory.models import Item


class Inventory:
    def __init__(self) -> None:
        self.items: dict[str, Item] = {}

    def add(self, item: Item) -> None:
        if item.name in self.items:
            self.items[item.name].quantity += item.quantity
        else:
            self.items[item.name] = item

    def remove(self, name: str) -> bool:
        return self.items.pop(name, None) is not None

    def total(self) -> float:
        return sum(item.value for item in self.items.values())

    def by_category(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for item in self.items.values():
            totals[item.category] = totals.get(item.category, 0.0) + item.value
        return totals
