"""Totals per category from a CSV of expenses: python report.py data.csv"""

import csv
import sys
from collections import defaultdict


def totals(path: str) -> dict[str, float]:
    found: dict[str, float] = defaultdict(float)
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            found[row["category"]] += float(row["amount"])
    return dict(sorted(found.items()))


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python report.py FILE.csv", file=sys.stderr)
        return 2
    for category, total in totals(argv[0]).items():
        print(f"{category:<12}{total:>10.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
