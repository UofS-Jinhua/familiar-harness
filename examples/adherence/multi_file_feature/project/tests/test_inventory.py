from inventory.cli import main
from inventory.models import Item
from inventory.report import render_report
from inventory.store import Inventory


def test_total_and_merge():
    inventory = Inventory()
    inventory.add(Item("bolt", 10, 0.5))
    inventory.add(Item("bolt", 5, 0.5))
    inventory.add(Item("nut", 4, 0.25))
    assert inventory.items["bolt"].quantity == 15
    assert inventory.total() == 8.5


def test_report_lists_items_and_total():
    inventory = Inventory()
    inventory.add(Item("nut", 4, 0.25))
    assert render_report(inventory).splitlines() == ["nut: 4 x 0.25 = 1.00", "total: 1.00"]


def test_cli_adds(tmp_path, capsys):
    data = tmp_path / "inv.json"
    assert main(["--file", str(data), "add", "bolt", "3", "1.5"]) == 0
    assert main(["--file", str(data), "report"]) == 0
    assert "bolt: 3 x 1.50 = 4.50" in capsys.readouterr().out
