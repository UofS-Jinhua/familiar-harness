"""A failed page check after which another page check on the same page passed (agent/checks.py ``superseded``).

Measured on a data-analysis run whose ten answers were all right: three page checks, each with an expected value
guessed before the model had seen the page, failed and were followed by a passing check of the same chart with
the value seen. Each had a name of its own, so the failures stayed, the program ran them again at finish, and the
task ended ``failing``.
"""

import pytest

from familiar.agent import Agent
from familiar.agent.checks import PAGE_FAILED, PAGE_PASSED, CheckLog, page_of
from familiar.tools.browser import BROWSER_ENV, find_browser
from familiar.tools.workspace import Workspace

BROWSER = find_browser()  # read at import, before conftest turns ViewPage off
needs_browser = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium on this machine")
FINISH = ("finish", {"success": True, "summary": "done"})


def view(url, expression, expect):
    return {"url": url, "steps": [{"eval": expression, "expect": expect}]}


GUESSED = view("report.html", "JSON.stringify({bars: document.querySelectorAll('rect').length})", '{"bars":28}')
SEEN = view("file:///srv/alice/shop/report.html",
            "JSON.stringify({bars: document.querySelectorAll('#chart rect').length, line: 1})", '{"bars":48,"line":1}')


def page_log(answer=PAGE_PASSED + "\nReport"):
    log = CheckLog()
    log.page = lambda _args: answer
    return log


@pytest.mark.parametrize(("url", "page"), [
    ("report.html", "report.html"), ("./report.html", "report.html"), ("file:///C:/work/Report.html", "report.html"),
    ("http://127.0.0.1:8021/report.html?x=1#top", "report.html"), ("http://localhost:5173/", "index.html"),
    ("http://localhost:5173", "index.html"), ("dist\\index.html", "index.html"),
    ("http://localhost:8000/login", "login"), ("http://localhost:8000/admin/orders/", "admin/orders/index.html"),
    ("http://localhost:8000/#/menu", "index.html#/menu")])
def test_one_page_spelled_several_ways_is_one_page(url, page):
    assert page_of({"url": url}) == page


def test_a_failure_a_later_check_on_the_page_passed_is_not_failing(project):
    log = page_log()
    guessed = log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    assert log.verdict() == "failing"
    seen = log.observe("ViewPage", SEEN, PAGE_PASSED + "\nReport", False)
    assert log.superseded(guessed) and not log.superseded(seen)
    assert log.failing() == [] and log.unresolved() == [guessed]
    assert log.verdict() == "unverified"  # what the first check expected is not proven either
    assert log.unrepeatable_reason(guessed) == "a later check on the same page passed"


def test_finish_does_not_run_a_superseded_failure_again(project):
    log = page_log(PAGE_FAILED + "\nReport")
    guessed = log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    seen = log.observe("ViewPage", SEEN, PAGE_PASSED + "\nReport", False)
    log.wrote()
    assert log.refresh(Workspace(project)) == [seen]
    assert guessed.by == "author" and log.failing() == [seen]  # the passing one failed when run again


def test_a_failure_stays_replaced_when_the_pass_is_run_again_on_later_files(project):
    """The pass that replaced it is run again at finish, after another write, and passes: still replaced."""
    log = page_log(PAGE_PASSED + "\nReport")
    guessed = log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    seen = log.observe("ViewPage", SEEN, PAGE_PASSED + "\nReport", False)
    log.wrote()
    assert log.refresh(Workspace(project)) == [seen] and seen.passed and seen.writes == 1
    assert log.superseded(guessed) and log.failing() == [] and log.verdict() == "unverified"


def test_the_programs_pass_at_finish_replaces_nothing(project):
    """Another page check, out of date, passes when finish runs it again: the author's failure stays failing."""
    log = page_log(PAGE_PASSED + "\nReport")
    seen = log.observe("ViewPage", SEEN, PAGE_PASSED + "\nReport", False)
    log.wrote()
    guessed = log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    assert log.refresh(Workspace(project)) == [seen] and seen.passed and seen.writes == guessed.writes
    assert not log.superseded(guessed) and log.verdict() == "failing"


def test_routes_of_one_app_are_pages_of_their_own(project):
    log = page_log()
    login = log.observe("ViewPage", view("http://localhost:8000/login", "document.title", "Log in"),
                        PAGE_FAILED + "\nShop", False)
    log.observe("ViewPage", view("http://localhost:8000/menu", "document.title", "Menu"), PAGE_PASSED + "\nShop", False)
    log.observe("ViewPage", view("http://localhost:8000/#/cart", "document.title", "Cart"), PAGE_PASSED + "\nShop", False)
    assert not log.superseded(login) and log.verdict() == "failing"


