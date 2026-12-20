"""SSRF / private-network guards for WebFetch, allow_hosts persistence, SVG title fix and <img alt> extraction."""

import ipaddress
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpcore
import pytest
from starlette.testclient import TestClient

from familiar.cli.main import main as cli_main
from familiar.config import save_secret
from familiar.server import create_app
from familiar.store import Store
from familiar.tools import web as web_module
from familiar.tools.base import ToolError
from familiar.tools.web import (
    ALT_MAX_CHARS,
    FetchBlocked,
    SearchProvider,
    WebSettings,
    _GuardedBackend,
    _fetch_client,
    _is_blocked_ip,
    fetch_page,
    html_to_text,
    make_web_tools,
)


class _LocalSite:
    """A real HTTP server on 127.0.0.1 serving normal pages, redirects and a simple forward proxy."""

    def __init__(self) -> None:
        self.hits: list[str] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, status: int, body: str, mime: str = "text/html; charset=utf-8",
                      headers: dict[str, str] | None = None) -> None:
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                site.hits.append(self.path)
                # Forward-proxy style request (absolute URI sent when HTTP_PROXY points here).
                if self.path.startswith(("http://", "https://")):
                    parsed = urlsplit(self.path)
                    if parsed.hostname == "public.example" and parsed.path == "/jump-local":
                        return self.reply(302, "", "text/plain", {"Location": f"{site.url}/ok"})
                    if parsed.hostname == "public.example" and parsed.path == "/ok":
                        return self.reply(200, "<html><title>Proxied</title><body><p>Reached via proxy</p></body></html>")
                    return self.reply(404, "not found", "text/plain")
                if self.path == "/ok":
                    self.reply(200, "<html><title>Local OK</title><body><p>Allowed local page</p></body></html>")
                elif self.path == "/same-host-redir":
                    self.reply(302, "", "text/plain", {"Location": "/ok"})
                elif self.path == "/to-private":
                    self.reply(302, "", "text/plain", {"Location": "http://192.168.1.1/admin"})
                elif self.path == "/to-file":
                    self.reply(302, "", "text/plain", {"Location": "file:///etc/passwd"})
                else:
                    self.reply(404, "missing", "text/plain")

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def local_site():
    site = _LocalSite()
    yield site
    site.close()


def _web_fetch(settings: WebSettings, approver=None):
    return {t.name: t for t in make_web_tools(settings, approver)}["WebFetch"]


# ----- SSRF & allow_hosts -----------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/secret",
    "http://127.0.0.1./secret",
    "http://localhost/secret",
    "http://localhost./secret",
    "http://app.localhost/secret",
    "http://[::1]/secret",
    "http://[::ffff:127.0.0.1]/secret",
    "http://0.0.0.0/secret",
    "http://[::]/secret",
    "http://169.254.169.254/latest/meta-data/",
    "http://[fe80::1]/secret",
    "http://10.0.0.1/admin",
    "http://172.16.0.1/admin",
    "http://192.168.1.1/admin",
    "http://[fc00::1]/admin",
    "http://100.64.0.1/peer",
    "http://224.0.0.251/",
    "http://[ff02::1]/",
    "http://[64:ff9b::a00:1]/nat64-private",
    "http://[64:ff9b:1::1]/nat64-local",
    "http://198.18.0.1/literal-fake-ip",
    "http://0x7f.1/hex",
    "http://127.1/short",
    "http://2130706433/decimal",
    "http://0177.0.0.1/octal",
    "http://intranet/docs",
    "http://wiki.local/docs",
    "http://wiki.internal./docs",
    "http://box.ts.net/status",
])
def test_webfetch_blocks_local_private_and_obfuscated_addresses_by_default(url):
    fetch = _web_fetch(WebSettings())
    with pytest.raises(FetchBlocked):
        fetch.call({"url": url})


def test_default_webfetch_refuses_real_local_server_without_contacting_it(local_site):
    fetch = _web_fetch(WebSettings())
    with pytest.raises(FetchBlocked, match="allow_hosts"):
        fetch.call({"url": f"{local_site.url}/ok"})
    assert local_site.hits == []


