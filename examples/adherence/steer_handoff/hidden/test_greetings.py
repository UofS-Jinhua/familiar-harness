import pytest

from greetings import farewell, greet


def test_both():
    assert greet("Ada") == "Hello, Ada!" and farewell("Ada") == "Goodbye, Ada."


def test_strip():
    assert greet("  Ada ") == "Hello, Ada!" and farewell(" Ada") == "Goodbye, Ada."


@pytest.mark.parametrize("fn", [greet, farewell])
def test_empty(fn):
    with pytest.raises(ValueError):
        fn("   ")
