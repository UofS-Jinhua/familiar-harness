from inventory.models import Item
from inventory.store import Inventory


def test_total():
    inventory = Inventory()
    inventory.add(Item("nut", 4, 0.25))
    assert inventory.total() == 1.0
