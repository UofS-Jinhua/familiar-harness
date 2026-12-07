"""Mechanical prose measurements, independent of the model and agent runtime."""

import json
import random
import re
import statistics
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import yaml

NOTICE = "These metrics count mechanically detectable problems; literary quality still needs a human reader."
CJK = ("\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
       "\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff\uac00-\ud7af")
TOKEN = re.compile(rf"[{CJK}]|[^\W_{CJK}]+", re.UNICODE)
CJK_CHAR = re.compile(rf"[{CJK}]")
SENTENCE = re.compile(r'[^。！？.!?…\n]+(?:[。！？.!?…]+[”’」』"\')）]*)?')
QUOTES = '“”「」『』"‘’'
EDGE_CHARS = ' \t\r\n。！？.!?…' + QUOTES
CHAPTER_MARK = re.compile(r"第\s*(\d+)\s*章|\bChapter\s+(\d+)\b|^\s*(\d+)[.、]", re.IGNORECASE)
TARGET = re.compile(r"(\d[\d,]*)\s*(?:字|words\b)", re.IGNORECASE)
PRONOUNS = ("他们", "她们", "我们", "他", "她", "我", "你", "he", "she", "I", "they", "we")


class ProseError(ValueError):
    """Invalid user input for prose analysis or blind reading."""


@dataclass
class Chapter:
    path: Path
    number: int
    body: str
    line_offset: int


def word_count(text: str) -> int:
    """One per CJK character; one per remaining run of letters or numbers."""
    return len(TOKEN.findall(text))


def _read_chapter(path: Path) -> Chapter:
    if not path.is_file() or path.suffix.lower() != ".md":
        raise ProseError(f"{path}: expected a Markdown chapter file")
    lines = path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
    line_offset = 0
    for i, line in enumerate(lines):
        if line.strip():
            if line.startswith("# "):
                line_offset = i + 1
            break
    number = re.match(r"\d+", path.stem)
    return Chapter(path, int(number[0]) if number else 1, "".join(lines[line_offset:]), line_offset)


def chapter_number(path: Path) -> int | None:
    """A numbered Markdown filename, shared by prose measurements and writing sessions."""
    number = re.match(r"\d+", path.stem)
    return int(number[0]) if path.suffix.lower() == ".md" and number else None


def chapter_files(path: Path) -> list[Path]:
    """Numbered manuscript files in chapter order; an unwritten work has none."""
    return sorted((p for p in path.iterdir() if p.is_file() and chapter_number(p) is not None),
                  key=lambda p: (chapter_number(p), p.name))


def _chapters(path: Path) -> list[Chapter]:
    if path.is_file():
        return [_read_chapter(path)]
    if not path.is_dir():
        raise ProseError(f"{path}: no such work folder or chapter file")
    files = chapter_files(path)
    if not files:
        raise ProseError(f"{path}: no numbered Markdown chapter files")
    numbers = [chapter_number(p) for p in files]
    if len(set(numbers)) != len(numbers):
        raise ProseError(f"{path}: chapter numbers must be unique")
    return [_read_chapter(p) for p in files]


def _regex(value: str, path: Path, item: str) -> re.Pattern:
    try:
        return re.compile(value, re.IGNORECASE)
    except re.error as error:
        raise ProseError(f"{path}: {item}: {error}") from error