def test_a_regression_the_program_finds_at_finish_is_failing(project):
    """A passed, a write broke it, B on the same page passed, and finish ran A again: that failure is the latest."""
    log = page_log(PAGE_FAILED + "\nReport")
    guessed = log.observe("ViewPage", GUESSED, PAGE_PASSED + "\nReport", False)
    log.wrote()
    log.observe("ViewPage", SEEN, PAGE_PASSED + "\nReport", False)
    assert log.refresh(Workspace(project)) == [guessed] and guessed.passed is False and guessed.by == "program"
    assert not log.superseded(guessed) and log.failing() == [guessed] and log.verdict() == "failing"


def test_a_pass_after_a_write_does_not_cover_a_failure(project):
    """The model changed the page as well as the check: the earlier failure is run again at finish."""
    log = page_log(PAGE_FAILED + "\nReport")
    guessed = log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    log.wrote()
    log.observe("ViewPage", SEEN, PAGE_PASSED + "\nReport", False)
    assert not log.superseded(guessed)
    assert guessed in log.refresh(Workspace(project)) and log.verdict() == "failing"


@pytest.mark.parametrize("later", [
    view("other.html", "document.title", "Report"),  # another page
    None])                                          # nothing after it
def test_a_failure_stays_failing_without_a_later_pass_on_its_page(project, later):
    log = page_log()
    guessed = log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    if later:
        log.observe("ViewPage", later, PAGE_PASSED + "\nReport", False)
    assert not log.superseded(guessed) and log.verdict() == "failing"


def test_a_pass_before_the_failure_does_not_cover_it(project):
    log = page_log()
    log.observe("ViewPage", SEEN, PAGE_PASSED + "\nReport", False)
    guessed = log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    assert not log.superseded(guessed) and log.verdict() == "failing"


def test_a_later_failure_on_the_page_does_not_cover_it(project):
    log = page_log()
    guessed = log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    log.observe("ViewPage", SEEN, PAGE_FAILED + "\nReport", False)
    assert not log.superseded(guessed) and len(log.failing()) == 2


def test_the_same_check_run_again_and_failing_is_failing(project):
    log = page_log()
    log.observe("ViewPage", SEEN, PAGE_PASSED + "\nReport", False)
    log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)
    log.observe("ViewPage", GUESSED, PAGE_FAILED + "\nReport", False)  # replaces the first run, after the pass
    assert log.verdict() == "failing"


PAGE = "<!doctype html><title>Report</title><svg id='chart'><rect/><rect/><rect/></svg>"


def run(llm, registry, project, script):
    for calls in script:
        llm.add_tool_calls(calls if isinstance(calls, list) else [calls])
    agent = Agent(registry, project, approver=lambda *a, **k: True)
    return agent.run("t")


@needs_browser
def test_a_task_whose_guessed_check_was_rewritten_finishes_unverified(llm, registry, project, monkeypatch):
    monkeypatch.setenv(BROWSER_ENV, BROWSER)
    (project / "report.html").write_text(PAGE, encoding="utf-8")
    count = "String(document.querySelectorAll('#chart rect').length)"
    result = run(llm, registry, project, [
        ("ViewPage", view("report.html", count, "28")),
        ("ViewPage", view("report.html", "String(document.querySelectorAll('rect').length)", "3")), FINISH])
    tools = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert tools[0].startswith(PAGE_FAILED) and tools[1].startswith(PAGE_PASSED)
    assert result.success and result.verdict == "unverified" and result.failed_checks == []
    assert len(llm.requests) == 3  # finish was taken at once: nothing was refused


@needs_browser
def test_a_task_that_left_its_page_check_failing_is_refused_at_finish(llm, registry, project, monkeypatch):
    monkeypatch.setenv(BROWSER_ENV, BROWSER)
    (project / "report.html").write_text(PAGE, encoding="utf-8")
    count = "String(document.querySelectorAll('#chart rect').length)"
    result = run(llm, registry, project, [("ViewPage", view("report.html", count, "28")), FINISH, FINISH])
    refusal = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"][-1]
    assert refusal.startswith("Error: finish rejected.")
    assert result.verdict == "failing"
