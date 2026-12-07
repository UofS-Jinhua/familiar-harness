"""H10a: one cost limit per task, shared by the main agent, its sub-agents and its reviewers."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from familiar.agent import ChatSession
from familiar.audit import collect, summarize
from familiar.cli.main import main
from familiar.server import create_app
from familiar.server.runner import RunRequest
from familiar.store import Store
from tests.test_workspace_ui import BROWSER, browser_page, ui_server, wait_setting

REQUEST = 0.125  # USD: 100 prompt tokens at $1,250 per million, nothing for the output; adds up exactly
NOTES = ("## Done\nLooked through the project files one pattern at a time.\n\n## Next\n"
         "Look at the remaining patterns and then finish with a summary of what was found.")
FINISH = ("finish", {"success": True, "summary": "done"})


@pytest.fixture
def priced(registry):
    registry.models["test"].price_input, registry.models["test"].price_output = 1250.0, 0.0
    return registry


@pytest.fixture
def store():
    with closing(Store()) as value:
        yield value


def globs(llm, count, start=0):
    """Distinct calls: the same call three times running is a stall (H18d)."""
    for n in range(start, start + count):
        llm.add_tool_calls([("Glob", {"pattern": f"*.{n}"})])


def session(registry, project, store, events, **options):
    return ChatSession(registry, project, store=store, on_event=events.append, isolate=False, subtasks=False,
                       model_commit_messages=False, edit_diagnostics=False, **options)


def budget_rules(events):
    return [(e["action"], e["detail"]) for e in events if e["type"] == "rule" and e["rule"] == "budget"]


def tool_messages(request):
    return [m["content"] for m in request["messages"] if m["role"] == "tool"]


def test_the_limit_stops_with_notes_and_continue_starts_a_fresh_budget(llm, priced, project, store):
    globs(llm, 8)
    llm.add_text(NOTES)
    events = []
    chat = session(priced, project, store, events, max_cost=1.0)
    result = chat.run("look through the project")

    assert not result.success and result.reason == "budget"
    assert result.notes == NOTES and "Stopped after reaching the cost limit ($1.00)" in result.summary
    # The notes request is paid too: the task ends one request past its limit.
    assert len(llm.requests) == 9 and result.cost == pytest.approx(9 * REQUEST)
    record = store.tasks(chat.chat_id)[-1]
    assert record.reason == "budget" and record.cost == pytest.approx(9 * REQUEST)
    assert record.state["notes"] == NOTES
    start = next(e for e in events if e["type"] == "task_start")
    assert start["max_cost"] == 1.0
    assert "cost limit" in llm.requests[-1]["messages"][-1]["content"]
    # Reminded once, at the seventh request ($0.875), forced once, before the ninth.
    assert budget_rules(events) == [("reminded", "spent $0.88 of the $1.00 cost limit"),
                                    ("forced", "spent $1.00 of the $1.00 cost limit")]
    assert sum("past 80% of the cost limit" in e["text"] for e in events if e["type"] == "notice") == 1
    # The status line shows the budget from then on, and not before.
    assert "budget" not in tool_messages(llm.requests[6])[-1]
    assert tool_messages(llm.requests[7])[-1].endswith("· budget $0.88/$1.00]")
    assert "· budget $1.00/$1.00]" in tool_messages(llm.requests[8])[-1]

    llm.add_tool_calls([FINISH])
    events.clear()
    again = chat.run("", continues=record.id)
    assert again.success and again.cost == pytest.approx(REQUEST)
    assert NOTES in llm.requests[-1]["messages"][1]["content"]
    assert budget_rules(events) == []

    summary = summarize(collect(store))
    assert summary["budget_tasks"] == 1 and summary["budget_reminded_tasks"] == 1
    assert main(["audit", "--json"]) == 0


def test_sub_agent_spends_from_the_same_budget_and_its_stop_stops_the_caller(llm, priced, project, store):
    priced.models["test"].context_length = 120_000  # room for a sub-agent's window
    llm.add_tool_calls([("Task", {"instructions": "look through the project", "read_only": True})])  # $0.125
    globs(llm, 3)  # the sub-agent: $0.25, $0.375, $0.50 -- the limit
    llm.add_text("Sub-agent " + NOTES)  # its notes: $0.625
    llm.add_text(NOTES)  # the caller's: $0.75
    events = []
    chat = ChatSession(priced, project, store=store, on_event=events.append, isolate=False,
                       model_commit_messages=False, max_cost=0.5)
    result = chat.run("look through the project")

    assert result.reason == "budget" and result.notes == NOTES and len(llm.requests) == 6
    record = store.tasks(chat.chat_id)[-1]
    assert record.cost == pytest.approx(6 * REQUEST) == result.cost
    child = store.tasks(chat.chat_id, parent_id=record.id)[0]
    assert child.reason == "budget" and child.cost == pytest.approx(4 * REQUEST)
    child_events = store.events(child.id)
    assert [action for action, _ in budget_rules(child_events)] == ["reminded", "forced"]
    report = next(e for e in events if e["type"] == "tool_result" and e["name"] == "Task")["output"]
    assert "did not finish (budget)" in report
    # The caller stopped before asking its model again: its last request is the notes request.
    assert [action for action, _ in budget_rules(events)] == ["forced"]
    assert "cost limit" in llm.requests[-1]["messages"][-1]["content"]


def test_review_spends_from_the_same_budget_and_gives_no_verdict_at_the_limit(llm, priced, project, store):
    llm.add_tool_calls([("Write", {"file_path": "one.txt", "content": "one\n"})])  # $0.125
    llm.add_tool_calls([FINISH])  # $0.25
    llm.add_tool_calls([("Read", {"file_path": "one.txt"})])  # the reviewer: $0.375, the limit
    llm.add_text("Reviewer " + NOTES)  # its notes: $0.50
    events = []
    chat = session(priced, project, store, events, max_cost=0.375, review=True)
    result = chat.run("write one.txt")

    assert result.success and result.reason == "finished" and len(llm.requests) == 4
    assert result.cost == pytest.approx(4 * REQUEST) == store.tasks(chat.chat_id)[-1].cost
    review = next(e for e in events if e["type"] == "review")
    assert "the review did not finish (budget)" in review["skipped"]
    assert [action for action, _ in budget_rules(events)] == ["reminded", "forced"]


def test_review_started_past_the_limit_sends_nothing(llm, priced, project, store):
    llm.add_tool_calls([("Write", {"file_path": "one.txt", "content": "one\n"})])
    llm.add_tool_calls([FINISH])  # $0.25, the limit, in the step that finishes
    events = []
    chat = session(priced, project, store, events, max_cost=0.25, review=True)
    result = chat.run("write one.txt")
    assert result.success and len(llm.requests) == 2 and result.cost == pytest.approx(2 * REQUEST)
    assert "Not started: the task had already reached its cost limit" in next(
        e for e in events if e["type"] == "review")["skipped"]


@pytest.mark.parametrize("max_cost,price", [(0.0, 1250.0), (0.25, 0.0)], ids=["no-limit", "free-model"])
def test_no_limit_or_a_free_model_runs_on(llm, registry, project, store, max_cost, price):
    registry.models["test"].price_input = price
    globs(llm, 6)
    llm.add_tool_calls([FINISH])
    events = []
    result = session(registry, project, store, events, max_cost=max_cost).run("look through the project")
    assert result.success and result.cost == pytest.approx(7 * price * 100 / 1e6)
    assert budget_rules(events) == [] and not any("budget" in m for r in llm.requests for m in tool_messages(r))


@pytest.mark.parametrize("max_cost,extended", [(0.5, False), (0.0, True)])
def test_no_step_extension_past_the_limit(llm, priced, project, store, max_cost, extended):
    for n in range(4):  # a new file each step: visible progress
        llm.add_tool_calls([("Write", {"file_path": f"f{n}.txt", "content": "x\n"})])
    llm.add_text(NOTES)
    if extended:
        llm.add_tool_calls([FINISH])
    events = []
    result = session(priced, project, store, events, max_cost=max_cost, max_steps=4,
                     step_extension="auto").run("write four files")
    extensions = [e for e in events if e["type"] == "rule" and e["rule"] == "step-extension"]
    assert bool(extensions) == extended
    assert result.reason == ("finished" if extended else "budget")


def test_without_the_budget_rule_the_limit_changes_nothing(llm, priced, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "stall,step-extension")
    runs = []
    for max_cost in (0.25, 0.0):
        before = len(llm.requests)
        globs(llm, 4)
        llm.add_tool_calls([FINISH])
        events = []
        result = session(priced, project, store, events, max_cost=max_cost).run("look through the project")
        assert result.success and result.cost == pytest.approx(5 * REQUEST)
        runs.append(([r["messages"] for r in llm.requests[before:]],
                     [{k: v for k, v in e.items() if k not in ("elapsed", "ttft", "tokens_per_second")}
                      for e in events if e["type"] in ("task_start", "rule", "notice", "usage")]))
    assert runs[0] == runs[1]
    assert "max_cost" not in next(e for e in runs[0][1] if e["type"] == "task_start")


@pytest.mark.parametrize("value,expected", [(None, 1.0), (-1, 0.0), ("lots", 0.0), ("0.5", 0.5), (2, 2.0), (0, 0.0)])
def test_setting_is_read_once_at_the_request(value, expected):
    assert RunRequest(".", "t", max_cost=value).max_cost == expected


def max_cost_of(store, chat_id):
    return next(e for e in store.events(store.tasks(chat_id)[-1].id) if e["type"] == "task_start")["max_cost"]


def test_cli_flag_else_the_setting(llm, registry, project):
    registry.save()
    with closing(Store()) as store:
        store.save_settings({"max_cost": 0.5})
    for flag, expected in (([], 0.5), (["--max-cost", "0.25"], 0.25), (["--max-cost", "-3"], 0.0)):
        llm.add_tool_calls([FINISH])
        assert main(["run", "-w", str(project), "--no-subtasks", "--plain-commits", "--yes", *flag, "do it"]) == 0
        with closing(Store()) as store:
            assert max_cost_of(store, store.latest_chat(project)) == expected


def test_web_request_carries_the_limit_into_the_agent(llm, registry, project, store):
    from tests.test_server import wait_for

    registry.save()
    llm.add_tool_calls([FINISH])
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        with client.websocket_connect("/ws?token=token") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(project), "task": "do it", "max_cost": 2,
                          "subtasks": False, "plain_commits": True})
            _, events = wait_for(ws, "task_finished")
    assert next(e for e in events if e["type"] == "task_start")["max_cost"] == 2.0


def test_peer_reads_its_own_setting_into_the_agent(llm, registry, project, store, world):
    from tests.test_peer import DESKTOP, H, acting_app, wait_idle

    store.save_settings({"max_cost": 0.3})
    app, runner = acting_app(store, registry, project)
    llm.add_tool_calls([FINISH])
    with TestClient(app, client=(DESKTOP, 50000)) as client:
        response = client.post("/peer/run", headers=H, json={"task": "do it", "folder": str(project)})
        assert response.status_code == 200
        wait_idle(runner)
    assert max_cost_of(store, response.json()["chat_id"]) == 0.3


COST_ITEM = "[...document.querySelectorAll('.statusbar .status-item')].find(e => e.querySelector('.codicon-credit-card'))"


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
@pytest.mark.parametrize("language", ["en", "zh-Hans"])
def test_shipped_ui_status_bar_quick_input_and_settings_row(llm, registry, project, tmp_path, language):
    en = language == "en"
    registry.save()
    with closing(Store()) as store:
        store.open_folder(project)
        chat = store.new_chat(project, "Cost limit UI")
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": language})
    llm.add_tool_calls([FINISH])
    llm.add_text("Cost limit UI")
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.wait(f"{COST_ITEM}?.innerText.trim() === '$1.00'")
        # The status bar item opens the same kind of box as the step limit.
        page.js(f"{COST_ITEM}.click()")
        page.wait("document.querySelector('.quick-box')?.value === '1'")
        assert ("US dollars" if en else "美元") in page.js("document.querySelector('.quick-prompt').innerText")
        page.js("document.querySelector('.quick-box').select()")
        page.cdp.call("Input.insertText", {"text": "0"})
        page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter",
                                                  "windowsVirtualKeyCode": 13})
        wait_setting(url, "max_cost", 0)
        page.wait(f"{COST_ITEM}?.innerText.trim() === {'No cost limit' if en else '不限花费'!r}")
        page.shot(f"cost-limit-status-{language}")
        # The command palette has it too.
        page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: 'F1'}))")
        label = "Agent: Set the Cost Limit…" if en else "助手：设置花费上限…"
        page.wait(f"[...document.querySelectorAll('.quick-label')].some(e => e.innerText === {label!r})")
        page.cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape",
                                                  "windowsVirtualKeyCode": 27})
        # Settings → General → New tasks, beside the step limit.
        page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
        field = f"document.querySelector('input[aria-label=\"{'Cost limit' if en else '花费上限'}\"]')"
        page.wait(f"{field}?.value === '0'")
        assert page.js(f"{field}.closest('section').innerText.includes({'Step limit' if en else '步数上限'!r})")
        page.js(f"{field}.focus(); {field}.select()")
        page.cdp.call("Input.insertText", {"text": "0.5"})
        page.js(f"{field}.blur()")
        wait_setting(url, "max_cost", 0.5)
        page.shot(f"cost-limit-settings-{language}")
        page.click('.settings-dialog [aria-label="Close"]' if en else '.settings-dialog [aria-label="关闭"]')
        page.wait(f"{COST_ITEM}?.innerText.trim() === '$0.50'")
        # A task sent from the page carries the limit.
        page.js("[...document.querySelectorAll('.chat-row')].find(r => r.innerText.includes('Cost limit UI')).click()")
        page.js("document.querySelector('.composer textarea').focus()")
        page.cdp.call("Input.insertText", {"text": "do it"})
        page.click(".composer-actions button.primary")
        page.wait("[...document.querySelectorAll('.main .finish')].some(e => e.innerText.includes('done'))")
        with closing(Store()) as store:
            assert max_cost_of(store, chat) == 0.5
