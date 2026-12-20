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
    SearchProvider,
    WebSettings,
    approval_kind,
    make_web_tools,
    search,
    web_path,
)


@pytest.fixture
def web(monkeypatch, isolated_home):
    the_web = TheWeb()
    monkeypatch.setitem(DEFAULT_URLS, "deepseek", f"{the_web.url}/ds/search")
    monkeypatch.setitem(DEFAULT_URLS, "exa", f"{the_web.url}/exa/one")
    monkeypatch.setitem(DEFAULT_URLS, "tavily", f"{the_web.url}/tavily")
    monkeypatch.setattr(web_module, "DEEPSEEK_FETCH", f"{the_web.url}/ds/fetch")
    monkeypatch.setattr(web_module, "EXA_CONTENTS", f"{the_web.url}/exa/contents")
    monkeypatch.setattr(web_module, "TAVILY_EXTRACT", f"{the_web.url}/tavily/extract")
    save_secret("DEEPSEEK_API_KEY", "ds-key")
    save_secret("EXA_API_KEY", "exa-key")
    save_secret("TAVILY_API_KEY", "tavily-key")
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
    out = tools(WebSettings(url=f"{web.url}/one/"), asked)["WebSearch"].call({"query": "speculative decoding"})
    assert out.source == "DuckDuckGo"
    assert out.text.startswith("1. Speculative decoding guide") and "2." not in out.text
    assert asked.questions == [] and deepseek_calls(web) == 0


def test_too_few_results_ask_then_add_deepseeks(web):
    asked = Asked(True)
    settings = WebSettings(url=f"{web.url}/one/", fallback="deepseek")
    out = tools(settings, asked)["WebSearch"].call({"query": "speculative decoding"})
    text = out.text

    [(what, reason, kind)] = asked.questions
    assert kind == PAID_WEB and what == "DeepSeek Search: speculative decoding"
    assert "duckduckgo found 1 result" in reason and "US$0.75" in reason
    assert out.source == "DuckDuckGo + DeepSeek"
    lines = text.splitlines()
    assert lines[0] == "(duckduckgo found 1 result, so DeepSeek Search was asked as well)"
    assert lines[1] == "1. Speculative decoding guide"  # the free result first, then DeepSeek's
    assert "DeepSeek 1: speculative decoding" in text and "Same as DuckDuckGo" not in text  # no duplicate


def test_a_refused_or_rate_limited_search_falls_back(web):
    out = tools(WebSettings(url=f"{web.url}/busy/", fallback="deepseek"), Asked(True))["WebSearch"].call({"query": "q"})
    assert out.source == "DeepSeek"
    assert "duckduckgo failed (DuckDuckGo answered HTTP 429)" in out.text and "DeepSeek 1: q" in out.text


def test_a_no_keeps_it_free(web):
    asked = Asked(False)
    search_tool = tools(WebSettings(url=f"{web.url}/one/", fallback="deepseek"), asked)["WebSearch"]
    assert search_tool.call({"query": "speculative decoding"}).text.startswith("1. Speculative decoding guide")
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
    fetch = tools(WebSettings(fallback="deepseek", allow_hosts=["127.0.0.1"]), asked)["WebFetch"]

    out = fetch.call({"url": f"{web.url}/app"})
    assert out.source == "DeepSeek"
    assert out.text.startswith("Rendered (read by DeepSeek Fetch: the page has no readable text without JavaScript)")
    assert f"the text of {web.url}/app" in out.text
    assert f"the text of {web.url}/nothing" in fetch.call({"url": f"{web.url}/nothing"}).text  # a 404 at home
    assert [kind for _, _, kind in asked.questions] == [PAID_WEB, PAID_WEB]

    with pytest.raises(ToolError, match="image/png"):  # the wrong kind of file is not a failure to fetch
        fetch.call({"url": f"{web.url}/logo.png"})
    assert web.hits["/ds/fetch"] == 2
    assert "Rendered" not in tools(WebSettings(fallback="deepseek", allow_hosts=["127.0.0.1"]), Asked(False))["WebFetch"].call(
        {"url": f"{web.url}/app"}).text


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


