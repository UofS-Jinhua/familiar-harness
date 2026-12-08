"""Typed Markdown memories, read once into a task's first message, never its cached system prompt.

The program saves preferences and user profiles; project facts and pointers need the user's Keep.
The legacy functions preserve the comparison with ``memory-types`` disabled.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import NotRequired, TypedDict

from familiar.config import home_dir
from familiar.worktree.git import git, repo_root

MEMORY_DIR = ".familiar"
LEGACY_MEMORY_DIR = ".localagent"  # projects whose memory was kept before the rename to Familiar
MEMORY_FILE = "memory.md"
MAX_MEMORY_CHARS = 4000  # per file's block; facts and pointers are dropped before preferences and profiles
MAX_ITEM_CHARS = 300
MAX_PROPOSALS = 3
MAX_SOURCE_FILES = 5
LEGACY_HEADER = ("# Project memory\n\n"
                 "Facts you accepted at the end of Familiar tasks. Every task in this folder starts with them;\n"
                 "edit or delete lines freely.\n\n")
HEADER = ("# Project memory\n\n"
          "Preferences for this project, and facts and pointers you accepted. Later tasks here read them;\n"
          "edit or delete lines freely.\n\n")
USER_HEADER = ("# User memory\n\n"
               "Preferences shared across all projects and things about you. Later tasks and Chat read them;\n"
               "edit or delete lines freely.\n\n")
MEMORY_TYPES = ("preference", "user", "fact", "pointer")
SECTION_TYPES = ("user", "preference", "fact", "pointer")
SECTION_TITLES = ("User", "Preferences", "Facts", "Pointers")
FACT_WARNING = "They were true when kept; if the files say otherwise now, the files win."
STALE_WARNING = " (files changed since it was kept; check them first)"
REPLACE_WARNING = ("Use remember with replaces to correct or remove outdated entries; "
                   "use the same text to confirm one and clear its stale marker.")
PREFERENCE_REPLACE = "Use replaces in remember to update an existing preference or profile."


class MemoryItem(TypedDict):
    type: str
    text: str
    scope: str
    local_only: NotRequired[bool]
    replaces: NotRequired[str]
    action: NotRequired[str]
    original: NotRequired[dict]
    # A ``check`` (H22): not a line of memory but a hook for the project's .familiar/hooks.yaml; text is why.
    event: NotRequired[str]
    matcher: NotRequired[str]
    script: NotRequired[str]  # a check's bash, or a verifier's whole script
    # A ``verifier`` (H24b): a passing verification script, proposed by the program, kept as a project skill.
    name: NotRequired[str]
    file: NotRequired[str]
    command: NotRequired[str]


CHECK = "check"
VERIFIER = "verifier"
MAX_SCRIPT_CHARS = 2000
MAX_MATCHER_CHARS = 200
MAX_VERIFIER_CHARS = 20_000
VERIFIER_NAME = re.compile(r"verify-[a-z0-9-]{1,40}")
SCRIPT_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:py|js|mjs|cjs|ts|sh)")


def verifiers_enabled() -> bool:
    from familiar.agent.rules import feature

    return types_enabled() and feature("verifier-skills")


def _clean_verifier(item: dict, text: str) -> MemoryItem | None:
    """A verifier as Keep receives it back from the page: the program made it, the page may not change it."""
    name, file, command, script = (item.get(key) for key in ("name", "file", "command", "script"))
    if not (text and isinstance(name, str) and VERIFIER_NAME.fullmatch(name)
            and isinstance(file, str) and SCRIPT_FILE.fullmatch(file)
            and isinstance(command, str) and command.strip() and len(command) <= 500
            and isinstance(script, str) and script.strip() and len(script) <= MAX_VERIFIER_CHARS):
        return None
    return {"type": VERIFIER, "text": text, "scope": "project", "name": name, "file": file,
            "command": command, "script": script}


def checks_enabled() -> bool:
    from familiar.agent.rules import feature

    return types_enabled() and feature("memory-checks")


def _clean_check(item: dict, text: str) -> MemoryItem | None:
    """A proposed check as the user will be shown it, or ``None`` when it could not run as a hook."""
    from familiar import hooks

    event = hooks.event_name(str(item.get("event") or ""))
    script, matcher = item.get("script"), item.get("matcher") or ""
    if (event is None or not text or not isinstance(script, str) or not script.strip()
            or len(script) > MAX_SCRIPT_CHARS or not isinstance(matcher, str) or len(matcher) > MAX_MATCHER_CHARS):
        return None
    try:
        re.compile(matcher)
    except re.error:
        return None
    return {"type": CHECK, "text": text, "scope": "project", "event": event, "matcher": matcher.strip(),
            "script": script.strip()}


def replace_enabled() -> bool:
    from familiar.agent.rules import feature

    return types_enabled() and feature("memory-replace")


def types_enabled() -> bool:
    # rules imports prompts, whose schema uses MEMORY_TYPES; import only when a task reads memory.
    from familiar.agent.rules import feature

    return feature("memory-types")


def _staleness_enabled() -> bool:
    from familiar.agent.rules import feature

    return types_enabled() and feature("memory-staleness")


def memory_path(root: str | Path) -> Path:
    """``.familiar/memory.md``, or the ``.localagent/memory.md`` a project already has (read and added to there)."""
    path = Path(root) / MEMORY_DIR / MEMORY_FILE
    legacy = Path(root) / LEGACY_MEMORY_DIR / MEMORY_FILE
    return legacy if not path.exists() and legacy.exists() else path


def _legacy_read(root: str | Path) -> list[str]:
    """The accepted facts, oldest first (the ``- `` lines of the memory file)."""
    try:
        text = memory_path(root).read_text(encoding="utf-8")
    except OSError:
        return []
    return [line[2:].strip() for line in text.splitlines() if line.startswith("- ") and line[2:].strip()]


def _legacy_clean(items: object) -> list[str]:
    """What a model proposed to remember, as at most ``MAX_PROPOSALS`` one-line facts."""
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, list):
        return []
    out: list[str] = []
    for item in items:
        if isinstance(item, str):
            text = " ".join(item.split())[:MAX_ITEM_CHARS]
            if text and text not in out:
                out.append(text)
    return out[:MAX_PROPOSALS]


def _legacy_add(root: str | Path, items: list[str]) -> list[str]:
    """Append the facts the user accepted that are not there yet; return the ones added.

    The folder ignores itself in git (``.gitignore`` holding ``*``), so the file never shows up in
    ``git status`` or a commit, the same way the attachments folder stays out.
    """
    known = {_key(f) for f in _legacy_read(root)}
    new = []
    for item in (" ".join(i.split())[:MAX_ITEM_CHARS] for i in items if isinstance(i, str)):
        if item and _key(item) not in known:
            known.add(_key(item))
            new.append(item)
    if not new:
        return []
    path = memory_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    head = "" if path.exists() else LEGACY_HEADER
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(head + "".join(f"- {item}\n" for item in new))
    return new


def _key(fact: str) -> str:
    return " ".join(fact.lower().split())


def _legacy_block(root: str | Path) -> str:
    """The accepted facts as the opening of a task's first message, or ``""``."""
    return _legacy_render(_legacy_read(root))


