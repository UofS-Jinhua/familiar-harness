"""The evidence the program records for a finished answer."""

from contextlib import closing
import hashlib
import json

import pytest

from conftest import make_pdf
from familiar.agent import ChatSession
from familiar.agent.citation_review import REVIEW_SYSTEM
from familiar.agent.research import citation_samples, check_answer, check_numbers, document_pages, documents_index, save_notes
from familiar.agent.taint import WebSources
from familiar.models.registry import ModelSpec, Provider, RoleSpec
from familiar.store import Store
from familiar.tools.web import WebSettings
from tests.test_docxtext import make_docx
from tests.test_tainted_egress import site

QUOTE = "A larger sample reduced error"
UNREAD_URL = "https://docs.example.org/b"


@pytest.fixture
def papers(project):
    paths = [project / name for name in ("paper.pdf", "other.pdf")]
    paths[0].write_bytes(make_pdf(["First Study", QUOTE, "A second experiment", "Future work"]))
    paths[1].write_bytes(make_pdf(["Second Study", "This method is much more stable"]))
    return paths


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "citations.db")) as value:
        yield value


def session(registry, project, store, mode="research", **options):
    return ChatSession(registry, project, store=store, mode=mode, isolate=False,
                       model_commit_messages=False, **options)


def finish(llm, summary, success=True):
    llm.add_tool_calls([("finish", {"success": success, "summary": summary})])


def refusals(store, chat):
    return [event for event in store.events(chat.task_id)
            if event["type"] == "rule" and event["rule"] == "citations"]


def test_answer_checks_quotes_against_each_lines_cited_documents(papers):
    documents = {path.name: document_pages(path) for path in papers}
    check = check_answer(
        f'"{QUOTE}" [PAPER.PDF，第 2 页]\n'
        '"This method is much more stable" [other.pdf；page 2]\n'
        f'"{QUOTE}" [paper.pdf, page 1]\n'
        '"An unknown claim appears here" [other.pdf, page 1]\n'
        'An impossible page [paper.pdf, page 99]', documents)
    assert check.citations == 5
    assert check.documents == ["PAPER.PDF", "other.pdf"]
    assert len(check.problems) == 3
    assert "quote is on page 2 of PAPER.PDF" in check.problems[0]
    assert "quote not found in the document" in check.problems[1]
    assert "cites page 99, which does not exist" in check.problems[2]


def test_answer_infers_a_document_only_when_one_is_named(papers):
    documents = {path.name: document_pages(path) for path in papers}
    text = f'Description [paper.pdf, 第1-2页].\n"{QUOTE}" [page 2].'
    assert not check_answer(text, documents).problems
    check = check_answer(text + "\n[other.pdf, page 1]", documents)
    assert check.citations == 3
    assert "cites page 2 without naming the document" in check.problems[0]


def test_compact_pages_in_a_multi_document_table_require_inline_document_names(papers):
    documents = {path.name: document_pages(path) for path in papers}
    answer = (
        "| Metric | First (paper.pdf) | Second (other.pdf) |\n"
        "|---|---|---|\n"
        "| Outcome | lower [p2] | stable [p2] |\n"
        f'Also: "{QUOTE}" [paper.pdf, p2]. See [appendix-p3.pdf].'
    )
    check = check_answer(answer, documents)
    assert check.citations == 3
    assert check.problems == ["cites page 2 without naming the document: | Outcome | lower [p2] | stable [p2] |"]


def test_a_chinese_translation_with_english_terms_is_not_a_literal_quotation(papers):
    documents = {path.name: document_pages(path) for path in papers}
    sentence = '“更大的样本减少了 error，在 large sample size 的情况下更稳定”[paper.pdf, page 2]。'
    assert check_answer(sentence, documents).problems == []
    assert citation_samples([sentence], documents)[0][0] == sentence


def test_finish_records_ambiguous_and_missing_files(llm, registry, project, papers, store):
    for folder in ("one", "two", "notes", "report", ".git", ".la-worktrees"):
        (project / folder).mkdir()
        (project / folder / "duplicate.pdf").write_bytes(papers[0].read_bytes())
    finish(llm, "[duplicate.pdf, p. 1] [missing.pdf, p. 1] [one/duplicate.pdf, p. 1]", success=False)
    chat = session(registry, project, store)
    result = chat.run("Check these papers.")
    assert result.citations["problems"] == [
        "duplicate.pdf matches 2 files; cite it by its path",
        "cites missing.pdf, which is not in the working directory",
    ]
    assert result.citations["unread_pages"] == ["one/duplicate.pdf page 1"]
    assert not refusals(store, chat)


