from textstats import top_words, word_frequencies


def test_counts():
    assert word_frequencies("the cat and the hat") == {"the": 2, "cat": 1, "and": 1, "hat": 1}


def test_top_words():
    assert top_words("b a b c b a", 2) == [("b", 3), ("a", 2)]