def _lint_file(path: Path, project: bool) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError as error:
        raise ProseError(f"{path}: invalid YAML: {error}") from error
    allowed = {"patterns", "limits", "whitelist", "placeholders"} | ({"remove"} if project else set())
    if not isinstance(data, dict):
        raise ProseError(f"{path}: expected a mapping with keys {', '.join(sorted(allowed))}")
    if unknown := data.keys() - allowed:
        raise ProseError(f"{path}: unknown keys: {', '.join(map(str, unknown))}")
    for key in ("patterns", "whitelist", "placeholders", "remove"):
        if key in data and not isinstance(data[key], list):
            raise ProseError(f"{path}: {key}: expected a list")
    patterns = []
    ids = set()
    for i, entry in enumerate(data.get("patterns", []), 1):
        item = f"patterns[{i}]"
        if (not isinstance(entry, dict) or set(entry) != {"id", "re"}
                or not all(isinstance(entry[k], str) and entry[k] for k in ("id", "re"))):
            raise ProseError(f"{path}: {item}: expected nonempty id and re strings")
        if entry["id"] in ids:
            raise ProseError(f"{path}: {item}: duplicate id {entry['id']}")
        ids.add(entry["id"])
        patterns.append((entry["id"], _regex(entry["re"], path, f"{item} ({entry['id']})")))
    limits = data.get("limits", {})
    if not isinstance(limits, dict) or any(not isinstance(k, str) or not k or type(v) is not int or v < 0
                                           for k, v in limits.items()):
        raise ProseError(f"{path}: limits: expected phrases mapped to nonnegative integers")
    for key in ("whitelist", "placeholders", "remove"):
        for i, value in enumerate(data.get(key, []), 1):
            if not isinstance(value, str) or not value:
                raise ProseError(f"{path}: {key}[{i}]: expected a nonempty string")
    return {"patterns": patterns, "limits": limits, "whitelist": data.get("whitelist", []),
            "placeholders": [_regex(v, path, f"placeholders[{i}]")
                             for i, v in enumerate(data.get("placeholders", []), 1)],
            "remove": data.get("remove", [])}


def _lint(root: Path) -> dict:
    rules = _lint_file(Path(__file__).with_name("prose-lint.yaml"), False)
    for folder in (root, *root.parents):
        path = folder / ".familiar" / "prose-lint.yaml"
        if path.is_file():
            extra = _lint_file(path, True)
            rules["patterns"] = [(id_, regex) for id_, regex in rules["patterns"] if id_ not in extra["remove"]]
            rules["patterns"].extend(extra["patterns"])
            rules["limits"].update(extra["limits"])
            rules["whitelist"].extend(extra["whitelist"])
            rules["placeholders"].extend(extra["placeholders"])
            break
    return rules


def _names(root: Path) -> list[str]:
    path = root / "characters.md"
    if not path.is_file():
        return []
    names = set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        heading = re.match(r"^\s*#+\s+(.+?)(?:\s+#+)?$", line)
        item = re.match(r"^\s*(?:[-*+]\s+|\d+[.、]\s*)(?:\*\*(.+?)\*\*|([^:：]+)[:：])", line)
        if heading or item:
            name = (heading[1] if heading else item[1] or item[2]).strip()
            if 0 < word_count(name) <= 8:
                names.add(name)
    return sorted(names, key=lambda s: (-len(s), s))


def _targets(root: Path) -> tuple[dict[int, int], int | None]:
    path = root / "outline.md"
    if not path.is_file():
        return {}, None
    text = path.read_text(encoding="utf-8-sig")
    default = re.search(r"每章[^\n。；]*?(\d[\d,]*)\s*(?:字|words\b)", text, re.IGNORECASE)
    targets = {}
    number = None
    level = 0
    for line in text.splitlines():
        heading = re.match(r"^(#+)\s", line)
        mark = CHAPTER_MARK.search(line.lstrip("# "))
        if mark:
            number = int(next(g for g in mark.groups() if g is not None))
            level = len(heading[1]) if heading else 0
        elif heading and (not level or len(heading[1]) <= level):
            number = None
        if number is not None and number not in targets and (target := TARGET.search(line)):
            targets[number] = int(target[1].replace(",", ""))
    return targets, int(default[1].replace(",", "")) if default else None


def _sentences(chapter: Chapter) -> list[dict]:
    body = chapter.body
    sentences = []
    for match in SENTENCE.finditer(body):
        sentence = match[0].strip()
        if word_count(sentence):
            start = match.start() + len(match[0]) - len(match[0].lstrip())
            sentences.append({"sentence": sentence, "line": body.count("\n", 0, start) + 1 + chapter.line_offset,
                              "start": start, "end": match.end()})
    return sentences


