from textstats import top_words, word_frequencies


def test_case_is_ignored():
    assert word_frequencies("The the THE") == {"the": 3}


def test_empty():
    assert word_frequencies("") == {} and top_words("") == []
