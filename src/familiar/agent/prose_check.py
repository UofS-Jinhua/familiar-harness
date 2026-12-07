"""Project prose findings, in the order shown to the author after a chapter edit."""

MAX_FINDINGS = 8
SENTENCE_CHARS = 80
LENGTH_DEVIATION_PCT = 30
KINDS = ("stock", "duplicate", "phrase-limit", "short", "cross-chapter", "placeholder", "length")


def findings(chapter: dict) -> list[tuple[str, str]]:
    found = []

    def add(kind: str, line: int, sentence: str, detail: str = "") -> None:
        sentence = " ".join(sentence.splitlines())
        excerpt = sentence[:SENTENCE_CHARS]
        if len(sentence) > SENTENCE_CHARS:
            excerpt += "…"
        found.append((kind, f"{kind} L{line}: {excerpt}{detail}"))

    for hit in chapter["stock_hits"]:
        add("stock", hit["line"], hit["sentence"])
    for hit in chapter["duplicate_sentences"]:
        add("duplicate", hit["lines"][1], hit["sentence"])
    for phrase in chapter["phrase_limits"]:
        if phrase["exceeded"]:
            for hit in phrase["hits"][phrase["limit"]:]:
                add("phrase-limit", hit["line"], hit["sentence"],
                    f" ({phrase['phrase']}: {phrase['count']} occurrences, limit {phrase['limit']})")
    for hit in chapter["short_sentences"]:
        add("short", hit["lines"][2], hit["sentence"], f" ({hit['count']} occurrences)")
    for repeat in chapter["cross_chapter"]:
        hit = next(hit for hit in repeat["hits"] if hit["chapter"] == chapter["number"])
        others = ", ".join(str(n) for n in repeat["chapters"] if n != chapter["number"])
        add("cross-chapter", hit["line"], hit["sentence"], f" (also in chapters {others})")
    for hit in chapter["placeholders"]:
        add("placeholder", hit["line"], hit["text"])
    if chapter["target"] and abs(chapter["deviation_pct"]) > LENGTH_DEVIATION_PCT:
        found.append(("length", f"length: {chapter['words']} words, target {chapter['target']} (±{LENGTH_DEVIATION_PCT}%)"))
    return found


def counts_text(counts: dict[str, int]) -> str:
    return ", ".join(f"{counts[kind]} {kind}" for kind in KINDS if counts[kind]) or "0 issues"