def _location(chapter: Chapter, start: int, end: int, sentences: list[dict]) -> dict:
    body = chapter.body
    containing = [s for s in sentences if s["start"] < end and s["end"] > start]
    line = body.count("\n", 0, start) + 1
    sentence = body[containing[0]["start"]:containing[-1]["end"]] if containing else body.splitlines()[line - 1]
    return {"line": line + chapter.line_offset, "sentence": sentence}


def dice(a: str, b: str) -> float:
    """Dice similarity of character-bigram sets; two absent sets have no overlap."""
    left = {a[i:i + 2] for i in range(len(a) - 1)}
    right = {b[i:i + 2] for i in range(len(b) - 1)}
    return 2 * len(left & right) / (len(left) + len(right)) if left or right else 0.0


def _edge(sentence: str) -> str:
    return sentence.translate(str.maketrans("", "", QUOTES)).strip(EDGE_CHARS)


def _start(sentence: str, names: list[str]) -> str | None:
    text = sentence.lstrip(EDGE_CHARS)
    for name in sorted((*names, *PRONOUNS), key=len, reverse=True):
        if CJK_CHAR.search(name):
            if text.startswith(name):
                return name
        elif re.match(re.escape(name) + r"\b", text, re.IGNORECASE):
            return name.lower()
    return None


def _chapter(chapter: Chapter, rules: dict, names: list[str], target: int | None) -> dict:
    body = chapter.body
    sentences = _sentences(chapter)
    words = word_count(body)
    stock = [{"id": id_, **_location(chapter, m.start(), m.end(), sentences)}
             for id_, regex in rules["patterns"] for m in regex.finditer(body)]
    stock.sort(key=lambda hit: hit["line"])
    repeated = defaultdict(list)
    for s in sentences:
        repeated[s["sentence"]].append(s["line"])
    duplicates = [{"sentence": s, "count": len(lines), "lines": lines}
                  for s, lines in repeated.items() if len(lines) > 1 and word_count(s) >= 6]
    limits = []
    for phrase, limit in rules["limits"].items():
        hits = [_location(chapter, m.start(), m.end(), sentences) for m in re.finditer(re.escape(phrase), body, re.IGNORECASE)]
        limits.append({"phrase": phrase, "limit": limit, "count": len(hits), "exceeded": len(hits) > limit,
                       "hits": hits})
    limited = {phrase.casefold() for phrase in rules["limits"]}
    short = [{"sentence": s, "count": len(lines), "lines": lines}
             for s, lines in repeated.items() if len(lines) >= 3 and word_count(s) <= 12
             and s.strip(EDGE_CHARS).casefold() not in limited]
    placeholders = [{"pattern": regex.pattern, "line": body.count("\n", 0, m.start()) + 1 + chapter.line_offset,
                     "text": body.splitlines()[body.count("\n", 0, m.start())]}
                    for regex in rules["placeholders"] for m in regex.finditer(body)]
    placeholders.extend({"pattern": "list-item", "line": i + chapter.line_offset, "text": line}
                        for i, line in enumerate(body.splitlines(), 1) if re.match(r"^\s*(?:[-*]|\d+\.)\s+", line))
    placeholders.sort(key=lambda hit: hit["line"])
    lengths = [word_count(s["sentence"]) for s in sentences]
    dialogue = sum(word_count(m[0]) for m in re.finditer(r'“[^”]*”|「[^」]*」|"[^"]*"', body))
    longest = run = 0
    previous = None
    for s in sentences:
        start = _start(s["sentence"], names)
        run = run + 1 if start is not None and start == previous else int(start is not None)
        longest = max(longest, run)
        previous = start
    return {"number": chapter.number, "path": str(chapter.path), "words": words, "target": target,
            "deviation_pct": (words - target) / target * 100 if target else None,
            "stock_hits": stock, "stock_per_1000": len(stock) * 1000 / words if words else 0.0,
            "duplicate_sentences": duplicates, "phrase_limits": limits, "short_sentences": short,
            "placeholders": placeholders, "sentence_lengths": lengths,
            "sentence_length_cv": statistics.pstdev(lengths) / statistics.mean(lengths) if lengths else 0.0,
            "dialogue_ratio": dialogue / words if words else 0.0, "longest_same_start": longest,
            "first_sentence": _edge(sentences[0]["sentence"]) if sentences else "",
            "last_sentence": _edge(sentences[-1]["sentence"]) if sentences else ""}


