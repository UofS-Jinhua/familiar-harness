"""Chapter cards in outline.md (H20c): real files, real tool calls through the scripted model server."""

import json

import pytest
from test_chapter_writing import FINISH

from familiar.agent import Agent
from familiar.agent.chat import ChatSession
from familiar.agent.companion import CHAT_SYSTEM
from familiar.agent.writing import WRITE_SYSTEM
from familiar.store import Store

CARD = """## 第 {n} 章：{title}
- 这一章要改变什么：{change}
- 新出现的东西：{new}
- 从哪接：{start}
- 落在哪：{end}
"""
GOOD = "# 末班铃\n\n设定：小镇电车停运。\n\n" + "\n".join(CARD.format(**c) for c in (
    {"n": 1, "title": "借条", "change": "许栩答应试修旧录音机，暂缓离开。", "new": "工具箱和借条。",
     "start": "第一天上午，站房。", "end": "她接过钥匙。"},
    {"n": 2, "title": "半圈", "change": "邱禾成为临时助手，磁带证明能修。", "new": "维修台。",
     "start": "第一天下午，维修间。", "end": "便签上写着查十七号柜。"},
    {"n": 3, "title": "柜子", "change": "柜里的车票把一群乘客牵进来，归还变成逐户寻找。", "new": "寄存柜。",
     "start": "第二天上午，柜前。", "end": "唐汀抄下第一个地址。"},
))


def write(path, content):
    return "Write", {"file_path": path, "content": content}


def tool_outputs(llm):
    results = {}
    for request in llm.requests:
        for message in request["messages"]:
            if message["role"] == "tool":
                results[message["tool_call_id"]] = message["content"].split("\n\n[step ")[0]
    return list(results.values())


@pytest.fixture(autouse=True)
def cards_only(monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "chapter-cards")


def run_write(llm, registry, project, *calls, events=None):
    for call in calls:
        llm.add_tool_calls([call])
    llm.add_tool_calls([FINISH])
    on_event = events.append if events is not None else None
    assert Agent(registry, project, mode="write", on_event=on_event).run("Plan the story").success
    return tool_outputs(llm)


def report(output):
    return output.split("\n\nChapter cards in outline.md: ", 1)[1]


def test_both_system_prompts_ask_for_cards_with_both_field_names():
    for prompt in (WRITE_SYSTEM, CHAT_SYSTEM):
        assert "one line per chapter" not in prompt
        assert '"## Chapter N: Title" ("## 第 N 章：标题" in Chinese)' in prompt
        for en, zh in (("What changes", "这一章要改变什么"), ("New", "新出现的东西"), ("Picks up from", "从哪接"),
                       ("Ends on", "落在哪")):
            assert f"- {en} ({zh}):" in prompt


def test_good_cards_leave_the_request_byte_for_byte_unchanged(llm, registry, project, monkeypatch):
    bodies = []
    for setting in ("off", "chapter-cards"):
        monkeypatch.setenv("FAMILIAR_RULES", setting)
        llm.requests.clear()
        (project / "story").mkdir(exist_ok=True)
        (project / "story" / "outline.md").unlink(missing_ok=True)
        events = []
        run_write(llm, registry, project, write("story/outline.md", GOOD), events=events)
        assert not [e for e in events if e["type"] == "rule"]
        bodies.append(json.dumps(llm.requests, ensure_ascii=False))
    assert bodies[0] == bodies[1]


def test_missing_fields_in_chinese_and_english_cards(llm, registry, project):
    outline = """# Two languages

## 第 1 章：开头
- **这一章要改变什么**：她决定留下。
- 新出现的东西:一把钥匙。
1. 落在哪 ： 门关上。

## Chapter 2: The Middle
* **what changes:** she learns the truth.
picks up FROM： the same night.
- Ends On: a door closing.

## Chapter 3: The End
The prose of the card, with no fields at all. New ideas: none.
"""
    events = []
    output, = run_write(llm, registry, project, write("outline.md", outline), events=events)
    assert report(output) == (
        "3 recognised.\n"
        "- Chapter 1 is missing: Picks up from (从哪接).\n"
        "- Chapter 2 is missing: New (新出现的东西).\n"
        "- Chapter 3 is missing: What changes (这一章要改变什么), New (新出现的东西), Picks up from (从哪接), "
        "Ends on (落在哪).")
    rule, = [e for e in events if e["type"] == "rule"]
    assert rule == {"type": "rule", "rule": "chapter-cards", "action": "reminded",
                    "detail": "chapter cards: - Chapter 1 is missing: Picks up from (从哪接)."}


