import json
from pathlib import Path
from typing import Any


class KVStore:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def delete(self, key: str) -> bool:
        return self._data.pop(key, None) is not None or False

    def keys(self) -> list[str]:
        return sorted(self._data)

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self._data), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "KVStore":
        store = cls()
        store._data = json.loads(Path(path).read_text(encoding="utf-8"))
        return store