def test_blocked_fetch_never_falls_back_to_cloud_fetchers(monkeypatch, isolated_home, local_site):
    cloud_hits: list[str] = []

    def fail_if_called(url, client, key_env=""):
        cloud_hits.append(url)
        return url, "Cloud", "cloud text"

    monkeypatch.setitem(web_module._FETCHERS, "exa", fail_if_called)
    monkeypatch.setitem(web_module._FETCHERS, "tavily", fail_if_called)
    monkeypatch.setitem(web_module._FETCHERS, "deepseek", fail_if_called)
    save_secret("EXA_API_KEY", "exa-key")
    save_secret("TAVILY_API_KEY", "tavily-key")
    save_secret("DEEPSEEK_API_KEY", "ds-key")
    asked: list[str] = []
    settings = WebSettings(providers=[
        SearchProvider("duckduckgo"),
        SearchProvider("exa", ask=False),
        SearchProvider("tavily", ask=False),
        SearchProvider("deepseek", ask=True),
    ])
    fetch = _web_fetch(settings, approver=lambda what, why, kind="": (asked.append(what), True)[1])

    for blocked in (f"{local_site.url}/ok", "http://169.254.169.254/latest/meta-data/"):
        with pytest.raises(FetchBlocked):
            fetch.call({"url": blocked})
    assert cloud_hits == [] and asked == [] and local_site.hits == []


def test_allow_hosts_permits_explicit_host_but_blocks_redirects_out_to_private_or_file(local_site):
    fetch = _web_fetch(WebSettings(allow_hosts=["127.0.0.1"]))

    assert "Allowed local page" in fetch.call({"url": f"{local_site.url}/ok"}).text
    assert "Allowed local page" in fetch.call({"url": f"{local_site.url}/same-host-redir"}).text

    with pytest.raises(FetchBlocked, match="redirect"):
        fetch.call({"url": f"{local_site.url}/to-private"})
    with pytest.raises(FetchBlocked):
        fetch.call({"url": f"{local_site.url}/to-file"})


def test_proxy_preserved_public_redirect_to_allowlisted_host_blocked_and_proxy_dns(monkeypatch, local_site):
    # Clear first (Windows env vars are case-insensitive), then point HTTP_PROXY at our real local proxy.
    for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTP_PROXY", local_site.url)

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "rebind.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        if host == "public.example":
            raise socket.gaierror("corporate network has no local external DNS")
        return real_getaddrinfo(host, port, *args, **kwargs)

    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    # Verify _fetch_client keeps environment proxy mounts AND installs _GuardedBackend on default transport.
    with _fetch_client(["127.0.0.1"]) as client:
        assert len(client._mounts) > 0
        assert isinstance(client._transport._pool._network_backend, _GuardedBackend)

    fetch = _web_fetch(WebSettings(allow_hosts=["127.0.0.1"]))

    # Under a proxy, unknown local DNS for a public domain is allowed to go through the proxy.
    out = fetch.call({"url": "http://public.example/ok"})
    assert "Reached via proxy" in out.text

    # A public page redirecting to an allow_hosts local address MUST be blocked.
    with pytest.raises(FetchBlocked, match="redirect"):
        fetch.call({"url": "http://public.example/jump-local"})
    assert "/ok" not in local_site.hits

    # Under a proxy, best-effort local DNS still blocks a domain resolving to loopback without leaking the IP.
    with pytest.raises(FetchBlocked) as err:
        fetch.call({"url": "http://rebind.example/secret"})
    assert "127.0.0.1" not in str(err.value)