def test_no_cards_says_what_the_heading_looks_like(llm, registry, project):
    output, = run_write(llm, registry, project, write("outline.md", "# Story\n\n1. She arrives.\n2. She leaves.\n"))
    assert report(output) == (
        'none recognised.\nGive each chapter a card: a heading "## Chapter N: Title" ("## 第 N 章：标题" in Chinese) '
        "followed by four lines, each starting with its field name and a colon: What changes (这一章要改变什么), "
        "New (新出现的东西), Picks up from (从哪接), Ends on (落在哪).")


def test_similar_cards_at_most_three_pairs_most_alike_first(llm, registry, project):
    same = "许栩发现父亲的借条并决定留下来修好录音机。"
    changes = [same, "唐汀把档案表交给邱禾，自己去仓库。", same, same + "她很犹豫。", same, "林见芹承认保管了录音。"]
    outline = "# Story\n\n" + "\n".join(CARD.format(n=n, title=f"第{n}", change=change, new="无。", start="站房。",
                                                    end="灯灭。") for n, change in enumerate(changes, 1))
    output, = run_write(llm, registry, project, write("outline.md", outline))
    assert report(output) == (
        "6 recognised.\n"
        "- Chapters 1 and 3 set out to do nearly the same thing (What changes).\n"
        "- Chapters 1 and 5 set out to do nearly the same thing (What changes).\n"
        "- Chapters 3 and 5 set out to do nearly the same thing (What changes).")


def test_an_edit_is_checked_and_a_repeated_problem_is_reported_again(llm, registry, project):
    (project / "outline.md").write_text(GOOD, encoding="utf-8")
    broken = ("Edit", {"file_path": "outline.md", "old_string": "- 落在哪：她接过钥匙。\n", "new_string": ""})
    again = ("Edit", {"file_path": "outline.md", "old_string": "- 从哪接：第一天上午，站房。", "new_string": "- 从哪接：第一天。"})
    _, first, second = run_write(llm, registry, project, ("Read", {"file_path": "outline.md"}), broken, again)
    assert report(first) == report(second) == "3 recognised.\n- Chapter 1 is missing: Ends on (落在哪)."
    failed = ("Edit", {"file_path": "outline.md", "old_string": "not in the file", "new_string": "x"})
    other = write("notes.md", "## 第 1 章：x\n")
    llm.requests.clear()
    outputs = run_write(llm, registry, project, ("Read", {"file_path": "outline.md"}), failed, other)
    assert all("Chapter cards" not in output for output in outputs)


def test_chat_checks_an_outline_in_its_work_folder(llm, registry, project, tmp_path):
    llm.add_tool_calls([write("lighthouse/outline.md", "# Lighthouse\n\n## Chapter 1: Light\n- What changes: x\n")])
    llm.add_text("Planned.")
    store = Store(tmp_path / "chat.db")
    assert ChatSession(registry, project, store=store, mode="chat", isolate=False, subtasks=False).run("Plan").success
    store.close()
    output, = tool_outputs(llm)
    assert report(output) == ("1 recognised.\n- Chapter 1 is missing: New (新出现的东西), Picks up from (从哪接), "
                              "Ends on (落在哪).")


def test_switched_off_the_result_is_the_plain_write_result(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    events = []
    output, = run_write(llm, registry, project, write("outline.md", "# Story\n"), events=events)
    assert "Chapter cards" not in output
    assert not [e for e in events if e["type"] == "rule"]