def test_ordered_fallback_chain_stops_once_threshold_is_met(web):
    asked = Asked(True)
    settings = WebSettings(
        providers=[
            SearchProvider("duckduckgo", url=f"{web.url}/one/"),
            SearchProvider("exa", ask=False),
            SearchProvider("tavily", ask=False),
            SearchProvider("deepseek", ask=True),
        ],
        fallback_min_results=3,
    )
    out = tools(settings, asked)["WebSearch"].call({"query": "speculative decoding"})
    text = out.text

    assert out.source == "DuckDuckGo + Exa + Tavily"
    assert "Exa Search and Tavily Search were asked as well" in text.splitlines()[0]
    assert "Speculative decoding guide" in text and "Exa 1: speculative decoding" in text and "Tavily: speculative decoding" in text
    assert asked.questions == [] and deepseek_calls(web) == 0  # reached 3 unique hits before hitting paid DeepSeek

    # Raising fallback_min_results to 4 walks all the way to DeepSeek and asks once.
    settings.fallback_min_results = 4
    more = tools(settings, asked)["WebSearch"].call({"query": "speculative decoding"})
    assert len(asked.questions) == 1 and asked.questions[0][2] == PAID_WEB
    assert more.source == "DuckDuckGo + Exa + Tavily + DeepSeek"
    assert "DeepSeek 1: speculative decoding" in more.text


def test_fallback_min_results_zero_and_one_control_when_fallbacks_run(web):
    chain_one = WebSettings(
        providers=[SearchProvider("duckduckgo", url=f"{web.url}/one/"), SearchProvider("exa", ask=False)],
        fallback_min_results=0,
    )
    out = tools(chain_one)["WebSearch"].call({"query": "q"})
    assert out.source == "DuckDuckGo" and "Speculative decoding guide" in out.text and web.hits.get("/exa/one", 0) == 0

    chain_empty_zero = WebSettings(
        providers=[SearchProvider("duckduckgo", url=f"{web.url}/empty/"), SearchProvider("exa", ask=False)],
        fallback_min_results=0,
    )
    out_empty = tools(chain_empty_zero)["WebSearch"].call({"query": "q"})
    assert out_empty.source == "DuckDuckGo" and "no results" in out_empty.text
    assert web.hits.get("/exa/one", 0) == 0

    chain_empty_one = WebSettings(
        providers=[SearchProvider("duckduckgo", url=f"{web.url}/empty/"), SearchProvider("exa", ask=False)],
        fallback_min_results=1,
    )
    out_exa = tools(chain_empty_one)["WebSearch"].call({"query": "q"})
    assert out_exa.source == "Exa" and "Exa 1: q" in out_exa.text
    assert web.hits["/exa/one"] == 1

    # Even with fallback_min_results=0, an HTTP error still triggers fallback.
    chain_busy = WebSettings(
        providers=[SearchProvider("duckduckgo", url=f"{web.url}/busy/"), SearchProvider("exa", ask=False)],
        fallback_min_results=0,
    )
    out_busy = tools(chain_busy)["WebSearch"].call({"query": "q"})
    assert out_busy.source == "Exa" and "Exa 1: q" in out_busy.text


def test_default_results_sets_tool_default_and_schema(web):
    settings = WebSettings(providers=[SearchProvider("deepseek")], default_results=2)
    ws = tools(settings)["WebSearch"]
    assert "default 2" in ws.parameters["properties"]["max_results"]["description"]
    default_out = ws.call({"query": "draft"})
    assert default_out.source == "DeepSeek"
    assert "DeepSeek 2: draft" in default_out.text and "DeepSeek 3: draft" not in default_out.text
    explicit_out = ws.call({"query": "draft", "max_results": 3})
    assert "DeepSeek 3: draft" in explicit_out.text


def test_per_backend_ask_flag_and_unattended_free_fallbacks(web):
    # Denying an asking fallback skips it and still runs later free fallbacks.
    asked = Asked(False)
    settings = WebSettings(
        providers=[
            SearchProvider("duckduckgo", url=f"{web.url}/busy/"),
            SearchProvider("exa", ask=True),
            SearchProvider("tavily", ask=False),
        ],
    )
    out = tools(settings, asked)["WebSearch"].call({"query": "draft"})
    assert [(q[0], q[2]) for q in asked.questions] == [("Exa Search: draft", approval_kind("exa"))]
    assert out.source == "Tavily" and "Tavily: draft" in out.text and web.hits.get("/exa/one", 0) == 0

    # Unattended run (approver=None) skips ask=True providers but still runs ask=False fallbacks.
    unattended = tools(settings, None)["WebSearch"].call({"query": "draft"})
    assert unattended.source == "Tavily" and "Tavily: draft" in unattended.text and web.hits.get("/exa/one", 0) == 0


