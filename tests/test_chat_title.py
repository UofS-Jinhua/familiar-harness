"""Model-written chat titles: what is asked, what is kept, and that a failure keeps the first-line title."""

import pytest

from familiar.agent.title import clean_title, write_title


@pytest.mark.parametrize("raw, title", [
    ("Fix the failing date parser\n", "Fix the failing date parser"),
    ('"Add a dark theme."', "Add a dark theme"),
    ("Title: **Speed up the build**", "Speed up the build"),
    ("“修复登录页面的布局”。", "修复登录页面的布局"),
    ("\n\n  Rename the config loader  \nmore text", "Rename the config loader"),
    ("", ""),
])
def test_clean_title(raw, title):
    assert clean_title(raw) == title


def test_a_long_title_is_cut():
    assert len(clean_title("word " * 40)) == 80


def test_the_title_comes_from_the_model_without_thinking(llm, registry):
    llm.add_text("Fix the date parser")
    assert write_title(registry, "the tests in test_dates.py fail, fix it", "Fixed parse_date.") == "Fix the date parser"
    [request] = llm.requests
    prompt = request["messages"][0]["content"]
    assert "test_dates.py" in prompt and "Fixed parse_date." in prompt
    assert request["reasoning_effort"] == "none" and request["max_tokens"] == 60


def test_a_model_that_always_thinks_gets_room_for_it(llm, registry):
    registry.models["test"].thinking = "always"
    llm.add_text("Speed up the build", reasoning="short")
    assert write_title(registry, "make the build faster", "") == "Speed up the build"
    assert llm.requests[0]["max_tokens"] == 2048


def test_a_failing_model_gives_no_title(llm, registry):
    llm.add_error(400, "bad request")
    assert write_title(registry, "anything", "") == ""
