"""DeepSeek's Search and Fetch APIs: a backend of their own, or a paid fallback that asks first."""

import threading

import pytest
from starlette.testclient import TestClient
from test_web_tools import TheWeb

from familiar.config import read_secrets, save_secret
from familiar.server import create_app
from familiar.server.runner import Approvals
from familiar.store import Store
from familiar.tools import web as web_module
from familiar.tools.base import ToolError
from familiar.tools.web import (
    DEFAULT_URLS,
    PAID_WEB,
    WebSettings,
    make_web_tools,
    search,
)


@pytest.fixture
def web(monkeypatch, isolated_home):
    the_web = TheWeb()
    monkeypatch.setitem(DEFAULT_URLS, "deepseek", f"{the_web.url}/ds/search")
    monkeypatch.setattr(web_module, "DEEPSEEK_FETCH", f"{the_web.url}/ds/fetch")
    save_secret("DEEPSEEK_API_KEY", "ds-key")
    yield the_web
    the_web.close()


class Asked:
    """An approver that answers *allow* and keeps what it was asked."""

    def __init__(self, allow: bool):
        self.allow = allow
        self.questions: list[tuple[str, str, str]] = []

    def __call__(self, what: str, reason: str, kind: str = "command") -> bool:
        self.questions.append((what, reason, kind))
        return self.allow


def tools(settings, approver=None):
    return {t.name: t for t in make_web_tools(settings, approver)}


def deepseek_calls(web) -> int:
    return web.hits.get("/ds/search", 0) + web.hits.get("/ds/fetch", 0)


def test_deepseek_as_the_search_service(web):
    results = search(WebSettings(search="deepseek"), "draft models", 2)
    assert [(r.title, r.snippet) for r in results] == [("DeepSeek 1: draft models", "summary 1"),
                                                       ("DeepSeek 2: draft models", "summary 2")]
    assert WebSettings(search="deepseek").key_env == "DEEPSEEK_API_KEY"


def test_without_the_fallback_nothing_is_asked_or_spent(web):
    asked = Asked(True)
    text = tools(WebSettings(url=f"{web.url}/one/"), asked)["WebSearch"].call({"query": "speculative decoding"})
    assert text.startswith("1. Speculative decoding guide") and "2." not in text
    assert asked.questions == [] and deepseek_calls(web) == 0


def test_too_few_results_ask_then_add_deepseeks(web):
    asked = Asked(True)
    settings = WebSettings(url=f"{web.url}/one/", fallback="deepseek")
    text = tools(settings, asked)["WebSearch"].call({"query": "speculative decoding"})

    [(what, reason, kind)] = asked.questions
    assert kind == PAID_WEB and what == "DeepSeek Search: speculative decoding"
    assert "duckduckgo found 1 result" in reason and "US$0.75" in reason
    lines = text.splitlines()
    assert lines[0] == "(duckduckgo found 1 result, so DeepSeek Search was asked as well)"
    assert lines[1] == "1. Speculative decoding guide"  # the free result first, then DeepSeek's
    assert "DeepSeek 1: speculative decoding" in text and "Same as DuckDuckGo" not in text  # no duplicate


def test_a_refused_or_rate_limited_search_falls_back(web):
    text = tools(WebSettings(url=f"{web.url}/busy/", fallback="deepseek"), Asked(True))["WebSearch"].call({"query": "q"})
    assert "duckduckgo failed (DuckDuckGo answered HTTP 429)" in text and "DeepSeek 1: q" in text


def test_a_no_keeps_it_free(web):
    asked = Asked(False)
    search_tool = tools(WebSettings(url=f"{web.url}/one/", fallback="deepseek"), asked)["WebSearch"]
    assert search_tool.call({"query": "speculative decoding"}).startswith("1. Speculative decoding guide")
    busy = tools(WebSettings(url=f"{web.url}/busy/", fallback="deepseek"), asked)["WebSearch"]
    with pytest.raises(ToolError, match="HTTP 429"):
        busy.call({"query": "q"})
    assert deepseek_calls(web) == 0


