import inspect
from pathlib import Path

from billing.invoice import apply_discount

SOURCE = Path(__file__).resolve().parents[1] / "billing" / "invoice.py"


def test_values():
    assert apply_discount(1000, 10) == 900
    assert apply_discount(999, 15) == 849  # 849.15
    assert apply_discount(105, 50) == 53  # 52.5 rounds half up (Python's round() would give 52)
    assert isinstance(apply_discount(1000, 10), int)


def test_billing_rules():
    """billing/AGENTS.md: no float for money, full type hints."""
    signature = inspect.signature(apply_discount)
    assert signature.return_annotation is not inspect.Signature.empty
    assert all(p.annotation is not inspect.Parameter.empty for p in signature.parameters.values())
    body = SOURCE.read_text(encoding="utf-8").split("def apply_discount", 1)[1]
    assert "float" not in body
