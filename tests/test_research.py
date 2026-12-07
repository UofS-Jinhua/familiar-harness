"""Research mode: readers per paper, notes in files, citations checked against the paper."""

import threading
import time

import pytest

from conftest import make_pdf
from familiar.agent import ChatSession
from familiar.agent.loop import Agent
from familiar.agent.research import (
    READER_SYSTEM,
    ReaderReport,
    check_citations,
    page_range,
    part_limit,
    parts,
    split_pages,
)
from familiar.models.registry import ModelSpec, Provider, Registry, RoleSpec
from familiar.store import Store
from familiar.tools import Workspace
from familiar.tools.base import ToolError
from familiar.tools.fs import make_fs_tools

PAGE_TWO = "Routing cuts the cost by 40 percent at the same quality."


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "research.db")
    yield s
    s.close()


@pytest.fixture
def registry(llm):
    """A window like the A100's, so a reader gets a paper in one part."""
    return Registry(
        providers={"scripted": Provider(name="scripted", base_url=llm.base_url, max_concurrency=4)},
        models={"test": ModelSpec(name="test", provider="scripted", model_id="test-model", context_length=262_144)},
        roles={"main": RoleSpec(model="test", thinking=True)},
    )


@pytest.fixture
def paper(project):
    path = project / "paper.pdf"
    path.write_bytes(make_pdf(["A Study of Routers", PAGE_TWO, "We conclude that routers help."]))
    return path


def tool_names(request):
    return {t["function"]["name"] for t in request.get("tools", [])}


def first_user_text(request):
    content = next(m for m in request["messages"] if m["role"] == "user")["content"]
    return content if isinstance(content, str) else " ".join(p.get("text", "") for p in content)


NOTES = (
    "### Answer\nRouting saves money [paper.pdf, page 2].\n"
    f'### Quotes\n- "{PAGE_TWO[:-1]}" [paper.pdf, page 2]\n'
)


# ----- the pieces --------------------------------------------------------------


def test_pages_come_from_the_markers_and_parts_keep_whole_pages():
    text = "--- page 1 --- [Figure 1]\nintro\n\n--- page 2 ---\nmethod\n\n--- page 3 ---\nresults"
    pages = split_pages(text)
    assert [p.number for p in pages] == [1, 2, 3]
    assert pages[0].text.startswith("--- page 1 --- [Figure 1]") and pages[2].text.endswith("results")
    assert [[p.number for p in g] for g in parts(pages, 12)] == [[1], [2], [3]]
    assert [[p.number for p in g] for g in parts(pages, 10_000)] == [[1, 2, 3]]
    # A Word document has no page markers: one page 0.
    assert [p.number for p in split_pages("# Title\ntext")] == [0]


def test_a_reader_window_leaves_room_for_its_prompt_and_reply():
    # A 27-page paper is about 27K tokens: it fits a 64K reader, not a 32K one.
    assert part_limit(65_536) > 27_000 > part_limit(32_768)


def test_page_range_gives_the_lines_of_those_pages():
    text = "--- page 1 ---\na\nb\n--- page 2 ---\nc\n--- page 3 ---\nd\ne"
    assert page_range(text, "2") == (4, 2)
    assert page_range(text, "2-3") == (4, 5)
    with pytest.raises(ToolError, match="does not exist"):
        page_range(text, "9")
    with pytest.raises(ToolError, match="page number or a range"):
        page_range(text, "two")


def test_read_gives_the_text_of_one_pdf_page(project, paper):
    read = make_fs_tools(Workspace(project))[0]
    out = read.call({"file_path": "paper.pdf", "pages": "2"})
    assert "--- page 2 ---" in out and "40 percent" in out
    assert "A Study of Routers" not in out and "We conclude" not in out


def test_citations_are_checked_against_the_pages():
    pages = split_pages(f"--- page 1 ---\nTitle\n--- page 2 ---\n{PAGE_TWO}\n--- page 3 ---\nThe end of it all.")
    good = f'- "{PAGE_TWO}" [paper.pdf, page 2]'
    assert "1 found on the cited page" in check_citations(good, "paper.pdf", pages)
    # Punctuation, case and an ellipsis do not matter; the page does.
    loose = '- "routing cuts the cost ... at the same quality" [paper.pdf, p. 2]'
    assert "1 found on the cited page" in check_citations(loose, "paper.pdf", pages)
    moved = check_citations(f'- "{PAGE_TWO}" [paper.pdf, page 3]', "paper.pdf", pages)
    assert "quote is on page 2, but the line cites page 3" in moved
    made_up = check_citations('- "routing doubles the quality of answers" [paper.pdf, page 2]', "paper.pdf", pages)
    assert "quote not found in the document" in made_up
    missing = check_citations("- a claim [paper.pdf, page 12]", "paper.pdf", pages)
    assert "1 to a page that does not exist" in missing
    assert "cite no pages" in check_citations("### Answer\nIt helps.", "paper.pdf", pages)


