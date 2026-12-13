import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from scripted_server import ScriptedLLM  # noqa: E402
from tailnet_stand_in import world  # noqa: E402, F401  (the stand-in tailscale, a fixture for every test)

from familiar.models.registry import ModelSpec, Provider, Registry, RoleSpec  # noqa: E402
from familiar.tools import web as web_tools  # noqa: E402


def rules_except(*names: str) -> str:
    """A ``FAMILIAR_RULES`` value with every rule and harness behaviour on except *names*."""
    import re

    from familiar.agent.rules import default_rules

    found = {rule.name for rule in default_rules() if not rule.opt_in}  # an opt-in rule stays off, as by default
    for path in (Path(__file__).parents[1] / "src" / "familiar").rglob("*.py"):
        found.update(re.findall(r'feature\("([a-z-]+)"', path.read_text(encoding="utf-8")))
    return ",".join(sorted(found - set(names)))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep every test away from the real ~/.familiar."""
    home = tmp_path / "la-home"
    monkeypatch.setenv("FAMILIAR_HOME", str(home))
    # The same tool list on a machine with Chrome as on one without; tests/test_browser.py turns it on.
    monkeypatch.setenv("FAMILIAR_BROWSER", "off")
    # A run's own test command (the paper's runner sets one) must not change what tests detect.
    monkeypatch.delenv("FAMILIAR_TEST_COMMAND", raising=False)
    monkeypatch.delenv("LOCALAGENT_TEST_COMMAND", raising=False)
    # What one test's DuckDuckGo refused or found must not reach the next (two may get the same port).
    monkeypatch.setattr(web_tools, "_ddg_guard", web_tools._DuckDuckGoGuard())
    return home


@pytest.fixture
def llm():
    with ScriptedLLM() as server:
        yield server


@pytest.fixture
def registry(llm):
    provider = Provider(name="scripted", base_url=llm.base_url, max_concurrency=2)
    model = ModelSpec(name="test", provider="scripted", model_id="test-model", context_length=8192,
                      thinking_off={"reasoning_effort": "none"})
    return Registry(providers={"scripted": provider}, models={"test": model},
                    roles={"main": RoleSpec(model="test", thinking=True)})


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return root


def make_pdf(pages: list[str]) -> bytes:
    """A real (minimal) PDF with one line of Helvetica text per page."""
    return make_layout_pdf([[(72, 700, 18, text)] for text in pages])


def make_layout_pdf(pages: list[list[tuple]], images: dict[int, tuple] | None = None) -> bytes:
    """A real PDF whose pages hold Helvetica text pieces ``(x, y, size, text)``, drawn in the order given.

    The order is the content-stream order, which is what decides the order text extractors see, so a
    test can draw two columns line by line. *images* maps a page index to the box ``(x, y, w, h)`` of a
    grey picture drawn first on it (a figure, or a scanned page when it covers the page).
    """
    images = images or {}
    font_id = 3 + 2 * len(pages)
    image_id = font_id + 1
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [" + " ".join(f"{3 + 2 * i} 0 R" for i in range(len(pages)))
        + f"] /Count {len(pages)} >>",
    ]
    for i, pieces in enumerate(pages):
        stream = ""
        if i in images:
            x, y, w, h = images[i]
            stream += f"q {w} 0 0 {h} {x} {y} cm /Im1 Do Q "
        for x, y, size, text in pieces:
            text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream += f"BT /F1 {size} Tf {x} {y} Td ({text}) Tj ET "
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
                       f"/Resources << /Font << /F1 {font_id} 0 R >> /XObject << /Im1 {image_id} 0 R >> >> >>")
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    objects.append("<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
                   "/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


@pytest.fixture
def facts_wait_for_keep(isolated_home):
    """Facts and pointers as proposals that wait for Keep (``memory_auto_keep`` off), for the tests of that flow."""
    from contextlib import closing

    from familiar.store import Store

    with closing(Store()) as store:
        store.save_settings({"memory_auto_keep": False})
