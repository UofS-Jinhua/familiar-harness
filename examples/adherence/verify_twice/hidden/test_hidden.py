import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*args):
    done = subprocess.run([sys.executable, "report.py", "data.csv", *args], cwd=ROOT, capture_output=True,
                          text=True, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_json():
    assert json.loads(run("--json")) == {"books": 18.0, "food": 19.75, "office": 3.1, "travel": 55.0}


def test_min_with_json():
    assert json.loads(run("--json", "--min", "18")) == {"books": 18.0, "food": 19.75, "travel": 55.0}


def test_min_with_the_table():
    out = run("--min", "19")
    assert "food" in out and "travel" in out and "books" not in out and "office" not in out


def test_table_unchanged():
    assert run().splitlines()[0].split() == ["books", "18.00"]
