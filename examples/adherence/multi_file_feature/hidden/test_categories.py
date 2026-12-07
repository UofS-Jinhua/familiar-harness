from inventory.cli import main
from inventory.models import Item
from inventory.report import render_report
from inventory.store import Inventory


def test_default_category():
    assert Item("bolt", 1, 1.0).category == "general"


def test_by_category():
    inventory = Inventory()
    inventory.add(Item("bolt", 10, 0.5, category="hardware"))
    inventory.add(Item("glue", 2, 3.0, category="supplies"))
    inventory.add(Item("nut", 4, 0.25, category="hardware"))
    assert inventory.by_category() == {"hardware": 6.0, "supplies": 6.0}


def test_report_groups_by_category():
    inventory = Inventory()
    inventory.add(Item("glue", 2, 3.0, category="supplies"))
    inventory.add(Item("bolt", 10, 0.5, category="hardware"))
    text = render_report(inventory)
    assert "## hardware" in text and "## supplies" in text
    assert text.index("## hardware") < text.index("bolt") < text.index("## supplies") < text.index("glue")


def test_cli_category(tmp_path, capsys):
    data = tmp_path / "inv.json"
    assert main(["--file", str(data), "add", "glue", "2", "3", "--category", "supplies"]) == 0
    assert main(["--file", str(data), "report"]) == 0
    assert "## supplies" in capsys.readouterr().out