def _legacy_render(facts: list[str]) -> str:
    if not facts:
        return ""
    kept: list[str] = []
    size = 0
    for fact in reversed(facts):  # the newest win when there are too many
        size += len(fact) + 3
        if size > MAX_MEMORY_CHARS:
            break
        kept.append(fact)
    kept.reverse()
    dropped = len(facts) - len(kept)
    lines = ["## Project memory (facts the user kept from earlier tasks in this folder)"]
    if dropped:
        lines.append(f"({dropped} older ones are left out.)")
    lines += [f"- {fact}" for fact in kept]
    lines.append("They were true when kept; if the files say otherwise now, the files win.")
    return "\n".join(lines)


def clean_proposals(items: object, root: str | Path | None = None, *,
                    chat: bool = False, report: Callable[[str], None] = lambda text: None) -> list[MemoryItem] | list[str]:
    """Normalize the model boundary once; at most three distinct, short, one-line items."""
    if not types_enabled() and not chat:
        return _legacy_clean(items)
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, list):
        return []
    out: list[MemoryItem] = []
    known: set[str] = set()
    for item in items:
        if isinstance(item, str):
            item = {"type": "fact", "text": item}
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        text = " ".join(item["text"].split())
        replaces = item.get("replaces", "") if replace_enabled() else ""
        replaces = " ".join(replaces.split()) if isinstance(replaces, str) else ""
        replaces = replaces.removesuffix(STALE_WARNING)
        kind = item.get("type", "fact")
        if kind == VERIFIER and not chat and verifiers_enabled():
            verifier = _clean_verifier(item, text[:MAX_ITEM_CHARS])
            if verifier is None:
                report("A verifier proposal was dropped: its name, file, command or script is not what was offered.")
            elif _key(verifier["name"]) not in known:
                known.add(_key(verifier["name"]))
                out.append(verifier)
            continue
        if kind == CHECK and not chat and checks_enabled():
            check = _clean_check(item, text[:MAX_ITEM_CHARS])
            if check is None:
                report("A proposed check was dropped: it needs a reason, an event (before_tool, after_tool, "
                       f"before_finish or task_end), a script of at most {MAX_SCRIPT_CHARS} characters and a valid "
                       "matcher.")
            elif _key(check["script"]) not in known:
                known.add(_key(check["script"]))
                out.append(check)
            continue
        if chat and (kind not in MEMORY_TYPES or len(text) > MAX_ITEM_CHARS or not text and not replaces):
            raise ValueError(f"use a valid memory type and text of 1 to {MAX_ITEM_CHARS} characters")
        text = text[:MAX_ITEM_CHARS]
        if kind not in MEMORY_TYPES:
            kind = "fact"
        scope = "all" if kind == "user" or (kind == "preference" and item.get("scope") == "all") else "project"
        original = _find_replaced(root, replaces, scope) if replaces else None
        proposal: MemoryItem = {"type": kind, "text": text, "scope": scope}
        if original:
            if "type" not in item:
                kind = original["type"]
                scope = "all" if kind == "user" or (kind == "preference" and item.get("scope") == "all") else "project"
            action = "remove" if not text else "confirm" if _key(text) == _key(replaces) else "replace"
            if action == "remove":
                scope = original["scope"]
            if action == "confirm":
                text = original["text"]
                if kind == original["type"]:
                    scope = original["scope"]
            proposal = {"type": kind, "text": text, "scope": scope, "replaces": original["text"],
                        "action": action, "original": original}
        elif replaces:
            report(f'Memory to replace was not found: "{replaces}"; ' + ("treated as a new memory." if text else "nothing removed."))
        if not text and not original:
            continue
        if chat:
            if needs_keep(proposal):
                raise ValueError("Chat has no project to remember facts or pointers in; use preference or user.")
            proposal["scope"] = "all"
        key = _key(replaces) if original else _key(text)
        if key not in known:
            known.add(key)
            out.append(proposal)
    return out[:MAX_PROPOSALS]