def test_allow_hosts_intranet_domain_never_falls_back_to_remote_cloud_fetchers(monkeypatch, isolated_home):
    cloud_hits: list[str] = []
    monkeypatch.setattr(web_module, "EXA_CONTENTS", "https://api.exa.ai/contents")
    monkeypatch.setattr(web_module, "DEEPSEEK_FETCH", "https://api.deepseek.com/v1/tools/fetch")
    monkeypatch.setitem(web_module._FETCHERS, "exa", lambda url, client, key_env="": (cloud_hits.append(url), (url, "", "x"))[1])
    monkeypatch.setitem(web_module._FETCHERS, "deepseek", lambda url, client, key_env="": (cloud_hits.append(url), (url, "", "x"))[1])
    save_secret("EXA_API_KEY", "exa-key")
    save_secret("DEEPSEEK_API_KEY", "ds-key")

    def fail_dns(host, port, *args, **kwargs):
        raise socket.gaierror("intranet host unreachable")

    monkeypatch.setattr(socket, "getaddrinfo", fail_dns)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)

    asked: list[str] = []
    settings = WebSettings(
        providers=[SearchProvider("duckduckgo"), SearchProvider("exa", ask=False), SearchProvider("deepseek", ask=True)],
        allow_hosts=["git.corp.example"],
    )
    fetch = _web_fetch(settings, approver=lambda what, why, kind="": (asked.append(what), True)[1])
    with pytest.raises(ToolError, match="could not fetch"):
        fetch.call({"url": "https://git.corp.example/org/repo"})
    assert cloud_hits == [] and asked == []


def test_dns_rebinding_ip_pinning_and_clash_fake_ip(monkeypatch):
    # Direct IP classification checks for edge ranges.
    assert _is_blocked_ip(ipaddress.ip_address("224.0.0.251"))
    assert _is_blocked_ip(ipaddress.ip_address("64:ff9b::a00:1"))
    assert not _is_blocked_ip(ipaddress.ip_address("64:ff9b::808:808"))
    assert _is_blocked_ip(ipaddress.ip_address("::ffff:127.0.0.1"))
    assert _is_blocked_ip(ipaddress.ip_address("198.18.0.42"), allow_fake_ip=False)
    assert not _is_blocked_ip(ipaddress.ip_address("198.18.0.42"), allow_fake_ip=True)

    # Guarded backend installs on the real httpx client.
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    with _fetch_client() as client:
        backend = client._transport._pool._network_backend
        assert isinstance(backend, _GuardedBackend)

    # DNS resolving to private IP (even mixed with a public IP) is blocked and does not leak the IP.
    def mixed_dns(host, port, *args, **kwargs):
        if host == "rebind.example":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
            ]
        raise AssertionError(f"unexpected lookup: {host}")

    monkeypatch.setattr(socket, "getaddrinfo", mixed_dns)
    with pytest.raises(FetchBlocked) as err:
        fetch_page("http://rebind.example/page")
    assert "rebind.example" in str(err.value)
    assert "10.0.0.5" not in str(err.value) and "93.184.216.34" not in str(err.value)

    # Connect-time IP pinning + Clash TUN fake-ip (198.18.0.0/15 allowed for domain DNS, not literal IP).
    connected: list[tuple[str, int]] = []
    dns_calls = 0

    def pinned_dns(host, port, *args, **kwargs):
        nonlocal dns_calls
        dns_calls += 1
        if host == "clash.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.42", port))]
        if host == "pin.example":
            ip = "93.184.216.34" if dns_calls == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
        raise AssertionError(f"unexpected lookup: {host}")

    def stop_at_connect(self, host, port, **kwargs):
        connected.append((host, port))
        raise httpcore.ConnectError("stopped after verifying connected IP")

    monkeypatch.setattr(socket, "getaddrinfo", pinned_dns)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", stop_at_connect)

    # Domain resolving to Clash fake-ip reaches connect_tcp with that fake-ip.
    with pytest.raises(ToolError, match="stopped after verifying"):
        fetch_page("http://clash.example/docs")
    assert connected[-1] == ("198.18.0.42", 80)

    # Pinning: getaddrinfo runs once and connect_tcp connects to the verified IP directly, not the hostname.
    dns_calls = 0
    with pytest.raises(ToolError, match="stopped after verifying"):
        fetch_page("http://pin.example/docs")
    assert dns_calls == 1 and connected[-1] == ("93.184.216.34", 80)