def _segments(body: str, breaks: re.Pattern | None):
    """Pieces between punctuation, line breaks, character names and whitelisted phrases."""
    start = 0
    for i, char in enumerate(body):
        if char == "\n" or unicodedata.category(char).startswith("P"):
            yield from _split(body, start, i, breaks)
            start = i + 1
    yield from _split(body, start, len(body), breaks)


def _split(body: str, start: int, end: int, breaks: re.Pattern | None):
    if breaks:
        for match in breaks.finditer(body, start, end):
            yield start, body[start:match.start()]
            start = match.end()
    yield start, body[start:end]


def _cross_chapter(chapters: list[Chapter], rules: dict, names: list[str]) -> list[dict]:
    excluded = sorted({*names, *rules["whitelist"]}, key=len, reverse=True)
    breaks = re.compile("|".join(map(re.escape, excluded)), re.IGNORECASE) if excluded else None
    fragments = defaultdict(lambda: defaultdict(list))
    for chapter in chapters:
        for offset, segment in _segments(chapter.body, breaks):
            tokens = list(TOKEN.finditer(segment))
            english = not CJK_CHAR.search(segment)
            minimum, maximum = (3, 8) if english else (6, 20)
            for i in range(len(tokens)):
                for size in range(minimum, min(maximum, len(tokens) - i) + 1):
                    first, last = tokens[i], tokens[i + size - 1]
                    fragments[segment[first.start():last.end()]][chapter.number].append(
                        (offset + first.start(), offset + last.end()))
    candidates = sorted(((text, occurrences) for text, occurrences in fragments.items() if len(occurrences) >= 3),
                        key=lambda pair: (-len(pair[1]), -word_count(pair[0]), pair[0]))
    # A fragment whose every occurrence overlaps an already chosen one in the same chapters is part of the
    # same repeat: it is merged into it, so a repeated sentence longer than the window is one entry.
    chosen: list[dict[int, list[list[int]]]] = []
    for _, occurrences in candidates:
        merged = False
        for spans in chosen:
            if spans.keys() != occurrences.keys():
                continue
            pairs = [((start, end), next((s for s in spans[n] if s[0] < end and s[1] > start), None))
                     for n, offsets in occurrences.items() for start, end in offsets]
            if all(target for _, target in pairs):
                for (start, end), target in pairs:
                    target[0], target[1] = min(target[0], start), max(target[1], end)
                merged = True
                break
        if not merged and len(chosen) < 30:
            chosen.append({n: [list(span) for span in offsets] for n, offsets in occurrences.items()})
    by_number = {chapter.number: chapter for chapter in chapters}
    sentences = {chapter.number: _sentences(chapter) for chapter in chapters}
    found = []
    for spans in chosen:
        first = min(spans)
        start, end = spans[first][0]
        text = by_number[first].body[start:end]
        found.append({"fragment": text, "words": word_count(text), "chapter_count": len(spans),
                      "chapters": sorted(spans),
                      "hits": [{"path": str(by_number[number].path), "chapter": number,
                                **_location(by_number[number], s, e, sentences[number])}
                               for number, offsets in spans.items() for s, e in offsets]})
    found.sort(key=lambda entry: (-entry["chapter_count"], -entry["words"], entry["fragment"]))
    return found