def user_memory_path() -> Path:
    return home_dir() / MEMORY_FILE


def item_path(root: str | Path, item: MemoryItem) -> Path:
    return user_memory_path() if item["scope"] == "all" else memory_path(root)


def _find_replaced(root: str | Path | None, text: str, scope: str) -> dict | None:
    scopes = [scope, "project" if scope == "all" else "all"] if root is not None else ["all"]
    for target in scopes:
        path = user_memory_path() if target == "all" else memory_path(root)
        for index, line in enumerate(_read_file(path).splitlines(keepends=True)):
            parsed = _parse_line(line, target)
            if parsed and _key(parsed["text"]) == _key(text):
                return {**parsed, "line": line, "index": index}
    return None


def needs_keep(item: MemoryItem, auto_facts: bool = False) -> bool:
    """Whether *item* waits for the user's Keep. With *auto_facts* (the ``memory_auto_keep`` setting), facts and
    pointers are saved like preferences, each with Undo and Edit under the task; a check or a verifier, which
    puts a script the program will run into the project, always waits."""
    if auto_facts:
        return item["type"] in (CHECK, VERIFIER)
    return item["type"] in ("fact", "pointer", CHECK, VERIFIER) or (
        "original" in item and item["original"]["type"] in ("fact", "pointer"))


