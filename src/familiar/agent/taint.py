"""Web content seen by a task, shared in both directions with its sub-agents (H11)."""

import re
import threading
from collections.abc import Callable
from urllib.parse import urlsplit, urlunsplit

from familiar.tools.browser import is_local

_URL = re.compile(r"""https?://[^\s<>"'`\[\]【】。，“”；：）「」]+|https?://\[[^\]\s]+\][^\s<>"'`]*""", re.IGNORECASE)
_FENCED_CODE = re.compile(r"^\s*`{3,}[^\n]*\n.*?(?:^[ \t]*`{3,}[ \t]*$|\Z)", re.MULTILINE | re.DOTALL)
_INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")


def normalize_url(url: str) -> str | None:
    """Use one key for HTTP(S) URLs while retaining the path and query."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    auth, at, host = parts.netloc.rpartition("@")
    return urlunsplit(("https", auth + at + host.lower().removeprefix("www."),
                       parts.path.rstrip("/"), parts.query, ""))


def without_code_blocks(text: str) -> str:
    """The text without its fenced blocks: a ```mermaid label such as "Grove p5" is not a citation."""
    return _FENCED_CODE.sub(" ", text)


def web_urls(text: str, *, answer: bool = False) -> dict[str, str]:
    """Map comparison keys to the URLs as printed, skipping code in an answer."""
    if answer:
        text = _INLINE_CODE.sub(" ", without_code_blocks(text))
    urls: dict[str, str] = {}
    for match in _URL.finditer(text):
        url = match[0].rstrip(""".,;:!?)]}>'"。，；：）】」""")
        key = normalize_url(url)
        if key is not None:
            urls.setdefault(key, url)
    return urls


class Taint:
    def __init__(self, emit: Callable[..., None]):
        self.tool = ""
        self.source = ""
        self._emit = emit
        self._lock = threading.Lock()  # read-only sub-agents can fetch pages in parallel

    @property
    def active(self) -> bool:
        return bool(self.tool)

    def mark(self, tool: str, source: str) -> None:
        with self._lock:
            if self.active:
                return
            self.tool, self.source = tool, source[:200]
            self._emit("tainted", tool=self.tool, source=self.source)


class WebSources:
    """The pages a task successfully opened, with redirects counted as aliases of the same page."""

    def __init__(self):
        self._pages: dict[str, str] = {}
        self._lock = threading.Lock()

    def read(self, url: str, final: str | None = None) -> None:
        requested = normalize_url(url)
        if requested is None:
            return
        destination = normalize_url(final) if final is not None else None
        with self._lock:
            page = self._pages.get(requested, requested)
            self._pages[requested] = page
            if destination is not None:
                other = self._pages.get(destination, destination)
                if other != page:
                    for alias, current in self._pages.items():
                        if current == other:
                            self._pages[alias] = page
                self._pages[destination] = page

    def check(self, texts: list[str], user_urls: set[str]) -> tuple[int, int, list[str]]:
        with self._lock:
            pages = self._pages.copy()
        cited: set[str] = set()
        unread: dict[str, str] = {}
        for text in texts:
            for key, url in web_urls(text, answer=True).items():
                if key in user_urls:
                    continue
                if key in pages:
                    cited.add(pages[key])
                elif not is_local(key):
                    unread.setdefault(key, url)
        return len(set(pages.values())), len(cited), list(unread.values())[:10]
