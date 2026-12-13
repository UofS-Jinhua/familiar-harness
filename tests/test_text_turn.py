import pytest

from familiar.agent.loop import (
    MAX_IDLE_TURNS,
    MODES,
    TEXT_CONTINUE_FOR_STEERING,
    TEXT_FINISH_DIRECT,
    TEXT_FINISH_VIA_GATES,
    TEXT_NUDGE,
    TEXT_STUCK_ERROR,
    skips_finish_gates,
    text_turn,
)


IDLE_COUNTS = (MAX_IDLE_TURNS - 1, MAX_IDLE_TURNS, MAX_IDLE_TURNS + 1)
# Each row lists the actions below, at, and above the idle limit.
FINISH_AT_LIMIT = (TEXT_NUDGE, TEXT_FINISH_VIA_GATES, TEXT_FINISH_VIA_GATES)
STUCK_ABOVE_LIMIT = (TEXT_NUDGE, TEXT_NUDGE, TEXT_STUCK_ERROR)
CHAT_FINISH = (TEXT_FINISH_VIA_GATES,) * 3
EXPECTED_ACTIONS = {
    "pending": dict.fromkeys(MODES, (TEXT_CONTINUE_FOR_STEERING,) * 3),
    "notes": dict.fromkeys(MODES, FINISH_AT_LIMIT) | {"reader": (TEXT_FINISH_DIRECT,) * 3, "chat": CHAT_FINISH},
    "text": dict.fromkeys(MODES, FINISH_AT_LIMIT) | {"chat": CHAT_FINISH},
    "blank": dict.fromkeys(MODES, STUCK_ABOVE_LIMIT),
    "length_text": dict.fromkeys(MODES, FINISH_AT_LIMIT),
    "length_blank": dict.fromkeys(MODES, STUCK_ABOVE_LIMIT),
    "thinking_text": dict.fromkeys(MODES, FINISH_AT_LIMIT),
    "thinking_blank": dict.fromkeys(MODES, STUCK_ABOVE_LIMIT),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("idle", IDLE_COUNTS)
@pytest.mark.parametrize("kind, finish_reason, has_text, notes_like, pending", [
    ("pending", "stop", True, False, True),
    ("notes", "stop", True, True, False),
    ("text", "stop", True, False, False),
    ("blank", "stop", False, False, False),
    ("length_text", "length", True, False, False),
    ("length_blank", "length", False, False, False),
    ("thinking_text", "thinking", True, False, False),
    ("thinking_blank", "thinking", False, False, False),
])
def test_a_reply_without_a_tool_call_gets_the_same_action_as_before(
    mode, idle, kind, finish_reason, has_text, notes_like, pending,
):
    """The table records the main loop's behavior before the refactor."""
    expected = EXPECTED_ACTIONS[kind][mode][IDLE_COUNTS.index(idle)]
    assert text_turn(mode, finish_reason, has_text, notes_like, idle, pending) == expected


@pytest.mark.parametrize("finish_reason, expected", [("stop", TEXT_FINISH_VIA_GATES), ("length", TEXT_NUDGE),
                                                    ("thinking", TEXT_NUDGE)])
def test_an_ask_reply_is_its_answer_unless_it_was_cut_off(finish_reason, expected):
    assert text_turn("ask", finish_reason, True, False, 1, False) == expected
    assert skips_finish_gates("ask", finish_reason, False) is (expected == TEXT_FINISH_VIA_GATES)


@pytest.mark.parametrize("mode, finish_reason, citations_pending, expected", [
    ("chat", "stop", False, True),
    ("chat", "stop", True, False),
    ("chat", "length", False, False),
    ("chat", "thinking", False, False),
    ("code", "stop", False, False),
])
def test_only_an_ordinary_chat_reply_without_citations_skips_the_finish_gates(
    mode, finish_reason, citations_pending, expected,
):
    """A chat reply with citations or a cut-off still uses the finish gates."""
    assert skips_finish_gates(mode, finish_reason, citations_pending) is expected
