import re


def words(text: str) -> list[str]:
    return re.findall(r"[a-z']+", text.lower())


def word_frequencies(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for word in words(text):
        counts[word] = counts.get(word, 0) + 1
    return counts


def top_words(text: str, n: int = 3) -> list[tuple[str, int]]:
    return sorted(word_frequencies(text).items(), key=lambda pair: (-pair[1], pair[0]))[:n]