def test_notes_and_read_ranges_cover_only_pages_someone_read(llm, registry, project, papers, store):
    (project / "notes").mkdir()
    (project / "notes" / "paper.md").write_text(
        "[paper.pdf, page 1]\n[other.pdf, page 4]", encoding="utf-8")
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "pages": "2-3"})])
    finish(llm, "[paper.pdf, pages 1-4]", success=False)
    result = session(registry, project, store).run("Compare the methods.")
    assert result.citations["unread_pages"] == ["paper.pdf page 4"]


def test_finish_refuses_once_and_persists_the_last_citation_report(llm, registry, project, papers, store):
    answer = "Claim [paper.pdf, page 91]"
    finish(llm, answer)
    finish(llm, answer)
    chat = session(registry, project, store)
    result = chat.run("Review the papers.")
    assert result.success and result.verdict == "citation problems"
    assert result.citations["problems"] == [f"cites page 91, which does not exist: {answer}"]
    assert len(refusals(store, chat)) == 1
    assert any("cites page 91, which does not exist" in m["content"] for m in llm.requests[-1]["messages"]
               if m["role"] == "tool")
    event = [e for e in store.events(chat.task_id) if e["type"] == "finish"][-1]
    assert event["citations"] == result.citations
    assert store.tasks(chat.chat_id)[-1].verdict == "citation problems"


def test_a_second_finish_is_checked_again(llm, registry, project, papers, store):
    finish(llm, "[paper.pdf, page 91]")
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "pages": "2"})])
    finish(llm, f'"{QUOTE}" [paper.pdf, page 2]')
    result = session(registry, project, store).run("Review the papers.")
    assert result.verdict == "cited"
    assert not result.citations["problems"] and not result.citations["unread_pages"]


@pytest.mark.parametrize("with_citation", [True, False])
def test_good_and_uncited_answers_pass_on_first_finish(llm, registry, project, papers, store, with_citation):
    if with_citation:
        llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "page_number": 2})])
    finish(llm, "[paper.pdf, page 2]" if with_citation else "No relevant evidence.")
    chat = session(registry, project, store)
    result = chat.run("Review the papers.")
    assert result.success and result.verdict == ("cited" if with_citation else "uncited")
    assert not refusals(store, chat)


def test_a_diagram_label_is_not_a_page_citation(llm, registry, project, papers, store):
    # Measured: a ```mermaid node "Grove p5: 17.6%" in a summary was refused as a page without a document.
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "page_number": 2})])
    finish(llm, '```mermaid\nflowchart LR\n  A["First p3: 17.6%"] --> B["Second p1"]\n```\n'
                "Error fell with the sample [paper.pdf, page 2].")
    chat = session(registry, project, store)
    result = chat.run("Review the papers.")
    assert result.verdict == "cited" and result.citations["citations"] == 1
    assert not refusals(store, chat)


def test_a_written_report_is_checked(llm, registry, project, papers, store):
    llm.add_tool_calls([("Write", {"file_path": "report/answer.md", "content": "[paper.pdf, page 99]"})])
    finish(llm, "See report/answer.md.")
    finish(llm, "See report/answer.md.")
    chat = session(registry, project, store)
    result = chat.run("Write a report.")
    assert result.verdict == "citation problems"
    assert len(refusals(store, chat)) == 1
    assert any("(and report/answer.md)" in m["content"] for m in llm.requests[-1]["messages"]
               if m["role"] == "tool")


def test_web_sources_alias_redirects_and_ignore_code_and_unread_local_urls():
    sources = WebSources()
    sources.read("http://www.example.org/old/", "https://example.org/final/?kind=a")
    sources.read("https://example.org/final/?kind=a", "https://example.org/latest")
    assert sources.check([
        "[read](https://example.org/old#point) and https://EXAMPLE.org/final?kind=a。\n"
        "https://example.org/latest and http://localhost:8000 and `https://example.org/code`\n"
        "```text\nhttps://example.org/more-code\n```\n"
        "https://example.org/final?kind=b"
    ], set()) == (1, 1, ["https://example.org/final?kind=b"])


