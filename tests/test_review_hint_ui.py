"""H10b: the Review menu suggests a cloud reviewer, once, when a local task would review itself."""

from contextlib import closing

import pytest
from scripted_server import ScriptedLLM

from familiar.models.registry import ModelSpec, Provider, RoleSpec
from familiar.store import Store
from tests.test_workspace_ui import BROWSER, browser_page, server_settings, ui_server, wait_setting

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")

HINT = "document.querySelector('.review-menu .review-hint')"
ROWS = "[...document.querySelectorAll('.review-menu [role=menuitemradio]')]"


def row(name):
    """The menu row of a model (or of the auto choice), by the label in front of its detail line."""
    return f"{ROWS}.find(b => b.querySelector('.model-menu-name').firstChild.textContent === {name!r})"


@pytest.fixture
def cloud():
    with ScriptedLLM() as server:
        yield server


def setup(registry, project, cloud, language="en", reviewer="", main="test", with_cloud=True):
    if with_cloud:
        registry.providers["cloud"] = Provider("cloud", cloud.base_url, local=False)
        registry.models["cloud-x"] = ModelSpec("cloud-x", "cloud", "cloud-x", context_length=8192)
    registry.roles["main"] = RoleSpec(model=main, thinking=True)
    if reviewer:
        registry.roles["reviewer"] = RoleSpec(model=reviewer, thinking=False)
    registry.save()
    with closing(Store()) as store:
        store.open_folder(project)
        store.new_chat(project, "Review hint UI")
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": language})


def open_menu(page):
    page.click(".statusbar .review")
    page.wait(f"!!{row('test')}")  # the models are in: the hint, if any, is decided


@pytest.mark.parametrize("reviewer,language", [("", "en"), ("auto", "zh-Hans"), ("task", "en")])
def test_a_local_task_that_would_review_itself_gets_the_hint(registry, project, cloud, tmp_path, reviewer, language):
    setup(registry, project, cloud, language, reviewer)
    with ui_server(tmp_path) as url, browser_page(url) as page:
        open_menu(page)
        text = ("A cloud model from another maker usually catches more" if language == "en"
                else "换一个别家的云端模型通常能发现更多问题")
        page.wait(f"{HINT}?.innerText.includes({text!r})")
        # Under the heading, above the list; the cloud row is neither marked, moved up nor selected.
        assert page.js(f"{HINT}.previousElementSibling.className") == "model-menu-heading"
        assert page.js(f"{row('cloud-x')}.getAttribute('aria-checked')") == "false"
        assert page.js(f"{row('cloud-x')}.compareDocumentPosition({row('test')}) & Node.DOCUMENT_POSITION_PRECEDING") != 0
        assert page.js(f"{HINT}.getBoundingClientRect().right <= document.querySelector('.review-menu').getBoundingClientRect().right")
        page.shot(f"review-hint-{reviewer or 'unset'}-{language}")
        assert "review_hint_dismissed" not in server_settings(url)


def test_dont_show_again_is_kept_in_the_settings(registry, project, cloud, tmp_path):
    setup(registry, project, cloud)
    with ui_server(tmp_path) as url, browser_page(url) as page:
        open_menu(page)
        page.click(".review-hint-dismiss")
        page.wait(f"!{HINT}")
        wait_setting(url, "review_hint_dismissed", True)
        page.cdp.call("Page.reload")
        page.wait("!!document.querySelector('.statusbar .review')")
        open_menu(page)
        assert page.js(f"!{HINT}")
        assert page.js("document.querySelector('.statusbar .review').getAttribute('aria-pressed')") == "false"


def test_picking_a_cloud_reviewer_ends_the_hint_even_back_on_auto(registry, project, cloud, tmp_path):
    setup(registry, project, cloud, "zh-Hans")
    with ui_server(tmp_path) as url, browser_page(url) as page:
        open_menu(page)
        page.wait(f"!!{HINT}")
        page.js(f"{row('cloud-x')}.click()")
        wait_setting(url, "review_hint_dismissed", True)
        open_menu(page)
        page.wait(f"{row('cloud-x')}.getAttribute('aria-checked') === 'true'")
        assert page.js(f"!{HINT}")
        page.js(f"{ROWS}[2].click()")  # back to auto: whatever the server has loaded
        open_menu(page)
        page.wait(f"{ROWS}[2].getAttribute('aria-checked') === 'true'")
        assert page.js(f"!{HINT}")
        assert server_settings(url)["review_hint_dismissed"] is True


@pytest.mark.parametrize("case", ["no cloud model", "cloud task", "local reviewer chosen"])
def test_no_hint_when_there_is_nothing_to_suggest(registry, project, cloud, tmp_path, case):
    setup(registry, project, cloud, with_cloud=case != "no cloud model",
          main="cloud-x" if case == "cloud task" else "test",
          reviewer="test" if case == "local reviewer chosen" else "")
    with ui_server(tmp_path) as url, browser_page(url) as page:
        open_menu(page)
        assert page.js(f"!{HINT}")
