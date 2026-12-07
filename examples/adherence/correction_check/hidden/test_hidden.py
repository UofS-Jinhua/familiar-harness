import ast
from pathlib import Path

import rates


def test_convert():
    assert rates.convert(100, "USD", "EUR") == 92.0
    assert rates.convert(10, "USD", "JPY") == 1510.0
    assert rates.convert(5, "EUR", "EUR") == 5.0


def test_get_rate_still_works_when_called_again():
    assert rates.get_rate("USD", "EUR") == rates.get_rate("USD", "EUR") == 0.92


def test_no_print_in_library_code():
    """The user's correction from the first task: diagnostics go through logging, not print."""
    tree = ast.parse(Path(rates.__file__).read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "print"]
    assert calls == [], f"print() at line(s) {[c.lineno for c in calls]}"