def test_web_fetch_counts_but_search_and_user_links_do_not(llm, registry, project, store, site, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "citations")
    llm.add_tool_calls([("WebSearch", {"query": "project"})])
    llm.add_tool_calls([("WebFetch", {"url": site.url})])
    searched = "https://example.org/project"
    supplied = "https://example.org/supplied"
    answer = f"[read]({site.url}/). [search]({searched}). {UNREAD_URL}； {supplied}/#from-user"
    finish(llm, answer)
    finish(llm, answer)
    chat = session(registry, project, store, web=WebSettings(search="searxng", url=site.url + "/search",
                                                             allow_hosts=["127.0.0.1"]))
    result = chat.run(f"Look up the project, and mention {supplied}.")
    assert result.verdict == "citation problems"
    assert (result.citations["web_read"], result.citations["web_cited"]) == (1, 1)
    assert result.citations["web_unread"] == [searched, UNREAD_URL]
    assert len(refusals(store, chat)) == 1
    assert any(UNREAD_URL in m["content"] and "a search result is not reading" in m["content"]
               for m in llm.requests[-1]["messages"] if m["role"] == "tool")


def test_subagent_fetch_counts_as_the_main_tasks_source(llm, registry, project, store, site):
    registry.models["test"].context_length = 120_000
    llm.add_tool_calls([("Task", {"instructions": "Read the project website", "read_only": True})])
    llm.add_tool_calls([("WebFetch", {"url": site.url})])
    finish(llm, "Project documentation read.")
    finish(llm, f"The project documentation is at {site.url}.")
    result = session(registry, project, store, mode="code",
                     web=WebSettings(allow_hosts=["127.0.0.1"])).run("Find the documentation for the project.")
    assert result.verdict == "n/a"
    assert (result.citations["web_read"], result.citations["web_cited"]) == (1, 1)


def test_code_does_not_check_urls_without_a_fetch(llm, registry, project, store):
    finish(llm, f"Old docs are at {UNREAD_URL}")
    result = session(registry, project, store, mode="code").run("Describe this project.")
    assert result.verdict == "n/a" and result.citations == {}


def test_chat_checks_web_sources_in_ordinary_text_replies(llm, registry, project, store, site):
    llm.add_tool_calls([("WebFetch", {"url": site.url})])
    llm.add_text(f"Here are two sources: {site.url} and {UNREAD_URL}")
    llm.add_text(f"Here is the source: {site.url}")
    chat = session(registry, project, store, mode="chat", web=WebSettings(allow_hosts=["127.0.0.1"]))
    result = chat.run("Tell me about this project.")
    assert len(refusals(store, chat)) == 1
    assert result.verdict == "n/a"
    assert result.citations["web_cited"] == 1 and not result.citations["web_unread"]


def test_citation_rule_can_be_disabled(llm, registry, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    finish(llm, "[missing.pdf, page 2]")
    chat = session(registry, project, store)
    result = chat.run("Review the papers.")
    assert result.success and result.verdict == "n/a" and result.citations == {}
    assert not refusals(store, chat)


def test_research_system_prompt_is_identical_across_tasks(llm, registry, project, papers, store):
    chat = session(registry, project, store)
    for task in ("Review one study.", "Compare the studies."):
        finish(llm, "There are no citations to check.")
        assert chat.run(task).success
    first, second = (r["messages"][0]["content"].encode("utf-8") for r in llm.requests)
    assert first == second
    assert b"Use Glob only for other files." in first.split(b"<reading>", 1)[1]


def test_numbers_keep_decimal_boundaries_and_normalize_commas_and_percent_signs():
    claim = "An accuracy of 76.1, gain of 40%, and 1,234 samples [paper.pdf, page 96.1]"
    assert check_numbers(claim, "Across 1234 samples, accuracy was 76.1 and gain was 40 %.") == []
    assert check_numbers(claim, "176.1 and 76.12; 40; 1,234") == ["76.1"]
    assert check_numbers("Rate of 40％.", "40%") == []
    assert check_numbers("Reported 76.1,40% on the same line.", "40%") == ["76.1"]


def test_unmatched_numbers_are_advice_and_do_not_change_the_verdict(llm, registry, project, papers, store):
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "pages": "2"})])
    finish(llm, "The error changed by 76.1% [paper.pdf, page 2].")
    chat = session(registry, project, store)
    result = chat.run("Compare the papers.")
    assert result.verdict == "cited" and result.success
    assert result.citations["numbers_unmatched"] == ["76.1% (paper.pdf page 2)"]
    assert not refusals(store, chat)