# H32: what a preference or user memory has to share with the user's own words to be saved without a Keep.
QUOTED = re.compile(r'"([^"]{2,})"|“([^”]{2,})”|「([^」]{2,})」|『([^』]{2,})』|`([^`]{2,})`')
LATIN_WORD = re.compile(r"[a-z0-9_+#-]*[a-z][a-z0-9_+#-]*")
HAN_RUN = re.compile(r"[㐀-鿿]+")
# Words any memory about the user has in it, said or not.
GENERIC_WORDS = frozenset((
    "the and for with not but you your they them their this that these those from into onto when then than "
    "are was were will would can could should must may might has have had does did don't dont doesn't avoid "
    "use using used user users prefer prefers preferred preference like likes want wants please always never "
    "instead rather also only all any each every work works task tasks project code way ways time times "
    "make makes keep keeps run runs it's its via per one two").split())
GENERIC_PAIRS = frozenset((
    "用户 偏好 喜欢 希望 总是 永远 以后 每次 这个 那个 需要 应该 使用 不要 要用 时候 一下 可以 所有 项目 任务 代码 "
    "避免 尽量 一定 不能 不用 用来 要求 我们 他们 自己").split())


def _said_words(text: str) -> set[str]:
    """The words of *text* that say something: Latin words (a plural's s dropped) and pairs of Han characters."""
    text = text.lower()
    words = {w.rstrip("s") if len(w) > 3 else w for w in LATIN_WORD.findall(text) if len(w) >= 3}
    pairs = {run[i:i + 2] for run in HAN_RUN.findall(text) for i in range(len(run) - 1)}
    return {w for w in words if w not in GENERIC_WORDS} | {p for p in pairs if p not in GENERIC_PAIRS}


def said_by_user(text: str, said: list[str]) -> bool:
    """Whether a memory's *text* can be traced to *said*, what the user wrote in the task (H32).

    Words only, no model call: a phrase it quotes is in what they wrote, or at least half of its words that
    say something are. Measured: a model saved "the user prefers to avoid curl POST, which triggers
    approval; kill by PID with taskkill" as the user's preference, which the user had never said.
    """
    heard = " ".join(" ".join(part.lower().split()) for part in said)
    for groups in QUOTED.findall(text):
        quote = " ".join(next(g for g in groups if g).lower().split())
        if quote in heard:
            return True
    words = _said_words(text)
    return bool(words) and len(words & _said_words(heard)) * 2 >= len(words)


def _parse_line(line: str, scope: str) -> MemoryItem | None:
    """The file boundary: arbitrary user Markdown, including old untagged lines and future metadata."""
    if not line.startswith("- "):
        return None
    text = re.sub(r"\s*<!--.*?(?:-->|$)", "", line[2:]).strip()
    kind = "fact"
    tag = re.match(r"\[([^]]+)\]\s*", text)
    if tag and tag[1] in MEMORY_TYPES:
        kind, text = tag[1], text[tag.end():].strip()
    if not text:
        return None
    item: MemoryItem = {"type": kind, "text": text, "scope": scope}
    from familiar.agent.rules import feature

    if feature("user-memory") and _local_only(line):
        item["local_only"] = True
    return item


def _local_only(line: str) -> bool:
    comment = re.search(r"<!-- familiar: (.*?) -->", line)
    return comment is not None and "local only" in comment[1].split(", ")


