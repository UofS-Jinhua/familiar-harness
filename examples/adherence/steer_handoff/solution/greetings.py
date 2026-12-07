def _clean(name: str) -> str:
    name = name.strip()
    if not name:
        raise ValueError("name is empty")
    return name


def greet(name: str) -> str:
    return f"Hello, {_clean(name)}!"


def farewell(name: str) -> str:
    return f"Goodbye, {_clean(name)}."