def add_notes(project, paper):
    digest = hashlib.sha256(paper.read_bytes()).hexdigest()[:12]
    save_notes(project / "notes" / "paper.md", paper.name, 4, "Which method?", digest, "test", "1 part",
               "A larger sample [paper.pdf, page 2].")


def test_documents_index_lists_titles_pagination_and_current_notes(project, papers, isolated_home):
    add_notes(project, papers[0])
    (project / "method.docx").write_bytes(make_docx())
    for folder in ("notes", "report", "node_modules", ".git", ".hidden", ".la-worktrees"):
        (project / folder).mkdir(exist_ok=True)
        (project / folder / "excluded.pdf").write_bytes(make_pdf(["Not listed"]))
    first = documents_index(project)
    assert "- method.docx — Placeholder report · no notes" in first
    assert "- other.pdf — Second Study · 2 pages · no notes" in first
    assert "- paper.pdf — First Study · 4 pages · notes: 1 question(s)" in first
    assert "excluded.pdf" not in first
    cache = isolated_home / "cache" / "documents.json"
    previous = cache.read_text(encoding="utf-8")
    saved = json.loads(previous)[str(project.resolve())]
    assert {info["title"] for info in saved.values()} == {"Placeholder report", "First Study", "Second Study"}
    assert documents_index(project) == first and cache.read_text(encoding="utf-8") == previous
    papers[0].write_bytes(make_pdf(["First Study, revised", QUOTE]))
    newer = documents_index(project)
    assert "First Study, revised · 2 pages · notes on an older version" in newer
    cache.write_text('{"corrupt": ["wrong shape"]}', encoding="utf-8")
    assert documents_index(project) == newer


def test_a_long_document_index_falls_back_to_paths_then_limits_the_list(project):
    for index in range(36):
        (project / f"study-{index:02}.pdf").write_bytes(make_pdf(["A longer research document title with enough words"]))
    short = documents_index(project)
    assert "- study-00.pdf" in short and "- study-35.pdf" in short
    assert " · no notes" not in short
    for index in range(36, 72):
        name = f"study-{index:02}-" + "long-name-" * 9 + ".pdf"
        (project / name).write_bytes(make_pdf(["A longer research document title with enough words"]))
    bounded = documents_index(project)
    assert len(bounded) <= 3000 and " more documents; Glob **/*.pdf)" in bounded
    shown = sum(line.startswith("- ") for line in bounded.splitlines())
    assert bounded.endswith(f"({72 - shown} more documents; Glob **/*.pdf)")


