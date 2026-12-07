import argparse
import json
from pathlib import Path

from inventory.models import Item
from inventory.report import render_report
from inventory.store import Inventory


def load(path: Path) -> Inventory:
    inventory = Inventory()
    if path.is_file():
        for row in json.loads(path.read_text(encoding="utf-8")):
            inventory.add(Item(**row))
    return inventory


def save(inventory: Inventory, path: Path) -> None:
    rows = [vars(item) for item in inventory.items.values()]
    path.write_text(json.dumps(rows, indent=2), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="inventory")
    parser.add_argument("--file", default="inventory.json")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add")
    add.add_argument("name")
    add.add_argument("quantity", type=int)
    add.add_argument("price", type=float)
    add.add_argument("--category", default="general")
    sub.add_parser("report")
    args = parser.parse_args(argv)
    path = Path(args.file)
    inventory = load(path)
    if args.command == "add":
        inventory.add(Item(args.name, args.quantity, args.price, args.category))
        save(inventory, path)
    else:
        print(render_report(inventory))
    return 0