def test_approvals_cache_separately_per_backend_kind():
    published = []
    approvals = Approvals(published.append)
    answers = {approval_kind("exa"): False, PAID_WEB: True}

    def responder():
        seen = set()
        while len(seen) < 2:
            for e in list(published):
                if e["type"] == "approval_request" and e["id"] not in seen:
                    seen.add(e["id"])
                    approvals.answer(e["id"], answers[e["kind"]])
            threading.Event().wait(0.01)

    threading.Thread(target=responder, daemon=True).start()
    assert approvals.ask("Exa Search: q", "uses Exa", kind=approval_kind("exa")) is False
    assert approvals.ask("DeepSeek Search: q", "is paid", kind=PAID_WEB) is True
    # Cached answers do not re-prompt.
    assert approvals.ask("Exa Search: q2", "uses Exa", kind=approval_kind("exa")) is False
    assert approvals.ask("DeepSeek Search: q2", "is paid", kind=PAID_WEB) is True
    assert sum(e["type"] == "approval_request" for e in published) == 2


def test_web_fetch_falls_back_through_exa_tavily_and_deepseek_in_order(web):
    asked = Asked(True)
    settings = WebSettings(
        providers=[
            SearchProvider("duckduckgo"),
            SearchProvider("exa", ask=False),
            SearchProvider("tavily", ask=False),
            SearchProvider("deepseek", ask=True),
        ],
        allow_hosts=["127.0.0.1"],
    )
    fetch = tools(settings, asked)["WebFetch"]

    # JS-only page is read by Exa Contents first without asking or touching Tavily/DeepSeek.
    first = fetch.call({"url": f"{web.url}/app"})
    assert first.source == "Exa"
    assert "Exa Page (read by Exa Fetch:" in first.text and f"exa body of {web.url}/app" in first.text
    assert asked.questions == [] and web.hits.get("/tavily/extract", 0) == 0 and deepseek_calls(web) == 0

    # When Exa returns a URL-level status error, WebFetch continues to Tavily Extract without asking DeepSeek.
    second = fetch.call({"url": f"{web.url}/exa-fail"})
    assert second.source == "Tavily"
    assert "(read by Tavily Fetch:" in second.text and f"tavily body of {web.url}/exa-fail" in second.text
    assert asked.questions == [] and deepseek_calls(web) == 0

    # When both Exa and Tavily cannot read it, WebFetch asks once and uses DeepSeek Fetch.
    third = fetch.call({"url": f"{web.url}/unreadable"})
    assert third.source == "DeepSeek"
    assert "Rendered (read by DeepSeek Fetch:" in third.text and f"the text of {web.url}/unreadable" in third.text
    assert len(asked.questions) == 1 and asked.questions[0][2] == PAID_WEB


def test_local_urls_never_fall_back_to_cloud_fetch_apis(monkeypatch, isolated_home, web):
    # Cloud endpoints (non-local URLs) must never be asked to fetch a localhost/127.0.0.1 target.
    monkeypatch.setattr(web_module, "EXA_CONTENTS", "https://api.exa.ai/contents")
    monkeypatch.setattr(web_module, "TAVILY_EXTRACT", "https://api.tavily.com/extract")
    monkeypatch.setattr(web_module, "DEEPSEEK_FETCH", "https://api.deepseek.com/v1/tools/fetch")
    save_secret("EXA_API_KEY", "exa-key")
    save_secret("TAVILY_API_KEY", "tavily-key")
    save_secret("DEEPSEEK_API_KEY", "ds-key")
    asked = Asked(True)
    settings = WebSettings(
        providers=[
            SearchProvider("duckduckgo"),
            SearchProvider("exa", ask=False),
            SearchProvider("tavily", ask=False),
            SearchProvider("deepseek", ask=True),
        ],
        allow_hosts=["127.0.0.1"],
    )
    fetch = tools(settings, asked)["WebFetch"]

    with pytest.raises(ToolError, match="HTTP 404") as err:
        fetch.call({"url": f"{web.url}/nothing"})
    assert "Exa" not in str(err.value) and "Tavily" not in str(err.value) and "DeepSeek" not in str(err.value)
    assert asked.questions == []

    # A JS-only local page stays local and does not ask cloud APIs to render it either.
    js_out = fetch.call({"url": f"{web.url}/app"})
    assert js_out.source == "direct" and "no readable text" in js_out.text and asked.questions == []