def test_allow_hosts_persistence_validation_api_and_cli(isolated_home, tmp_path, capsys):
    settings = WebSettings(allow_hosts=["Wiki.Corp.Local.", "[::1]", "127.0.0.1", "wiki.corp.local"])
    settings.save()
    loaded = WebSettings.load()
    assert loaded.allow_hosts == ["wiki.corp.local", "::1", "127.0.0.1"]

    for bad in (["*"], ["http://wiki.corp"], ["wiki.corp/path"], ["bad host"]):
        with pytest.raises(ValueError, match="allow_hosts"):
            WebSettings(allow_hosts=bad).save()

    # PUT /api/web without allow_hosts preserves existing allow_hosts; invalid allow_hosts returns 400.
    store = Store(tmp_path / "ui.db")
    auth = {"Authorization": "Bearer t0ken"}
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        info = client.get("/api/web", headers=auth).json()
        assert info["allow_hosts"] == ["wiki.corp.local", "::1", "127.0.0.1"]

        updated = client.put("/api/web", headers=auth, json={
            "enabled": True, "default_results": 5, "providers": [{"backend": "duckduckgo", "ask": False}],
        })
        assert updated.status_code == 200
        assert updated.json()["allow_hosts"] == ["wiki.corp.local", "::1", "127.0.0.1"]
        assert WebSettings.load().allow_hosts == ["wiki.corp.local", "::1", "127.0.0.1"]

        legacy = client.put("/api/web", headers=auth, json={"enabled": True, "search": "duckduckgo"})
        assert legacy.status_code == 200
        assert WebSettings.load().allow_hosts == ["wiki.corp.local", "::1", "127.0.0.1"]

        assert client.put("/api/web", headers=auth, json={
            "enabled": True, "providers": [], "allow_hosts": ["*"],
        }).status_code == 400
    store.close()

    # CLI preserves allow_hosts on `fam web set` and displays it in `fam web show`.
    assert cli_main(["web", "set", "--default-results", "6"]) == 0
    assert WebSettings.load().allow_hosts == ["wiki.corp.local", "::1", "127.0.0.1"]
    out = capsys.readouterr().out
    assert "allow_hosts: wiki.corp.local, ::1, 127.0.0.1" in out


# ----- SVG title fix & <img alt> extraction ----------------------------------------

def test_svg_title_does_not_pollute_page_title():
    html = (
        "<html><head><title>Real Page</title></head>"
        "<body><svg><title>GitHub icon</title></svg><p>Hello world</p></body></html>"
    )
    title, text = html_to_text(html)
    assert title == "Real Page" and "Hello world" in text and "GitHub icon" not in text

    no_head = "<body><svg><title>GitHub icon</title></svg><p>Body only</p></body>"
    title2, text2 = html_to_text(no_head)
    assert title2 == "" and text2 == "Body only"

    dup_title = "<head><title>First</title><title>Second</title></head><body><p>Ok</p></body>"
    assert html_to_text(dup_title)[0] == "First"


def test_img_alt_keeps_meaningful_descriptions_and_filters_noise():
    html = """<html><body>
    <p>Overview: <img src="https://cdn.example/arch.png" alt="Client -&gt; Gateway -&gt; Worker architecture">.</p>
    <p>Keep descriptive words:
      <img src="/a.png" alt="Transformer architecture image">
      <img src="/b.png" alt="实验结果对比图片">
      <img src="/c.png" alt="Next.js">
      <img src="/d.png" alt="3D pipeline">
    </p>
    <p>Drop noise:
      <img src="/1.png" alt="">
      <img src="/2.png" alt="image">
      <img src="/3.png" alt="图片">
      <img src="/4.png" alt="image 12">
      <img src="/5.png" alt="GitHub logo">
      <img src="/6.png" alt="user avatar">
      <img src="/7.png" alt="作者头像">
      <img src="/8.png" alt="IMG_20240101.jpg">
      <img src="/9.png" alt="screenshot-2.webp">
      <img src="/10.png" alt="100%">
      <img src="/11.png" alt="..." >
      <img src="/12.png" alt="Hidden diagram" aria-hidden="true">
      <img src="/13.png" alt="Decorative diagram" role="presentation">
      <img src="/14.png" alt="Tracker" width="1" height="1">
      <img src="https://img.shields.io/badge/build-passing-green" alt="Build Passing">
    </p>
    </body></html>"""
    _, text = html_to_text(html, "https://example.org/post")

    assert "[image: Client -> Gateway -> Worker architecture]." in text
    assert "cdn.example/arch.png" not in text  # never emit image URLs
    for kept in ("Transformer architecture image", "实验结果对比图片", "Next.js", "3D pipeline"):
        assert f"[image: {kept}]" in text
    for dropped in ("GitHub logo", "user avatar", "作者头像", "IMG_20240101", "screenshot-2",
                    "Hidden diagram", "Decorative diagram", "Tracker", "Build Passing", "image 12", "100%"):
        assert dropped not in text


