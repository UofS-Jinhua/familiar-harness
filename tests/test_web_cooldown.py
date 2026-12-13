"""DuckDuckGo is left alone after it refuses, and not asked the same thing twice."""

import threading

import pytest
from starlette.testclient import TestClient
from test_web_fallback import tools
from test_web_tools import TheWeb

from familiar.config import save_secret
from familiar.server import create_app
from familiar.store import Store
from familiar.tools import web as web_module
from familiar.tools.base import ToolError
from familiar.tools.web import DEFAULT_URLS, SearchProvider, WebSettings, search, web_path

REFUSED = (202, {})


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def web(isolated_home):
    the_web = TheWeb()
    yield the_web
    the_web.close()


@pytest.fixture
def clock(monkeypatch, isolated_home):
    clock = Clock()
    monkeypatch.setattr(web_module, "_ddg_guard", web_module._DuckDuckGoGuard(clock))
    return clock


def asked(web) -> int:
    return web.hits.get("/moody/", 0)


def moody(web) -> WebSettings:
    return WebSettings(url=f"{web.url}/moody/")


def refused(web, query: str) -> bool:
    """Whether DuckDuckGo itself was asked *query* and refused it."""
    before = asked(web)
    with pytest.raises(ToolError):
        search(moody(web), query)
    return asked(web) > before


def test_a_refusal_leaves_duckduckgo_alone_for_a_minute(web, clock):
    web.mood = REFUSED
    assert refused(web, "one")
    clock.now += 59
    with pytest.raises(ToolError, match="not asked for another 1 s"):
        search(moody(web), "two")
    assert asked(web) == 1

    clock.now += 1
    web.mood = (200, {})
    assert len(search(moody(web), "two")) == 2 and asked(web) == 2


def test_the_wait_doubles_up_to_ten_minutes_and_starts_over_after_an_answer(web, clock):
    web.mood = REFUSED
    for n, wait in enumerate((60, 120, 240, 480, 600, 600)):
        assert refused(web, f"try {n}")
        clock.now += wait - 1
        assert not refused(web, f"early {n}")
        clock.now += 1

    web.mood = (200, {})
    search(moody(web), "answered")
    web.mood = REFUSED
    assert refused(web, "again")
    clock.now += 60
    assert refused(web, "a minute later")


@pytest.mark.parametrize("retry_after, wait", [("300", 300), ("5", 60), ("99999", 600), ("soon", 60)])
def test_retry_after_is_honoured_within_limits(web, clock, retry_after, wait):
    web.mood = (429, {"Retry-After": retry_after})
    assert refused(web, "one")
    clock.now += wait - 1
    assert not refused(web, "two")
    clock.now += 1
    assert refused(web, "three")


def test_a_server_error_is_not_a_refusal(web, clock):
    web.mood = (500, {})
    assert refused(web, "one") and refused(web, "two")


def test_meanwhile_the_next_service_answers_and_is_named(web, clock, monkeypatch):
    monkeypatch.setitem(DEFAULT_URLS, "tavily", f"{web.url}/tavily")
    save_secret("TAVILY_API_KEY", "tavily-key")
    web.mood = REFUSED
    settings = WebSettings(providers=[SearchProvider("duckduckgo", url=f"{web.url}/moody/"), SearchProvider("tavily")])

    for query in ("one", "two"):  # each task has tools of its own; the wait is the machine's
        out = tools(settings)["WebSearch"].call({"query": query})
        assert out.source == "Tavily" and f"Tavily: {query}" in out.text
    assert "not asked for another 60 s" in out.text
    assert asked(web) == 1


def test_the_same_words_are_answered_from_memory_for_half_an_hour(web, clock):
    first = search(moody(web), "Draft  models", 1)
    first[0].title = "changed by the caller"
    clock.now += 29 * 60
    again = search(moody(web), "draft models", 8)  # more than the first call kept: the whole page is remembered
    assert [r.title for r in again] == ["Speculative decoding guide", "Fast Inference from Transformers"]
    assert asked(web) == 1

    web.mood = REFUSED
    assert refused(web, "something else")
    assert len(search(moody(web), "draft models")) == 2  # also while it is left alone

    clock.now += 60
    assert refused(web, "draft models")  # half an hour is over


def test_finding_nothing_is_not_remembered(web, clock):
    settings = WebSettings(url=f"{web.url}/empty/")
    assert search(settings, "q") == [] and search(settings, "q") == []
    assert web.hits["/empty/"] == 2


def test_searches_refused_side_by_side_count_once(web, clock):
    """Both are sent before either is refused, as two sub-agents' searches are."""
    web.mood = REFUSED
    together = threading.Barrier(2, timeout=10)
    guard = web_module._ddg_guard
    provider = SearchProvider("duckduckgo", url=f"{web.url}/moody/")

    class Waits(web_module.httpx.Client):
        def post(self, *args, **kwargs):
            response = super().post(*args, **kwargs)
            together.wait()
            return response

    def one(query):
        with Waits() as client, pytest.raises(ToolError):
            guard.search(provider, query, client)

    threads = [threading.Thread(target=one, args=(q,)) for q in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert asked(web) == 2
    clock.now += 60  # one refusal's wait, not two's
    assert refused(web, "c")


def test_the_settings_page_trial_search_really_searches(web, tmp_path):
    web_path().parent.mkdir(parents=True, exist_ok=True)
    WebSettings(providers=[SearchProvider("duckduckgo", url=f"{web.url}/moody/")]).save()
    store = Store(tmp_path / "t.db")
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        for n in (1, 2):
            tried = client.post("/api/web/search", headers={"Authorization": "Bearer t0ken"}, json={"query": "draft"})
            assert tried.status_code == 200 and len(tried.json()["results"]) == 2
            assert asked(web) == n
    store.close()
