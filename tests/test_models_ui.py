"""Settings → Models in the shipped bundle: a provider's models not added yet stay folded until asked for."""

import json

import pytest
from test_workspace_ui import BROWSER, browser_page, ui_server

from familiar.models.registry import Registry
from familiar.store import Store

pytestmark = pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")

ROWS = "document.querySelectorAll('.discovered-row.new').length"


def test_models_not_added_are_folded_and_can_be_filtered_and_added(llm, registry, tmp_path):
    others = [f"alpha-{n}" for n in range(1, 11)]
    llm.models = [{"id": "test-model", "type": "llm", "state": "loaded"}] + [{"id": name, "type": "llm"} for name in others]
    # A cloud provider: a local one's registry follows its server by itself (models/sync.py), so nothing is left to add.
    provider = registry.providers["scripted"]
    provider.local, provider.api_key = False, "test-key"
    registry.save()
    store = Store()
    store.save_settings({"language": "en"})
    store.close()
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
        page.wait("[...document.querySelectorAll('.settings-tab')].some(b => b.textContent.trim() === 'Models')")
        page.js("[...document.querySelectorAll('.settings-tab')].find(b => b.textContent.trim() === 'Models').click()")
        # Found at once, and folded: one line says how many there are and how many are not added.
        page.wait("!!document.querySelector('.discovered-toggle')")
        toggle = page.js("document.querySelector('.discovered-toggle').innerText")
        assert "11 chat model(s)" in toggle and "10 not added" in toggle, toggle
        assert page.js("document.querySelector('.discovered-toggle').getAttribute('aria-expanded')") == "false"
        assert page.js(ROWS) == 0
        # An update for a model already added is not folded away (the endpoint reports another context here).
        assert page.js("[...document.querySelectorAll('.discovered-row.stale')].map(r => r.firstChild.textContent)") == ["test-model"]

        page.click(".discovered-toggle")
        page.wait(f"{ROWS} === 10")
        # More than eight: a filter box, focused.
        assert page.js("document.activeElement === document.querySelector('.discovered-filter')")
        page.js("(() => { const el = document.querySelector('.discovered-filter'); "
                "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, 'alpha-1'); "
                "el.dispatchEvent(new Event('input', {bubbles: true})); })()")
        page.wait(f"{ROWS} === 2")  # alpha-1 and alpha-10
        assert page.js("[...document.querySelectorAll('.discovered-row.new > span:first-child')].map(s => s.textContent)") == ["alpha-1", "alpha-10"]

        # Adding one keeps the list open and counts it out of the folded ones.
        page.js("document.querySelector('.discovered-row.new button').click()")
        page.wait("document.querySelector('.discovered-toggle')?.innerText.includes('9 not added')")
        assert page.js(f"{ROWS}") == 1
        assert any(model.model_id == "alpha-1" for model in Registry.load().models.values())

        page.click(".discovered-toggle")
        page.wait(f"{ROWS} === 0 && !document.querySelector('.discovered-filter')")
        assert json.loads(page.js("JSON.stringify(document.querySelector('.discovered-toggle').getAttribute('aria-expanded'))")) == "false"