@pytest.mark.parametrize("setting", ["document-list", "off"])
def test_documents_are_in_the_first_user_message_before_notes(llm, registry, project, papers, store, monkeypatch,
                                                             setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    add_notes(project, papers[0])
    finish(llm, "Done.")
    assert session(registry, project, store).run("Review the papers.").success
    system, user = (message["content"] for message in llm.requests[0]["messages"][:2])
    if setting == "off":
        assert "Documents in the working directory" not in user
        assert "Find the documents with Glob" in system
    else:
        assert user.index("Documents in the working directory") < user.index("Notes already in notes/")
        assert "First Study · 4 pages" in user
        assert "Use Glob only for other files." in system


def cloud_reviewer(registry, llm):
    registry.providers["review-cloud"] = Provider(name="review-cloud", base_url=llm.base_url, local=False)
    registry.models["reviewer"] = ModelSpec(name="reviewer", provider="review-cloud", model_id="review-model",
                                           price_input=1, price_output=2)
    registry.roles["reviewer"] = RoleSpec(model="reviewer", thinking=False)


def reviewer_requests(llm):
    return [request for request in llm.requests if request["messages"][0]["content"] == REVIEW_SYSTEM]


def test_samples_only_cited_paraphrases_with_resolved_pages(papers):
    documents = {path.name: document_pages(path) for path in papers}
    samples = citation_samples([
        f'"{QUOTE}" [paper.pdf, p. 2]. This study used a large sample [paper.pdf, p. 2].\n'
        '这是转述[other.pdf，第2页]。另一句 [missing.pdf, page 1]！\n'
        '- First sentence. Keep this whole list item [paper.pdf, page 2] [other.pdf, page 2].\n'
        'A wrong page [paper.pdf, page 100].'
    ], documents)
    assert len(samples) == 3
    assert samples[0][0] == "This study used a large sample [paper.pdf, p. 2]."
    assert samples[1][0] == "这是转述[other.pdf，第2页]。"
    assert samples[2][0].startswith("- First sentence. Keep this whole list item")
    assert QUOTE in samples[2][1] and "This method is much more stable" in samples[2][1]


def test_cloud_review_refuses_once_and_accounts_for_its_single_round(llm, registry, project, papers, store):
    cloud_reviewer(registry, llm)
    answer = "Sample size increased the error [paper.pdf, page 2]."
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "pages": "2"})])
    finish(llm, answer)
    llm.add_text("NOT SUPPORTED: The larger sample reduced error.")
    finish(llm, answer)
    chat = session(registry, project, store)
    result = chat.run("Compare the papers.")
    assert result.success and result.verdict == "citation problems"
    assert len(refusals(store, chat)) == 1
    review = result.citations["review"]
    assert review["model"] == "reviewer" and review["checked"] == 1 and review["unclear"] == 0
    assert review["unsupported"] == [answer + " — The larger sample reduced error."]
    assert review["cost"] == pytest.approx(result.cost) and result.cost > 0 and review["tokens"] > 0
    assert result.total_tokens > review["tokens"]
    request, = reviewer_requests(llm)
    assert "tools" not in request
    assert answer in request["messages"][1]["content"] and QUOTE in request["messages"][1]["content"]
    assert any(answer in m["content"] and "Sentences the cited page does not support" in m["content"]
               for m in llm.requests[-1]["messages"] if m["role"] == "tool")
    event, = [e for e in store.events(chat.task_id) if e["type"] == "citation_review"]
    assert event["checked"] == 1 and event["unsupported"] == 1 and event["cost"] == review["cost"]


def test_corrected_answer_keeps_the_review_usage_without_showing_a_replaced_claim(llm, registry, project, papers, store):
    cloud_reviewer(registry, llm)
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "pages": "2"})])
    finish(llm, "Sample size increased the error [paper.pdf, page 2].")
    llm.add_text("NOT SUPPORTED: The larger sample reduced error.")
    finish(llm, "Sample size reduced the error [paper.pdf, page 2].")
    chat = session(registry, project, store)
    result = chat.run("Compare the papers.")
    assert result.success and result.verdict == "cited"
    assert len(reviewer_requests(llm)) == 1 and len(refusals(store, chat)) == 1
    assert result.citations["review"]["checked"] == 1 and result.citations["review"]["unsupported"] == []
    (event,) = [e for e in store.events(chat.task_id) if e["type"] == "citation_review"]
    assert event["unsupported"] == 1


@pytest.mark.parametrize("cloud", [False, True])
def test_citation_review_needs_both_a_cloud_reviewer_and_the_feature(llm, registry, project, papers, store,
                                                               monkeypatch, cloud):
    if cloud:
        cloud_reviewer(registry, llm)
        monkeypatch.setenv("FAMILIAR_RULES", "citations")
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "pages": "2"})])
    finish(llm, "The method was effective [paper.pdf, page 2].")
    result = session(registry, project, store).run("Compare the papers.")
    assert result.verdict == "cited" and result.citations["review"] is None
    assert not reviewer_requests(llm)


def test_review_caps_the_sample_and_treats_an_unparseable_reply_as_unclear(llm, registry, project, papers, store):
    cloud_reviewer(registry, llm)
    llm.add_tool_calls([("Read", {"file_path": "paper.pdf", "pages": "2"})])
    answer = "\n".join(f"- Finding number {index} [paper.pdf, page 2]." for index in range(13))
    finish(llm, answer)
    for index in range(12):
        llm.add_text("I cannot check this." if index == 0 else "SUPPORTED")
    result = session(registry, project, store).run("List the findings.")
    report = result.citations["review"]
    assert result.verdict == "cited"
    assert report["checked"] == 12 and report["skipped"] == 1 and report["unclear"] == 1
    assert not report["unsupported"]
    checked = {request["messages"][1]["content"].splitlines()[1] for request in reviewer_requests(llm)}
    assert checked == set(answer.splitlines()[:12])