def test_providers_api_round_trip_and_legacy_yaml_loading(web, tmp_path):
    save_secret("EXA_API_KEY", "")
    save_secret("TAVILY_API_KEY", "")
    save_secret("DEEPSEEK_API_KEY", "")
    store = Store(tmp_path / "ui.db")
    auth = {"Authorization": "Bearer t0ken"}
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        saved = client.put("/api/web", headers=auth, json={
            "enabled": True,
            "default_results": 6,
            "fallback_min_results": 2,
            "providers": [
                {"backend": "duckduckgo", "ask": False, "url": f"{web.url}/busy/"},
                {"backend": "exa", "ask": False, "api_key": "exa-key"},
                {"backend": "tavily", "ask": False, "api_key": "tavily-key"},
                {"backend": "deepseek", "ask": True, "api_key": "ds-key"},
            ],
        })
        assert saved.status_code == 200
        body = saved.json()
        assert [p["backend"] for p in body["providers"]] == ["duckduckgo", "exa", "tavily", "deepseek"]
        assert [p["ask"] for p in body["providers"]] == [False, False, False, True]
        assert body["default_results"] == 6 and body["fallback_min_results"] == 2
        for secret in ("exa-key", "tavily-key", "ds-key"):
            assert secret not in saved.text
        assert read_secrets()["EXA_API_KEY"] == "exa-key"
        assert read_secrets()["TAVILY_API_KEY"] == "tavily-key"
        assert read_secrets()["DEEPSEEK_API_KEY"] == "ds-key"

        loaded = WebSettings.load()
        assert loaded.secret_envs == {"EXA_API_KEY", "TAVILY_API_KEY", "DEEPSEEK_API_KEY"}
        assert loaded.default_results == 6 and loaded.fallback_min_results == 2

        # Try a search walks non-asking fallbacks (duckduckgo 429 -> exa -> tavily to reach min=2).
        tried = client.post("/api/web/search", headers=auth, json={"query": "draft"})
        assert tried.status_code == 200
        data = tried.json()
        assert len(data["results"]) == 2
        assert data["source"] == "Exa + Tavily"
        assert "Exa Search and Tavily Search" in data["note"]

        # Validation rejects out-of-range counts.
        assert client.put("/api/web", headers=auth, json={"providers": [], "default_results": 0}).status_code == 400
        assert client.put("/api/web", headers=auth, json={"providers": [], "fallback_min_results": 11}).status_code == 400

    # Legacy web.yaml without `providers` still loads cleanly into the ordered chain.
    web_path().write_text("enabled: true\nsearch: duckduckgo\nfallback: deepseek\n", encoding="utf-8")
    legacy = WebSettings.load()
    assert [(p.backend, p.ask) for p in legacy.chain()] == [("duckduckgo", False), ("deepseek", True)]
    store.close()


def test_cli_web_set_manages_priority_list_ask_flags_and_limits(isolated_home):
    from familiar.cli.main import main

    assert main(["web", "set", "--search", "duckduckgo", "--fallback", "exa,tavily,deepseek",
                 "--ask", "deepseek,exa", "--default-results", "6", "--fallback-min", "2"]) == 0
    settings = WebSettings.load()
    assert [(p.backend, p.ask) for p in settings.chain()] == [
        ("duckduckgo", False), ("exa", True), ("tavily", False), ("deepseek", True),
    ]
    assert settings.default_results == 6 and settings.fallback_min_results == 2

    # Switching primary promotes that backend to #1 without losing the other fallbacks.
    assert main(["web", "set", "--search", "exa"]) == 0
    promoted = WebSettings.load()
    assert [p.backend for p in promoted.chain()] == ["exa", "duckduckgo", "tavily", "deepseek"]
    assert main(["web", "show"]) == 0