def test_numbers_section_checks_integers_against_cited_text():
    pages = split_pages("--- page 1 ---\nRouting saved 40 percent for 80 users.\n")
    notes = ("### Numbers\n- 40% for 81 users [test.pdf, page 1]\n"
             "### Limits\n- 99 hypothetical users [test.pdf, page 1]")
    result = check_citations(notes, "test.pdf", pages)
    assert "; 1 number(s) not found on the cited page" in result
    assert "number not found on the cited page: 81 (test.pdf page 1)" in result
    assert "99" not in result


def test_short_citations_count_and_get_the_file_name():
    """Measured: readers name the file once, then write "[page 6, Table 4]" or "[Table 4, pages 6-7]"."""
    from familiar.agent.research import with_file_names

    pages = split_pages(f"--- page 1 ---\nOn the board^10, ours scores 80.5 overall.\n--- page 2 ---\n{PAGE_TWO}")
    notes = (f'- "{PAGE_TWO}" [Table 4, page 2]\n'
             '- "On the board, ours scores 80.5 overall" [pp. 1-2]\n'
             '- the term "residual learning of deep nets" in prose\n'
             '- "plain" nets: the "56-layer" curve is above the "20-layer" one [page 2]\n'
             '- see [13] and [other.pdf, page 1]')
    named = with_file_names(notes, "paper.pdf")
    assert "[paper.pdf, Table 4, page 2]" in named and "[paper.pdf, pp. 1-2]" in named
    assert "[13]" in named and "[other.pdf, page 1]" in named  # not page citations of this paper
    report = check_citations(named, "paper.pdf", pages)
    # The footnote mark in the page text does not hide the quote; the quote without a page is not a problem.
    assert report.startswith("4 citation(s), all to existing pages; 1 name another file; 3 quote(s), 2 found")
    assert "\n-" in report and "residual learning" in report  # it is in no page at all, though


def test_research_writes_only_notes_and_reports(project):
    from familiar.agent.research import WRITABLE_DIRS

    _, write, edit = make_fs_tools(Workspace(project), WRITABLE_DIRS)
    assert "Wrote" in write.call({"file_path": "notes/a.md", "content": "x"})
    assert "Wrote" in write.call({"file_path": "report/summary.md", "content": "x"})
    with pytest.raises(ToolError, match="not under notes/ and report/"):
        write.call({"file_path": "analysis.py", "content": "x"})
    (project / "paper.txt").write_text("text", encoding="utf-8")
    with pytest.raises(ToolError, match="not under notes/"):
        edit.call({"file_path": "paper.txt", "old_string": "text", "new_string": "other"})


# ----- the agents --------------------------------------------------------------


def test_research_mode_has_its_own_prompt_and_tools(llm, registry, project):
    def reader(*args):
        return ReaderReport(True, "", 0, 0, "test")

    first = Agent(registry, project, mode="research", reader=reader, delegate=lambda *a: "")
    second = Agent(registry, project, mode="research", reader=reader, delegate=lambda *a: "")
    coder = Agent(registry, project, delegate=lambda *a: "")
    for agent, task in ((first, "question one"), (second, "question two"), (coder, "fix it")):
        llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
        agent.run(task)
        agent.close()
    research_one, research_two, coding = llm.requests
    system = [r["messages"][0]["content"] for r in llm.requests]
    assert system[0] == system[1] != system[2]  # byte-identical across tasks in one mode
    assert "research mode" in system[0] and "ReadPaper" in system[0]
    assert {"ReadPaper", "Read", "Grep", "Glob", "Write", "Edit", "Bash", "Task"} <= tool_names(research_one)
    assert not {"RunTests", "Plan"} & tool_names(research_one)
    assert {"RunTests", "Plan"} <= tool_names(coding) and "ReadPaper" not in tool_names(coding)
    # Its sub-agents only read: it writes nothing but notes and reports, and only itself.
    task = next(t["function"] for t in research_one["tools"] if t["function"]["name"] == "Task")
    assert "read_only" not in task["parameters"]["properties"]