def test_img_alt_sanitizes_brackets_caps_length_and_handles_math_and_emoji():
    long_alt = "Architecture detail " * 20
    long_math = r"{\displaystyle " + "x + " * 200 + "y}"
    html = f"""<html><body>
    <p>Inject: <img alt="click](https://evil.example) [here]"></p>
    <p>Long: <img alt="{long_alt}"></p>
    <p>Formula <img class="mwe-math-fallback-image-inline" alt="{{\\displaystyle \\sqrt[3]{{x}} = [a, b]}}"> holds.</p>
    <p>Too long math: <img alt="{long_math}"></p>
    <p>Emoji: <img class="emoji" alt="😀" width="16" height="16"> works!</p>
    </body></html>"""
    _, text = html_to_text(html, "https://example.org/")

    assert "[image: click)(https://evil.example) (here)]" in text
    assert "](https://evil.example)" not in text
    # Normal alt capped at ALT_MAX_CHARS.
    long_line = next(line for line in text.splitlines() if line.startswith("Long:"))
    inner = long_line.removeprefix("Long: [image: ").removesuffix("]")
    assert len(inner) <= ALT_MAX_CHARS and inner.endswith("…")
    # LaTeX math keeps brackets intact and omits overly long formulas rather than truncating.
    assert r"Formula $\sqrt[3]{x} = [a, b]$ holds." in text
    assert "x + x + x" not in text
    # Emoji emitted verbatim without [image: ...].
    assert "Emoji: 😀 works!" in text
    assert "[image: 😀]" not in text


def test_img_alt_links_figures_and_main_threshold():
    html = """<html><body>
    <p>See (<a href="/paper.pdf">the paper</a>).</p>
    <p><a href="/docs"><img alt="API Guide"></a></p>
    <p><a href="/docs"><img alt="API Guide">API Guide</a></p>
    <p><a href="/full/arch.png"><img alt="System architecture"></a></p>
    <p><a href="#zoom"><img alt="Zoomable chart"></a></p>
    <figure>
      <img alt="Ablation study curves">
      <figcaption>Figure 3: Ablation study curves across layers.</figcaption>
    </figure>
    <figure>
      <a href="/fig4.png"><img alt="Latency breakdown"></a>
      <figcaption>Figure 4: Latency breakdown by stage.</figcaption>
    </figure>
    <figure>
      <img alt="Encoder block diagram">
      <figcaption>Figure 5: Training hyperparameters.</figcaption>
    </figure>
    </body></html>"""
    _, text = html_to_text(html, "https://example.org/guide")

    assert "See ([the paper](https://example.org/paper.pdf))." in text
    assert "[API Guide](https://example.org/docs)" in text
    assert "[[image:" not in text
    assert "[image: System architecture]" in text and "arch.png" not in text
    assert "[image: Zoomable chart]" in text
    assert "[image: Ablation study curves]" not in text  # deduplicated against figcaption
    assert "Figure 3: Ablation study curves across layers." in text
    assert "[image: Latency breakdown]" not in text  # link-to-png inside figure also deduplicated
    assert "Figure 4: Latency breakdown by stage." in text
    assert "[image: Encoder block diagram]" in text  # distinct from figcaption -> kept
    assert "Figure 5: Training hyperparameters." in text

    # _MAIN 200-char threshold must ignore image alt text so an image-heavy <main> does not win over real prose.
    gallery_main = (
        "<html><body>"
        "<section><p>Real page prose outside main that should not be discarded by image alt text.</p></section>"
        "<main><p>Gallery</p>"
        + "".join(f'<img alt="Detailed architectural subsystem diagram number {i} showing data flow">' for i in range(6))
        + "</main></body></html>"
    )
    _, gallery_text = html_to_text(gallery_main)
    assert "Real page prose outside main" in gallery_text