def _analyze(chapters: list[Chapter], root: Path) -> dict:
    rules, names = _lint(root), _names(root)
    targets, default = _targets(root)
    results = [_chapter(ch, rules, names, targets.get(ch.number, default)) for ch in chapters]
    cross = _cross_chapter(chapters, rules, names)
    edges = []
    for i, chapter in enumerate(results):
        chapter["cross_chapter"] = [entry for entry in cross if chapter["number"] in entry["chapters"]]
        edges.append({"number": chapter["number"], "first": chapter["first_sentence"], "last": chapter["last_sentence"],
                      "opening_similarity": dice(results[i - 1]["first_sentence"], chapter["first_sentence"]) if i else None,
                      "ending_similarity": dice(results[i - 1]["last_sentence"], chapter["last_sentence"]) if i else None})
    words = sum(ch["words"] for ch in results)
    stock = sum(len(ch["stock_hits"]) for ch in results)
    all_lengths = [length for ch in results for length in ch["sentence_lengths"]]
    summary = {"chapters": len(chapters), "words": words, "stock_hits": stock,
               "stock_per_1000": stock * 1000 / words if words else 0.0,
               "duplicate_sentences": sum(len(ch["duplicate_sentences"]) for ch in results),
               "exceeded_phrases": sum(p["exceeded"] for ch in results for p in ch["phrase_limits"]),
               "placeholders": sum(len(ch["placeholders"]) for ch in results),
               "sentence_length_cv": statistics.pstdev(all_lengths) / statistics.mean(all_lengths) if all_lengths else 0.0,
               "dialogue_ratio": sum(ch["dialogue_ratio"] * ch["words"] for ch in results) / words if words else 0.0,
               "longest_same_start": max(ch["longest_same_start"] for ch in results),
               "opening_similarity": statistics.mean(e["opening_similarity"] for e in edges[1:]) if len(edges) > 1 else None,
               "ending_similarity": statistics.mean(e["ending_similarity"] for e in edges[1:]) if len(edges) > 1 else None}
    return {"path": str(root), "chapters": results, "summary": summary, "cross_chapter": cross,
            "openings_endings": edges, "notice": NOTICE}


def analyze_work(path: str | Path) -> dict:
    """Analyze a numbered-chapter folder or a single Markdown file."""
    path = Path(path).resolve()
    return _analyze(_chapters(path), path if path.is_dir() else path.parent)


def analyze_chapter(path: str | Path, other_chapters: list[str | Path]) -> dict:
    """Analyze one chapter against other chapter files, retaining file line numbers.

    Settings, names and targets come from this chapter's work folder. Cross-chapter
    entries include full occurrences so a caller can locate edits in the chapter.
    """
    chapter = _read_chapter(Path(path).resolve())
    chapters = sorted([chapter, *(_read_chapter(Path(p).resolve()) for p in other_chapters)], key=lambda c: c.number)
    return next(c for c in _analyze(chapters, chapter.path.parent)["chapters"] if c["path"] == str(chapter.path))


def blind(a: str | Path, b: str | Path, out: str | Path, chapters: list[int] | None) -> dict:
    """Write randomized, title-free pairs and their answer key without overwriting."""
    left, right, out = Path(a).resolve(), Path(b).resolve(), Path(out).resolve()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ProseError(f"{out}: --out must be absent or an empty folder")
    if left.is_file() and right.is_file() and chapters is None:
        pairs = [(1, _read_chapter(left), _read_chapter(right))]
    elif left.is_dir() and right.is_dir() and chapters:
        a_chapters = {c.number: c for c in _chapters(left)}
        b_chapters = {c.number: c for c in _chapters(right)}
        missing = [n for n in chapters if n not in a_chapters or n not in b_chapters]
        if missing:
            raise ProseError(f"--chapters: missing in A or B: {', '.join(map(str, missing))}")
        pairs = [(n, a_chapters[n], b_chapters[n]) for n in chapters]
    else:
        raise ProseError("--blind needs two Markdown files, or two work folders with --chapters")
    key = {}
    for number, a_chapter, b_chapter in pairs:
        pair = [("A", a_chapter), ("B", b_chapter)]
        random.shuffle(pair)
        folder = out / str(number)
        folder.mkdir(parents=True)
        key[str(number)] = {}
        for label, (source, chapter) in zip(("X", "Y"), pair):
            (folder / f"{label}.md").write_text(chapter.body.lstrip("\r\n"), encoding="utf-8")
            key[str(number)][label] = {"source": source, "path": str(chapter.path)}
    (out / "key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    return key


def reveal(out: str | Path) -> dict:
    """Read the answer key produced by blind()."""
    path = Path(out) / "key.json"
    if not path.is_file():
        raise ProseError(f"{out}: no key.json; is this a folder written by fam prose --blind?")
    return json.loads(path.read_text(encoding="utf-8"))