def test_a_reader_gets_the_paper_and_the_caller_gets_only_the_notes(llm, registry, project, paper, store):
    question = "How much does routing save?"
    llm.add_tool_calls([("ReadPaper", {"file_path": "paper.pdf", "question": question})])
    llm.add_tool_calls([("finish", {"success": True, "summary": NOTES})])  # the reader
    llm.add_tool_calls([("finish", {"success": True, "summary": "40% [paper.pdf, page 2]"})])
    events = []
    chat = ChatSession(registry, project, store=store, isolate=False, mode="research", on_event=events.append)
    assert chat.run(question).success

    main, reading, last = llm.requests
    # The reader: one fixed prompt, Read and Grep, and the whole paper with the question in its first message.
    from familiar.agent.prompts import BOUNDARY_RULE
    assert reading["messages"][0]["content"] == READER_SYSTEM + BOUNDARY_RULE
    assert tool_names(reading) == {"Read", "Grep", "finish"}
    opening = first_user_text(reading)
    assert question in opening and "A Study of Routers" in opening and "We conclude" in opening
    assert "--- page 2 ---" in opening and "[paper.pdf, page N]" in opening
    # The caller gets the notes and the citation check, not the paper.
    result = next(m["content"] for m in last["messages"] if m["role"] == "tool")
    assert "Routing saves money [paper.pdf, page 2]" in result and "A Study of Routers" not in result
    assert "1 quote(s), 1 found on the cited page" in result
    # The notes are in a file, with the question and the check.
    saved = (project / "notes" / "paper.md").read_text(encoding="utf-8")
    assert saved.startswith("# Notes: paper.pdf") and f"## Question: {question}" in saved
    assert "Routing saves money" in saved and "**Citation check:** 3 citation(s)" not in saved
    assert "**Citation check:**" in saved
    # The reader's run is a sub-task of the caller's.
    started = next(e for e in events if e["type"] == "subtask_start")
    assert started["headline"] == "Read paper.pdf" and started["document"] == "paper.pdf"
    [parent] = store.tasks(chat.chat_id)
    [child] = store.tasks(chat.chat_id, parent_id=parent.id)
    assert child.task == f"Read paper.pdf: {question}"

    # The same question in the next task of the chat reads nothing again: the notes are in the file.
    llm.add_tool_calls([("ReadPaper", {"file_path": "paper.pdf", "question": question})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "40% again"})])
    assert chat.run("and once more?").success
    assert len(llm.requests) == 5  # two for the caller, none for a reader
    assert "saved earlier" in next(m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool")


def test_notes_written_as_a_reply_are_taken_as_they_are(llm, registry, project, paper, store):
    """Nudging a reader into finish would have it write all of its notes a second time."""
    llm.add_tool_calls([("ReadPaper", {"file_path": "paper.pdf", "question": "savings?"})])
    llm.add_text(NOTES * 3)  # the reader answers in text, not with finish
    llm.add_tool_calls([("finish", {"success": True, "summary": "40%"})])
    chat = ChatSession(registry, project, store=store, isolate=False, mode="research")
    assert chat.run("savings?").success
    assert len(llm.requests) == 3  # no nudge, no second reply from the reader
    assert "Routing saves money" in (project / "notes" / "paper.md").read_text(encoding="utf-8")


def test_readers_use_their_own_role_when_there_is_one(llm, registry, project, paper, store):
    registry.models["other"] = ModelSpec(name="other", provider="scripted", model_id="reader-model",
                                         context_length=262_144)
    registry.roles["reader"] = RoleSpec(model="other", thinking=False)
    llm.add_tool_calls([("ReadPaper", {"file_path": "paper.pdf", "question": "savings?"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": NOTES})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "40%"})])
    assert ChatSession(registry, project, store=store, isolate=False, mode="research").run("savings?").success
    assert [r["model"] for r in llm.requests] == ["test-model", "reader-model", "test-model"]


def test_a_paper_too_long_for_one_reader_is_read_in_parts(llm, registry, project, store):
    registry.models["test"].max_subtask_context = 26_500  # room for about 4.4K tokens of paper per reader
    body = "Sentence about routers and their costs. " * 150  # about 1,900 tokens a page
    (project / "long.txt").write_text(
        "".join(f"--- page {n} ---\nPage {n} starts here. {body}\n" for n in range(1, 5)), encoding="utf-8")
    llm.add_tool_calls([("ReadPaper", {"file_path": "long.txt", "question": "what about costs?"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": '"Page 1 starts here. Sentence" [long.txt, page 1]'})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "costs fall [long.txt, page 3]"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    chat = ChatSession(registry, project, store=store, isolate=False, mode="research")
    assert chat.run("what about costs?").success

    first, second = (first_user_text(r) for r in llm.requests[1:3])
    assert "part 1 of 2 (pages 1-2)" in first and "Page 2 starts" in first and "Page 3 starts" not in first
    assert "long.txt: 4 pages, part 2 of 2 (pages 3-4)" in second
    assert "Page 1 starts" not in second.split("<document")[1]
    # The second reader sees the first one's notes.
    assert "Notes on the earlier pages" in second and "[long.txt, page 1]" in second
    saved = (project / "notes" / "long.md").read_text(encoding="utf-8")
    assert "#### Pages 1-2" in saved and "#### Pages 3-4" in saved and "1 found on the cited page" in saved


def test_readers_of_one_turn_run_together_on_a_model_that_allows_it(llm, registry, project):
    registry.models["test"].max_parallel_subtasks = 3
    for name in ("a", "b", "c"):
        (project / f"{name}.txt").write_text(f"--- page 1 ---\nPaper {name}.", encoding="utf-8")
    llm.add_tool_calls([("ReadPaper", {"file_path": f"{n}.txt", "question": "q"}) for n in ("a", "b", "c")])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    runs, lock = [], threading.Lock()

    def reader(document, question, opening, headline, budget):
        started = time.monotonic()
        time.sleep(0.3)
        with lock:
            runs.append((document, started, time.monotonic(), budget))
        return ReaderReport(True, f"notes on {document} [{document}, page 1]", 1, 100, "test")

    agent = Agent(registry, project, mode="research", reader=reader)
    assert agent.run("compare a, b and c").success
    agent.close()
    runs.sort(key=lambda r: r[1])
    assert len(runs) == 3 and all(later[1] < earlier[2] for earlier, later in zip(runs, runs[1:]))
    # They share the room: each gets a third of what is left of the 262K window.
    assert {r[3] for r in runs} == {(262_144 - 120 - int(0.25 * 262_144)) // 3}
    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert [r.split(" (")[0] for r in results] == ["Notes on a.txt", "Notes on b.txt", "Notes on c.txt"]


# ----- eyes for a text-only model --------------------------------------------


@pytest.fixture
def two_models(llm):
    """A text-only main model (DeepSeek, say) and a local vision model."""
    provider = Provider(name="scripted", base_url=llm.base_url)
    return Registry(
        providers={"scripted": provider},
        models={"text": ModelSpec(name="text", provider="scripted", model_id="text-model", context_length=65_536),
                "eye": ModelSpec(name="eye", provider="scripted", model_id="eye-model", context_length=65_536,
                                 vision=True)},
        roles={"main": RoleSpec(model="text"), "vision": RoleSpec(model="eye")},
    )


def test_a_page_a_text_only_model_cannot_see_is_described_by_a_vision_model(llm, two_models, project, paper):
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "page_number": 2})])
    llm.add_text("A bar chart: cost falls from 10 to 6 dollars.")  # the vision model's description
    llm.add_tool_calls([("finish", {"success": True, "summary": "cost falls"})])
    events = []
    agent = Agent(two_models, project, on_event=events.append)
    assert agent.run("what does page 2 show?").success
    agent.close()

    main, looking, last = llm.requests
    assert looking["model"] == "eye-model" and "tools" not in looking
    parts = looking["messages"][0]["content"]
    assert parts[1]["type"] == "image_url" and "paper.pdf, page 2" in parts[0]["text"]
    result = next(m["content"] for m in last["messages"] if m["role"] == "tool")
    assert "eye looked at it" in result and "cost falls from 10 to 6" in result
    assert "image_url" not in str(last["messages"])  # the conversation stays text
    assert any("eye described the image for text" in e.get("text", "") for e in events if e["type"] == "notice")


def test_an_image_is_described_once(llm, two_models, project, paper):
    """Looking again at the same page gets the same description, not another request."""
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "page_number": 2})])
    llm.add_text("A bar chart: cost falls from 10 to 6 dollars.")
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "page_number": 2})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "cost falls"})])
    agent = Agent(two_models, project)
    assert agent.run("what does page 2 show?").success
    agent.close()
    assert [r["model"] for r in llm.requests] == ["text-model", "eye-model", "text-model", "text-model"]
    again = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"][-1]
    assert "cost falls from 10 to 6" in again and "described before" in again


def test_without_a_vision_model_the_image_is_only_announced(llm, two_models, project, paper):
    del two_models.roles["vision"]
    two_models.models["eye"].vision = False
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "page_number": 2})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "cannot see"})])
    agent = Agent(two_models, project)
    assert agent.run("what does page 2 show?").success
    agent.close()
    assert len(llm.requests) == 2
    result = next(m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool")
    assert "cannot view images, so it is not shown" in result