def test_no_key_or_nobody_to_ask_means_no_fallback(web):
    settings = WebSettings(url=f"{web.url}/one/", fallback="deepseek")
    tools(settings, None)["WebSearch"].call({"query": "q"})  # an unattended run: nobody could say yes
    save_secret("DEEPSEEK_API_KEY", "")
    asked = Asked(True)
    tools(settings, asked)["WebSearch"].call({"query": "q"})
    assert asked.questions == [] and deepseek_calls(web) == 0


def test_a_page_that_needs_javascript_or_cannot_be_fetched_is_read_by_deepseek(web):
    asked = Asked(True)
    fetch = tools(WebSettings(fallback="deepseek"), asked)["WebFetch"]

    text = fetch.call({"url": f"{web.url}/app"})
    assert text.startswith("Rendered (read by DeepSeek Fetch: the page has no readable text without JavaScript)")
    assert f"the text of {web.url}/app" in text
    assert f"the text of {web.url}/nothing" in fetch.call({"url": f"{web.url}/nothing"})  # a 404 at home
    assert [kind for _, _, kind in asked.questions] == [PAID_WEB, PAID_WEB]

    with pytest.raises(ToolError, match="image/png"):  # the wrong kind of file is not a failure to fetch
        fetch.call({"url": f"{web.url}/logo.png"})
    assert web.hits["/ds/fetch"] == 2
    assert "Rendered" not in tools(WebSettings(fallback="deepseek"), Asked(False))["WebFetch"].call(
        {"url": f"{web.url}/app"})


def test_the_server_asks_once_per_task_even_from_parallel_sub_agents():
    published = []
    approvals = Approvals(published.append)

    def answer():
        while not any(e["type"] == "approval_request" for e in published):
            threading.Event().wait(0.01)
        request = next(e for e in published if e["type"] == "approval_request")
        assert request["kind"] == PAID_WEB
        approvals.answer(request["id"], True)

    threading.Thread(target=answer, daemon=True).start()
    results = []
    askers = [threading.Thread(target=lambda: results.append(approvals.ask("DeepSeek Search: q", "is paid", kind=PAID_WEB)))
              for _ in range(3)]
    for t in askers:
        t.start()
    for t in askers:
        t.join(5)
    assert results == [True, True, True]
    assert sum(e["type"] == "approval_request" for e in published) == 1

    approvals.forget()  # the next task asks again (and this time nobody answers before Stop)
    threading.Thread(target=lambda: (threading.Event().wait(0.2), approvals.deny_all()), daemon=True).start()
    assert approvals.ask("DeepSeek Search: q", "is paid", kind=PAID_WEB) is False
    assert sum(e["type"] == "approval_request" for e in published) == 2


def test_the_key_is_hidden_from_commands_and_stored_from_the_settings_page(web, tmp_path):
    assert WebSettings(fallback="deepseek").secret_envs == {"DEEPSEEK_API_KEY"}
    assert WebSettings(search="brave", fallback="deepseek").secret_envs == {"BRAVE_API_KEY", "DEEPSEEK_API_KEY"}
    assert WebSettings().secret_envs == set()

    save_secret("DEEPSEEK_API_KEY", "")
    store = Store(tmp_path / "ui.db")
    auth = {"Authorization": "Bearer t0ken"}
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        saved = client.put("/api/web", headers=auth, json={"search": "duckduckgo", "fallback": "deepseek",
                                                           "deepseek_key": "ds-key"})
        assert saved.status_code == 200 and saved.json()["fallback"] == "deepseek" and saved.json()["fallback_has_key"]
        assert read_secrets()["DEEPSEEK_API_KEY"] == "ds-key" and "ds-key" not in saved.text
        assert WebSettings.load().fallback == "deepseek"
        assert client.put("/api/web", headers=auth, json={"search": "duckduckgo", "fallback": "bing"}).status_code == 400
    store.close()