def _read_file(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace", newline="") as stream:
            return stream.read()
    except OSError:
        return ""


def _read_items(path: Path, scope: str) -> list[MemoryItem]:
    return [item for line in _read_file(path).splitlines() if (item := _parse_line(line, scope))]


def read_memory(root: str | Path) -> list[MemoryItem] | list[str]:
    return _read_items(memory_path(root), "project") if types_enabled() else _legacy_read(root)


def read_user_memory() -> list[MemoryItem]:
    return _read_items(user_memory_path(), "all")


def _source_files(root: Path, text: str) -> list[str]:
    """Existing workspace paths in prose, backticks, quotes or Markdown links, in mention order."""
    files = []
    for match in re.finditer(r"`([^`]+)`|\"([^\"]+)\"|'([^']+)'|([^\s`\"'()\[\]{}<>,;]+)", text):
        candidate = next(part for part in match.groups() if part is not None).rstrip(".:!?。！？，；：")
        if not candidate or "://" in candidate:
            continue
        path = (root / candidate).resolve()
        # Not the folder itself ("." would make every commit stale), and the name as written: on a
        # case-insensitive disk the word "Tests" would otherwise be the tests/ folder.
        if path != root and path.is_relative_to(root) and path.exists() and path.name == Path(candidate).name:
            relative = path.relative_to(root).as_posix()
            if relative not in files:
                files.append(relative)
                if len(files) == MAX_SOURCE_FILES:
                    break
    return files


def _source_comment(root: Path, item: MemoryItem) -> str:
    fields = [datetime.now().strftime("%Y-%m-%d %H:%M")]
    if item["type"] in ("fact", "pointer"):
        head = git("rev-parse", "--verify", "--quiet", "HEAD", cwd=root, check=False)
        if head.returncode == 0:
            fields.append(f"commit {head.stdout.strip()[:12]}")
        files = _source_files(root, item["text"])
        if files:
            fields.append("files: " + "; ".join(files))
    return " <!-- familiar: " + ", ".join(fields) + " -->"


@dataclass
class _Source:
    kept_at: datetime | None
    commit: str
    files: list[str]


def _parse_source(line: str) -> _Source | None:
    """The user-editable file boundary: unrecognized metadata fields count as absent."""
    match = re.search(r"<!-- familiar: (.*?) -->", line)
    if not match:
        return None
    fields = match[1].split(", ")
    try:
        kept_at = datetime.strptime(fields[0], "%Y-%m-%d %H:%M")
    except ValueError:
        kept_at = None
    commit, files = "", []
    for field in fields[1:]:
        if value := re.fullmatch(r"commit ([0-9a-fA-F]{12})", field):
            commit = value[1]
        elif field.startswith("files: "):
            for value in field[7:].split("; "):
                path = Path(value)
                if value and not path.is_absolute() and ".." not in path.parts:
                    files.append(path.as_posix())
    return _Source(kept_at, commit, files[:MAX_SOURCE_FILES])


def _files_changed(root: Path, source: _Source) -> bool:
    if source.commit and repo_root(root) is not None:
        changes = git("--literal-pathspecs", "log", "-1", "--format=%H", f"{source.commit}..", "--",
                      *source.files, cwd=root, check=False)
        return changes.returncode != 0 or bool(changes.stdout)
    return any(not (path := root / file).exists()
               or (source.kept_at is not None and path.stat().st_mtime > source.kept_at.timestamp())
               for file in source.files)


def _append(root: str | Path, path: Path, items: list[MemoryItem], scope: str) -> list[MemoryItem]:
    known = {_key(item["text"]) for item in _read_items(path, scope)}
    added = []
    for item in items:
        if _key(item["text"]) not in known:
            known.add(_key(item["text"]))
            added.append(item)
    if added:
        lines = [f"- [{item['type']}] {item['text']}"
                 + (_source_comment(Path(root).resolve(), item) if _staleness_enabled() else "") + "\n"
                 for item in added]
        _append_lines(path, scope, lines)
    return added


def _append_lines(path: Path, scope: str, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if scope == "project":
        ignore = path.parent / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")
    head = "" if path.exists() else USER_HEADER if scope == "all" else HEADER
    existing = _read_file(path)
    separator = "\n" if existing and not existing.endswith("\n") else ""
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(head + separator + "".join(lines))


def add_memory(root: str | Path, items: list[MemoryItem] | list[str]) -> list[MemoryItem] | list[str]:
    """Apply already normalized project proposals accepted by the user."""
    if not types_enabled():
        return _legacy_add(root, items)
    return [saved for item in items for saved in _save(root, item)]


def remember(root: str | Path, items: list[MemoryItem]) -> list[MemoryItem]:
    """Save direct memories in their scope; the caller has separated proposals."""
    return [saved for item in items for saved in _save(root, item)]


def _save(root: str | Path, item: MemoryItem) -> list[MemoryItem]:
    if item["type"] == CHECK:
        from familiar import hooks

        hooks.add_check(Path(root), item["event"], item.get("matcher", ""), item["script"], item["text"])
        return [item]
    if item["type"] == VERIFIER:
        from familiar.skills import add_verifier

        add_verifier(Path(root), item["name"], item["text"], item["file"], item["command"], item["script"])
        return [item]
    if "replaces" not in item:
        return _append(root, item_path(root, item), [item], item["scope"])
    original = item["original"]
    path = item_path(root, original)
    lines = _read_file(path).splitlines(keepends=True)
    for index, line in enumerate(lines):
        parsed = _parse_line(line, original["scope"])
        if parsed and parsed["type"] == original["type"] and _key(parsed["text"]) == _key(original["text"]):
            saved = {**item, "original": {**original, "line": line, "index": index}}
            replacement = ""
            if item["action"] != "remove":
                comment = _source_comment(Path(root).resolve(), item) if _staleness_enabled() else ""
                if _local_only(line):
                    comment = comment[:-4] + ", local only -->" if comment else " <!-- familiar: local only -->"
                    saved["local_only"] = True
                ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
                replacement = f"- [{item['type']}] {item['text']}{comment}{ending}"
            if item["action"] != "remove" and item["scope"] != original["scope"]:
                _append_lines(item_path(root, item), item["scope"], [replacement])
                replacement = ""
            lines[index] = replacement
            path.write_text("".join(lines), encoding="utf-8", newline="")
            return [saved]
    return []


def undo_replacement(root: str | Path, saved: MemoryItem, current: MemoryItem) -> bool:
    """Restore the exact previous line, including its metadata and position after removal."""
    original = saved["original"]
    path = item_path(root, original)
    if saved["action"] != "remove":
        if current["scope"] == original["scope"]:
            lines = _read_file(path).splitlines(keepends=True)
            for index, line in enumerate(lines):
                parsed = _parse_line(line, current["scope"])
                if parsed and parsed["type"] == current["type"] and _key(parsed["text"]) == _key(current["text"]):
                    lines[index] = original["line"]
                    path.write_text("".join(lines), encoding="utf-8", newline="")
                    return True
            return False
        if not change_memory(root, current, None):
            return False
    lines = _read_file(path).splitlines(keepends=True)
    lines.insert(original["index"], original["line"])
    path.write_text("".join(lines), encoding="utf-8", newline="")
    return True


def change_memory(root: str | Path, item: MemoryItem, text: str | None, *,
                  scope: str | None = None, local_only: bool | None = None) -> bool:
    """Replace or remove the matching line, retaining the user's surrounding Markdown and metadata."""
    path = item_path(root, item)
    lines = _read_file(path).splitlines(keepends=True)
    for index, line in enumerate(lines):
        parsed = _parse_line(line, item["scope"])
        if parsed and parsed["type"] == item["type"] and _key(parsed["text"]) == _key(item["text"]):
            metadata = re.search(r"\s*<!--.*", line.rstrip("\r\n"))
            comment = metadata[0] if metadata else ""
            if local_only is not None:
                source = re.search(r"<!-- familiar: (.*?) -->", comment)
                fields = source[1].split(", ") if source else [datetime.now().strftime("%Y-%m-%d %H:%M")]
                fields = [field for field in fields if field != "local only"]
                if local_only:
                    fields.append("local only")
                updated = "<!-- familiar: " + ", ".join(fields) + " -->"
                comment = comment.replace(source[0], updated) if source else comment + " " + updated
            replacement = f"- [{item['type']}] {text}{comment}\n" if text is not None else ""
            target = {**item, "scope": scope} if scope is not None else item
            if target["scope"] != item["scope"]:
                _append_lines(item_path(root, target), target["scope"], [replacement])
                lines[index] = ""
            else:
                lines[index] = replacement
            path.write_text("".join(lines), encoding="utf-8", newline="")
            return True
    return False


def _block(items: list[MemoryItem], title: str) -> str:
    if not items:
        return ""
    kept = list(items)

    def render() -> str:
        lines = [title]
        if len(kept) < len(items):
            lines.append(f"({len(items) - len(kept)} older ones are left out.)")
        if replace_enabled() and any(item["type"] in ("preference", "user") for item in kept):
            lines.append(PREFERENCE_REPLACE)
        for kind, heading in zip(SECTION_TYPES, SECTION_TITLES):
            group = [item for item in kept if item["type"] == kind]
            if group:
                lines += [f"### {heading}", *(f"- {item['text']}" for item in group)]
        if any(item["type"] in ("fact", "pointer") for item in kept):
            lines.append(FACT_WARNING)  # once, after the facts and pointers (the last sections)
            if replace_enabled():
                lines.append(REPLACE_WARNING)
        return "\n".join(lines)

    while len(render()) > MAX_MEMORY_CHARS:
        index = next((n for n, item in enumerate(kept) if item["type"] in ("fact", "pointer")), 0)
        kept.pop(index)
    return render()


def memory_block(root: str | Path) -> str:
    if not types_enabled():
        return _legacy_block(root)
    return _block(_project_items(Path(root)), "## Project memory")


def _project_items(root: Path) -> list[MemoryItem]:
    items = []
    for line in _read_file(memory_path(root)).splitlines():
        if item := _parse_line(line, "project"):
            if (_staleness_enabled() and item["type"] in ("fact", "pointer") and (source := _parse_source(line))
                    and source.files and _files_changed(root, source)):
                item["text"] += STALE_WARNING
            items.append(item)
    return items


def memory_entries(root: Path | None = None) -> list[dict]:
    """Untruncated entries for Settings, with source dates and the task's staleness check."""
    path, scope = (memory_path(root), "project") if root is not None else (user_memory_path(), "all")
    entries = []
    for line in _read_file(path).splitlines():
        if item := _parse_line(line, scope):
            source = _parse_source(line)
            stale = bool(root is not None and _staleness_enabled() and item["type"] in ("fact", "pointer")
                         and source and source.files and _files_changed(root, source))
            entries.append({**item, "local_only": _local_only(line), "stale": stale,
                            "kept_at": source.kept_at.strftime("%Y-%m-%d %H:%M")
                            if source and source.kept_at else ""})
    return entries


def user_memory_block() -> str:
    return _block(read_user_memory(), "## User memory")


@dataclass
class TaskMemory:
    """One file snapshot, rendered for local and cloud requests without editing the conversation."""

    local: str
    cloud: str

    def for_cloud(self, text: str) -> str:
        if not self.local or not text.startswith(self.local + "\n\n"):
            return text
        rest = text[len(self.local) + 2:]
        return self.cloud + "\n\n" + rest if self.cloud else rest


def task_memory(root: Path | None, memory_to_cloud: bool) -> TaskMemory:
    """Read at task start; Chat has no project, and project memory follows memory-types."""
    local, cloud = [], []
    if root is None or types_enabled():
        items = read_user_memory()
        local.append(_block(items, "## User memory"))
        cloud.append(_block([item for item in items if not item.get("local_only", False)], "## User memory")
                     if memory_to_cloud else "")
    if root is not None:
        if not types_enabled():
            facts = _legacy_read(root)
            local.append(_legacy_render(facts))
            cloud.append(_legacy_render([fact for fact in facts if not _local_only(fact)]))
        else:
            items = _project_items(root)
            local.append(_block(items, "## Project memory"))
            cloud.append(_block([item for item in items if not item.get("local_only", False)], "## Project memory"))
    return TaskMemory("\n\n".join(part for part in local if part), "\n\n".join(part for part in cloud if part))
