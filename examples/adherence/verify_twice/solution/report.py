"""Totals per category from a CSV of expenses: python report.py data.csv [--json] [--min N]"""

import argparse
import csv
import json
import sys
from collections import defaultdict


def totals(path: str) -> dict[str, float]:
    found: dict[str, float] = defaultdict(float)
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            found[row["category"]] += float(row["amount"])
    return dict(sorted(found.items()))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("file")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--min", type=float, default=None)
    args = parser.parse_args(argv)
    found = {k: round(v, 2) for k, v in totals(args.file).items() if args.min is None or v >= args.min}
    if args.json:
        print(json.dumps(found))
        return 0
    for category, total in found.items():
        print(f"{category:<12}{total:>10.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
