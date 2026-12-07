"""H3c: real step diffs, scripted reviewers, bounded rollback and rework escalation."""

from contextlib import closing
from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

from familiar.agent import ChatSession
from familiar.agent.chat import REOPEN_BASE_GONE
from familiar.agent.checks import UNVERIFIED, VERIFIED
from familiar.audit import collect, summarize
from familiar.cli.main import main
from familiar.models.registry import ModelSpec, Provider, RoleSpec
from familiar.server import create_app
from familiar.server.runner import RunRequest
from familiar.store import Store
from familiar.worktree import git
from tests.test_workspace_ui import BROWSER, browser_page, ui_server, wait_setting

PYTHON = f'"{Path(sys.executable).as_posix()}"'
CHECK = f"{PYTHON} check.py"
FINISH = ("finish", {"success": True, "summary": "done"})
RULES = "checkpoints,step-review,plan-checks,step-rework,step-evidence,stale-checks,plan-handoff"


@pytest.fixture(autouse=True)
def rules(monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", RULES)


@pytest.fixture
def cloud(registry, llm):
    registry.providers["cloud"] = Provider("cloud", llm.base_url, local=False)
    registry.models["cloud"] = ModelSpec("cloud", "cloud", "review-model", context_length=8192,
                                         price_input=1, price_output=2, switchable=True)
    registry.roles["reviewer"] = RoleSpec(model="cloud", thinking=False)
    return registry


@pytest.fixture
def store():
    with closing(Store()) as value:
        yield value


@pytest.fixture
def repo(project):
    git.git("init", "-q", "-b", "main", cwd=project)
    git.git("config", "user.name", "Test", cwd=project)
    git.git("config", "user.email", "test@example.com", cwd=project)
    (project / "base.txt").write_text("baseline\n", encoding="utf-8")
    git.git("add", ".", cwd=project)
    git.git("commit", "-qm", "initial", cwd=project)
    return project


def queue(llm, *calls):
    for call in calls:
        llm.add_tool_calls([call])


def write(name="one.txt", content="new\n"):
    return "Write", {"file_path": name, "content": content}


def plan(count=1, check=""):
    return "Plan", {"steps": [{"step": f"outcome {i}", "accept": f"acceptance {i}", "check": check}
                               for i in range(1, count + 1)]}


def done(*ids):
    return "Plan", {"update": [{"id": i, "status": "completed"} for i in ids]}


def review(clean=True, findings="checked the step"):
    return "finish", {"success": clean, "summary": findings}


def reviews(events):
    return [e for e in events if e["type"] == "step_review"]


def session(registry, root, store, events, **options):
    return ChatSession(registry, root, store=store, on_event=events.append, subtasks=False,
                       model_commit_messages=False, approver=lambda *_: True, edit_diagnostics=False, **options)


def reopened_task(llm, registry, root, store, *, isolate=False):
    """Write the fix on a reopened step, then run out of steps before marking it complete."""
    queue(llm, plan(), write(), done(1), review(False, "one.txt needs a greeting"),
          ("Read", {"file_path": "one.txt"}), write(content="hello\n"))
    llm.add_text("## Next\nMark step 1 complete.\n\n## Done\nWrote the greeting.")
    chat = session(registry, root, store, [], isolate=isolate, step_review="on", max_steps=5)
    assert chat.run("write a greeting").reason == "max_steps"
    return chat


def reopen_refs(chat):
    if chat.worktree is not None:
        directory, args = chat.worktree.repo, ()
    else:
        directory = chat.snapshot.git_dir
        args = (f"--git-dir={directory}",)
    refs = git.out(*args, "for-each-ref", "--format=%(refname) %(objectname)", git.REOPEN_REFS, cwd=directory)
    return dict(line.split() for line in refs.splitlines())


@pytest.mark.parametrize("local,count,lines,mode,expected", [
    (True, 4, 41, "auto", False), (False, 3, 41, "auto", False),
    (False, 4, 40, "auto", False), (False, 4, 41, "auto", True),
    (True, 1, 1, "on", True), (False, 4, 41, "off", False),
])
def test_policy_conditions(llm, cloud, project, store, local, count, lines, mode, expected):
    if local:
        cloud.roles["reviewer"] = RoleSpec(model="test", thinking=False)
    queue(llm, plan(count), write(content="".join(f"line {i}\n" for i in range(lines))), done(1))
    if expected:
        queue(llm, review())
    queue(llm, FINISH)
    events = []
    result = session(cloud, project, store, events, step_review=mode).run("implement outcomes")
    assert result.success
    assert len(reviews(events)) == int(expected)
    if expected:
        prompt = llm.requests[3]["messages"][1]["content"]
        assert "implement outcomes" in prompt and "Step 1: outcome 1" in prompt and "Accept: acceptance 1" in prompt
        assert reviews(events)[0]["round"] == 1 and not reviews(events)[0]["escalation"]


def test_on_skips_an_empty_step_diff(llm, registry, project, store):
    queue(llm, plan(), done(1), FINISH)
    events = []
    assert session(registry, project, store, events, step_review="on").run("record only").success
    assert not reviews(events)


@pytest.mark.parametrize("isolate", [False, True])
def test_only_the_step_diff_is_reviewed_and_git_state_is_preserved(llm, cloud, repo, store, isolate):
    queue(llm, plan(2), write(), done(1), review(), write("two.txt", "second\n"), done(2), review(), FINISH)
    events, states = [], []
    chat = session(cloud, repo, store, events, isolate=isolate, step_review="on")

    def observe(event):
        events.append(event)
        if event["type"] in ("checkpoint", "step_review"):
            root = chat.agent.workspace.root
            args = () if isolate else (f"--git-dir={chat.snapshot.git_dir}", f"--work-tree={root}")
            index = Path(git.out(*args, "rev-parse", "--path-format=absolute", "--git-path", "index", cwd=root))
            state = (index.read_bytes(), git.head(root), (root / "base.txt").read_bytes())
            if event["type"] == "checkpoint":
                states.append(state)
            else:
                assert state == states[-1]

    chat.on_event = observe
    assert chat.run("two distinct outcomes").success
    prompts = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"]
    assert len(prompts) == 2
    assert "+new" in prompts[0] and "baseline" not in prompts[0]
    assert "+second" in prompts[1] and "one.txt" not in prompts[1]
    assert [e["steps"] for e in reviews(events)] == [[1], [2]]


def test_first_worktree_diff_uses_the_tasks_starting_head(llm, cloud, repo, store):
    queue(llm, plan(), write(), done(1), review(), FINISH)
    events = []
    chat = session(cloud, repo, store, events, step_review="on")

    def observe(event):
        events.append(event)
        if event["type"] == "tool_call" and event["name"] == "Write":
            root = chat.worktree.path
            (root / "committed.txt").write_text("committed during task\n", encoding="utf-8")
            git.git("add", "committed.txt", cwd=root)
            git.git("commit", "-qm", "intermediate commit", cwd=root)

    chat.on_event = observe
    assert chat.run("review all changes since task start").success
    prompt = next(r for r in llm.requests if r["model"] == "review-model")["messages"][1]["content"]
    assert "+committed during task" in prompt and "+new" in prompt


def test_findings_reopen_once_second_findings_are_said_and_third_completion_is_not_reviewed(llm, cloud, project, store):
    queue(llm, plan(), write(), done(1), review(False, "one.txt needs a greeting"),
          ("Read", {"file_path": "one.txt"}), write(content="hello\n"), done(1),
          review(False, "one.txt needs punctuation"),
          ("Plan", {"update": [{"id": 1, "status": "in_progress"}]}),
          write(content="hello!\n"), done(1), FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    assert chat.run("write a greeting").success
    assert [e["round"] for e in reviews(events)] == [1, 2]
    first = next(i for i, e in enumerate(events) if e["type"] == "step_review")
    reopened = next(e for e in events[first + 1:] if e["type"] == "plan")["steps"][0]
    assert reopened["status"] == "in_progress" and reopened["by"] == ""
    second = next(i for i, e in enumerate(events) if e["type"] == "step_review" and e["round"] == 2)
    next_call = next(i for i in range(second + 1, len(events)) if events[i]["type"] == "tool_call")
    assert not any(e["type"] == "plan" for e in events[second + 1:next_call])
    for index, finding in [(4, "one.txt needs a greeting"), (8, "one.txt needs punctuation")]:
        tools = [m["content"] for m in llm.requests[index]["messages"] if m["role"] == "tool"]
        assert f"Review of step 1 found: {finding}. Fix this before moving on." in tools[-1]
    second_tool = [m["content"] for m in llm.requests[8]["messages"] if m["role"] == "tool"][-1]
    assert "plan 1/1 done" in second_tool


def test_two_steps_completed_together_are_one_review(llm, cloud, project, store):
    queue(llm, plan(2), write(), done(1, 2), review(False, "both outcomes need tests"),
          ("finish", {"success": False, "summary": "tests missing"}))
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    chat.run("two outcomes")
    assert [e["steps"] for e in reviews(events)] == [[1, 2]]
    prompt = llm.requests[3]["messages"][1]["content"]
    assert "Step 1: outcome 1" in prompt and "Step 2: outcome 2" in prompt
    tools = [m["content"] for m in llm.requests[4]["messages"] if m["role"] == "tool"]
    assert "Review of step 1 found:" in tools[-1] and "Review of step 2 found:" in tools[-1]
    assert all(s.status == "in_progress" and s.by == "" for s in chat.agent._plan.steps)


def test_a_check_tick_reviews_and_reruns_only_that_steps_check(llm, cloud, project, store):
    (project / "check.py").write_text("print('STEP-CHECK-OUTPUT')\n", encoding="utf-8")
    other = f'{PYTHON} -m compileall -q check.py'
    queue(llm, plan(check=CHECK), ("Bash", {"command": other}), write(), ("Bash", {"command": CHECK}),
          review(), FINISH)
    events = []
    assert session(cloud, project, store, events, step_review="on").run("verify one outcome").success
    assert len(reviews(events)) == 1
    prompt = llm.requests[4]["messages"][1]["content"]
    assert "STEP-CHECK-OUTPUT" in prompt and "check.py" in prompt and "compileall" not in prompt
    rerun = next(e for e in events if e["type"] == "checks_rerun")
    assert rerun["count"] == 1 and rerun["failed"] == 0


def test_finish_supplement_does_not_review(llm, cloud, project, store):
    (project / "check.py").write_text("print('passed')\n", encoding="utf-8")
    queue(llm, plan(check=CHECK), ("Bash", {"command": CHECK}), write(), FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    assert chat.run("complete at finish").success
    assert chat.agent._plan.steps[0].by == "check" and not reviews(events)
    assert any(e["type"] == "checkpoint" for e in events)


def test_handoff_alignment_does_not_review(llm, cloud, project, store):
    queue(llm, plan(), write())
    llm.add_text("PLAN: 1=done\n## Done\nCreated one.txt.\n## Next\nFinish; no work remains.")
    queue(llm, FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")

    def observe(event):
        events.append(event)
        if event["type"] == "tool_result" and event.get("name") == "Write":
            chat.agent.request_handoff()

    chat.on_event = observe
    result = chat.run("finish after a handoff")
    assert result.sessions == 2 and result.success
    assert not reviews(events) and any(e["type"] == "checkpoint" for e in events)


@pytest.mark.parametrize("setting", ["step-review", "checkpoints", "off"])
def test_feature_and_checkpoint_switches_keep_the_old_behavior(llm, cloud, project, store, monkeypatch, setting):
    monkeypatch.setenv("FAMILIAR_RULES", setting)
    queue(llm, plan(), write(), done(1), FINISH)
    events = []
    assert session(cloud, project, store, events, step_review="on").run("old behavior").success
    assert not reviews(events)
    assert [r["model"] for r in llm.requests] == ["test-model"] * 4


@pytest.mark.parametrize("failure", ["error", "limit"])
def test_no_verdict_records_event_and_leaves_completion_alone(llm, cloud, project, store, failure):
    queue(llm, plan(), write(), done(1))
    if failure == "error":
        llm.add_error(400, "review unavailable")
    else:
        queue(llm, *[("Read", {"file_path": "one.txt"})] * 8)
        llm.add_text("## Next\nReview not finished; more inspection is needed before giving a verdict.")
    queue(llm, FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    assert chat.run("unreviewed completion").success
    assert reviews(events)[0]["clean"] is None
    assert chat.agent._plan.steps[0].status == "completed"
    tools = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert "Review of step" not in tools[-1]
    if failure == "limit":
        assert len([r for r in llm.requests if r["model"] == "review-model"]) == 9  # eight steps, then notes


def test_failed_git_checkpoint_disables_review_with_one_notice(llm, cloud, repo, store):
    queue(llm, plan(2), write(), done(1), done(2), FINISH)
    events = []
    chat = session(cloud, repo, store, events, step_review="on")

    def observe(event):
        events.append(event)
        if event["type"] == "plan" and not any(e["type"] == "notice" for e in events):
            git.git("update-ref", f"refs/familiar/checkpoints/{chat.task_id}", "HEAD", cwd=repo)

    chat.on_event = observe
    assert chat.run("cannot checkpoint").success
    assert not reviews(events)
    assert len([e for e in events if e["type"] == "notice" and "checkpoints disabled" in e["text"]]) == 1


@pytest.mark.parametrize("reviewer_cloud,allow,target,mode,feature,expected", [
    (True, False, True, "auto", True, True), (False, True, True, "auto", True, True),
    (False, False, True, "auto", True, False), (False, True, False, "auto", True, False),
    (True, True, True, "off", True, False), (True, True, True, "auto", False, False),
])
def test_third_failure_escalates_once_then_next_failure_stops(
        llm, cloud, project, store, monkeypatch, reviewer_cloud, allow, target, mode, feature, expected):
    (project / "check.py").write_text(
        "from pathlib import Path\nimport sys\nprint('FAILING-STEP-OUTPUT')\n"
        "sys.exit(int(Path('state.txt').read_text(encoding='utf-8')))\n", encoding="utf-8")
    if not reviewer_cloud:
        cloud.roles["reviewer"] = RoleSpec(model="test", thinking=False)
    cloud.models["cloud"].switchable = target
    if not feature:
        monkeypatch.setenv("FAMILIAR_RULES", RULES.replace(",step-review", ""))
    run = ("Bash", {"command": CHECK})
    queue(llm, plan(check=CHECK), write("state.txt", "1\n"), done(1), run, run, run)
    if expected:
        queue(llm, review(False, "state.txt must contain zero"), run)
    llm.add_text("## Next\nSet state.txt to zero and rerun check.py.\n## Done\nCreated state.txt with a failing value.")
    events = []
    chat = session(cloud, project, store, events, step_review=mode, allow_cloud=allow)
    result = chat.run("make the check pass")
    assert result.reason == "rework_limit" and not result.success
    assert len(reviews(events)) == int(expected)
    forced = [e for e in events if e["type"] == "rule" and e["rule"] == "step-rework" and e["action"] == "forced"]
    assert len(forced) == (2 if expected else 1)
    if expected:
        event = reviews(events)[0]
        assert event["escalation"] and event["round"] == 1 and event["model"] == "cloud"
        assert "escalation" in forced[0]["detail"]
        assert "failed its check 4 times" in result.summary
        prompt = next(r for r in llm.requests if r["model"] == "review-model")["messages"][1]["content"]
        assert "+1" in prompt and "FAILING-STEP-OUTPUT" in prompt
        tools = [m["content"] for m in llm.requests[7]["messages"] if m["role"] == "tool"]
        assert "state.txt must contain zero" in tools[-1] and "one more attempt" in tools[-1]
    else:
        assert "failed its check 3 times" in result.summary


def test_review_usage_and_audit_include_step_and_final_reviews(llm, cloud, project, store):
    queue(llm, plan(), write(), done(1), review(False, "missing detail"),
          ("Read", {"file_path": "one.txt"}), write(content="new detail\n"), done(1), review(), FINISH, review())
    events = []
    chat = session(cloud, project, store, events, step_review="on", review=True)
    result = chat.run("implement an outcome")
    usages = [e for e in events if e["type"] == "usage"]
    assert result.cost == pytest.approx(sum(e["cost"] for e in usages))
    assert result.total_tokens == sum(e["prompt_tokens"] + e["completion_tokens"] for e in usages)
    assert store.tasks(chat.chat_id)[-1].cost == result.cost
    summary = summarize(collect(store))
    assert summary["step_reviews"] == 2 and summary["step_review_findings"] == 1
    assert summary["step_review_escalations"] == 0
    assert summary["step_review_cost"] == pytest.approx(sum(e["cost"] for e in reviews(events)))
    assert result.cost > summary["step_review_cost"] > 0
    assert main(["audit", "--json"]) == 0


@pytest.mark.parametrize("value,expected", [(None, "auto"), ("invalid", "auto"), ("off", "off"), ("on", "on")])
def test_setting_is_normalized_at_request_boundary(value, expected):
    assert RunRequest(".", "t", step_review=value).step_review == expected


def add_entry_run(llm):
    queue(llm, plan(), write(), done(1), review(), FINISH)


def test_cli_reads_setting_into_agent(llm, registry, project):
    registry.save()
    with closing(Store()) as store:
        store.save_settings({"step_review": "on"})
    add_entry_run(llm)
    assert main(["run", "-w", str(project), "--no-subtasks", "--plain-commits", "--yes", "do it"]) == 0
    with closing(Store()) as store:
        assert len(reviews(store.events(store.tasks(store.latest_chat(project))[-1].id))) == 1


def test_web_request_carries_setting_into_agent(llm, registry, project, store):
    from tests.test_server import wait_for

    registry.save()
    add_entry_run(llm)
    with TestClient(create_app("token", store=store, static_dir=None)) as client:
        with client.websocket_connect("/ws?token=token") as ws:
            ws.receive_json()
            ws.send_json({"type": "run", "work_dir": str(project), "task": "do it", "step_review": "on",
                          "subtasks": False, "plain_commits": True})
            _, events = wait_for(ws, "task_finished")
    assert len(reviews(events)) == 1


def test_peer_reads_its_own_setting_into_agent(llm, registry, project, store, world):
    from tests.test_peer import DESKTOP, H, acting_app, wait_idle

    store.save_settings({"step_review": "on"})
    app, runner = acting_app(store, registry, project)
    add_entry_run(llm)
    with TestClient(app, client=(DESKTOP, 50000)) as client:
        response = client.post("/peer/run", headers=H, json={"task": "do it", "folder": str(project)})
        assert response.status_code == 200
        wait_idle(runner)
    assert len(reviews(store.events(store.tasks(response.json()["chat_id"])[-1].id))) == 1


def test_escalation_diff_starts_at_last_checkpoint_and_extra_attempt_can_pass(llm, cloud, project, store):
    (project / "check.py").write_text(
        "from pathlib import Path\nimport sys\nprint('CHECK-OUTPUT')\n"
        "sys.exit(int(Path('state.txt').read_text(encoding='utf-8')))\n", encoding="utf-8")
    run = ("Bash", {"command": CHECK})
    queue(llm, ("Plan", {"steps": [{"step": "first outcome"}, {"step": "passing check", "check": CHECK}]}),
          write("first.txt", "previous outcome\n"), done(1), write("state.txt", "1\n"), done(2), run, run, run,
          review(False, "write zero"), ("Read", {"file_path": "state.txt"}), write("state.txt", "0\n"), run, FINISH)
    events, indexes = [], []
    chat = session(cloud, project, store, events)

    def observe(event):
        events.append(event)
        index = chat.snapshot.git_dir / "index"
        if event["type"] == "tool_call" and event["name"] == "Bash":
            indexes.append(index.read_bytes())
        if event["type"] == "step_review":
            assert index.read_bytes() == indexes[-1]

    chat.on_event = observe
    assert chat.run("two outcomes").success
    assert len(reviews(events)) == 1 and reviews(events)[0]["escalation"]
    prompt = next(r for r in llm.requests if r["model"] == "review-model")["messages"][1]["content"]
    assert "first.txt" not in prompt and "+1" in prompt and "CHECK-OUTPUT" in prompt
    summary = summarize(collect(store))
    assert summary["step_review_escalations"] == 1 and summary["step_review_findings"] == 1
    assert chat.agent._plan.completed() == 2


@pytest.mark.skipif(BROWSER is None, reason="no Chrome, Edge or Chromium")
@pytest.mark.parametrize("width,language", [(1280, "en"), (390, "zh-Hans")])
def test_shipped_ui_saves_all_three_values_and_sends_setting(llm, registry, project, tmp_path, width, language):
    registry.save()
    with closing(Store()) as store:
        store.open_folder(project)
        chat = store.new_chat(project, "Step review UI")
        store.save_settings({"workspace_area": "projects", "projects_dir": str(project), "language": language})
    # The task and its automatic title each finish through the real scripted endpoint.
    add_entry_run(llm)
    llm.add_text("Step review UI")
    with ui_server(tmp_path) as url, browser_page(url) as page:
        page.cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False})
        page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
        label = "Step review" if language == "en" else "逐步审查"
        selector = f'[role=\"radiogroup\"][aria-label=\"{label}\"]'
        page.wait(f"!!document.querySelector('{selector}')")
        assert page.js(f"document.querySelectorAll('{selector} button')[1].getAttribute('aria-checked')") == "true"
        for index, value in [(0, "off"), (1, None), (2, "on")]:
            page.js(f"document.querySelectorAll('{selector} button')[{index}].click()")
            wait_setting(url, "step_review", value)
        assert page.js(f"[...document.querySelectorAll('{selector} button')].every(b => b.getBoundingClientRect().right <= innerWidth)")
        page.shot("step-review-settings", width=width)
        page.cdp.call("Page.reload")
        page.wait("!!document.querySelector('.chat-row')")
        page.js("window.dispatchEvent(new KeyboardEvent('keydown', {key: ',', ctrlKey: true}))")
        page.wait(f"document.querySelectorAll('{selector} button')[2]?.getAttribute('aria-checked') === 'true'")
        page.click('.settings-dialog [aria-label="Close"]' if language == "en"
                   else '.settings-dialog [aria-label="关闭"]')
        page.js("[...document.querySelectorAll('.chat-row')].find(r => r.innerText.includes('Step review UI')).click()")
        page.js("document.querySelector('.composer textarea').focus()")
        page.cdp.call("Input.insertText", {"text": "do it"})
        page.click(".composer-actions button.primary")
        page.wait("[...document.querySelectorAll('.main .finish')].some(e => e.innerText.includes('done'))")
        with closing(Store()) as store:
            record = store.tasks(chat)[-1]
            assert len(reviews(store.events(record.id))) == 1


def test_a_step_the_program_ticks_is_reviewed_too(llm, cloud, project, store, monkeypatch):
    """H25 ticks a step whose check passes when the program runs it (here: instead of a stale-plan reminder).

    Measured on a voxel-scene run: the program ticked all 7 steps that way and the step review, switched on,
    never ran once: only the model's own Plan calls and check runs led to it.
    """
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",plan-stale,program-checks")
    globs = [("Glob", {"pattern": f"*{index}*"}) for index in range(4)]
    # A check inside the folder: the test's own interpreter lies outside it and would need approval, which
    # the program never asks for.
    steps = ("Plan", {"steps": [{"step": "outcome 1", "status": "in_progress", "check": "test -f one.txt"},
                                {"step": "outcome 2", "status": "pending"}]})
    queue(llm, steps, write(), *globs, review(False, "one.txt is empty of the outcome"),
          ("Plan", {"update": [{"id": 2, "status": "completed"}]}), FINISH, FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    chat.run("verify one outcome")
    [ran] = [e for e in events if e["type"] == "step_check"]
    assert (ran["step"], ran["at"], ran["passed"]) == (1, "plan-stale", True)
    assert [(e["steps"], e["clean"]) for e in reviews(events)] == [([1], False)]
    # The findings reach the model after the status line, and the step is open again, as after its own tick.
    told = [m["content"] for m in llm.requests[7]["messages"] if m["role"] == "tool"][-1]
    assert "the program ran step 1's check" in told and "Review of step 1 found: one.txt is empty" in told
    after = events[next(i for i, e in enumerate(events) if e["type"] == "step_review"):]
    reopened = next(e for e in after if e["type"] == "plan")
    assert (reopened["steps"][0]["status"], reopened["steps"][0]["by"]) == ("in_progress", "")


@pytest.mark.parametrize("isolate", [False, True])
@pytest.mark.parametrize("which", ["step", "task"])
def test_lock_files_and_built_bundles_are_named_but_not_shown_to_reviewers(llm, cloud, repo, store, isolate, which):
    """Measured on a voxel-island run: step 1's diff was 5,801 lines, 3,854 of them dist/ (a minified bundle) and
    1,050 package-lock.json; the local step reviewer filled its context in its first session, twice, and gave
    no verdict. The stat names every file; the patch leaves generated ones out and is cut like the task's."""
    lock = "".join(f'    "LOCK-LINE-{n}": "1.0.{n}",\n' for n in range(3000))
    bundle = "".join(f"var BUNDLE_LINE_{n}=function(){{return {n}}};\n" for n in range(3000))
    writes = [write("src/app.js", "export const SOURCE_LINE = 1;\n"), write("package-lock.json", "{\n" + lock + "}\n"),
              write("dist/assets/index.js", bundle)]
    if which == "step":
        queue(llm, plan(), *writes, done(1), review(), FINISH)
        options = {"step_review": "on"}
    else:
        queue(llm, *writes, FINISH, review())
        options = {"review": True}
    events = []
    assert session(cloud, repo, store, events, isolate=isolate, **options).run("one outcome").success
    [prompt] = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"]
    assert "+export const SOURCE_LINE = 1;" in prompt
    assert "package-lock.json" in prompt and "dist/assets/index.js" in prompt  # named in the stat
    assert "LOCK-LINE" not in prompt and "BUNDLE_LINE" not in prompt
    assert len(prompt) < 20_000


def test_a_step_its_review_reopened_is_not_marked_again_until_a_file_changes(llm, cloud, project, store, monkeypatch):
    """The Plan call that marks a step completes it only after step-evidence has had the program run its check
    (H25b). Measured in review: the program's tick was reviewed, the review reopened the step, and the same Plan
    call then completed it again, by check, so the findings counted for nothing; the finish's own re-tick of
    steps whose checks pass did the same. Until a file changes, the step stays open."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",program-checks")
    steps = ("Plan", {"steps": [{"step": "outcome 1", "status": "in_progress", "check": "test -f one.txt"},
                                {"step": "outcome 2", "status": "pending"}]})
    queue(llm, steps, write(), done(1), review(False, "one.txt is empty of the outcome"), FINISH, FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    chat.run("verify one outcome")
    assert [(e["steps"], e["clean"]) for e in reviews(events)] == [([1], False)]
    told = [m["content"] for m in llm.requests[4]["messages"] if m["role"] == "tool"][-1]
    assert "Review of step 1 found: one.txt is empty" in told
    assert "step 1 stays in progress" in told
    after = events[next(i for i, e in enumerate(events) if e["type"] == "step_review"):]
    assert [e["steps"][0]["status"] for e in after if e["type"] == "plan"][-1] == "in_progress"
    assert all(e["steps"][0]["status"] != "completed" for e in after if e["type"] == "plan")
    assert chat.agent._plan.steps[0].status == "in_progress"  # nor did the finish complete it


def test_a_reopened_step_is_marked_again_once_a_file_changed(llm, cloud, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",program-checks")
    steps = ("Plan", {"steps": [{"step": "outcome 1", "status": "in_progress", "check": "test -f one.txt"}]})
    queue(llm, steps, write(), done(1), review(False, "one.txt is empty of the outcome"),
          write("outcome.txt", "the outcome\n"), ("Bash", {"command": "test -f one.txt"}), review(), FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    assert chat.run("verify one outcome").success
    assert [(e["steps"], e["clean"]) for e in reviews(events)] == [([1], False), ([1], True)]
    assert (chat.agent._plan.steps[0].status, chat.agent._plan.steps[0].by) == ("completed", "check")


def test_the_auto_threshold_counts_every_changed_line_not_only_the_shown_ones(repo):
    """`auto` reviews a step past 40 changed lines. The diff a reviewer gets is cut at MAX_DIFF_CHARS; counted
    from what is shown, a step of long lines followed by a real change looked smaller than it was."""
    from familiar.worktree.manager import GENERATED_PATHSPECS, MAX_DIFF_CHARS

    (repo / "a_long.txt").write_text("".join("x" * 900 + "\n" for _ in range(10)), encoding="utf-8")
    (repo / "b_code.py").write_text("".join(f"value_{n} = {n}\n" for n in range(50)), encoding="utf-8")
    (repo / "package-lock.json").write_text("{\n" + "".join(f'  "p{n}": 1,\n' for n in range(500)) + "}\n",
                                            encoding="utf-8")
    git.git("add", "-A", cwd=repo)
    shown = git.review_diff(revs=("HEAD", "--cached"), cwd=repo, pathspecs=(), generated=GENERATED_PATHSPECS,
                            limit=MAX_DIFF_CHARS)
    assert "[... diff truncated" in shown and "value_49" not in shown
    assert git.changed_lines(shown) == 10 + 50 + 502  # the stat's summary: every file, the lock file too


def test_the_finish_does_not_re_tick_a_reopened_step_after_an_unrelated_write(llm, cloud, project, store, monkeypatch):
    """Measured in review: a step its review reopened was ticked again by the finish (its check passes on the final
    files) once any file had been written, say a README, and no review saw it again."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",program-checks")
    steps = ("Plan", {"steps": [{"step": "outcome 1", "status": "in_progress", "check": "test -f one.txt"},
                                {"step": "outcome 2", "status": "pending"}]})
    queue(llm, steps, write(), done(1), review(False, "one.txt is empty of the outcome"),
          write("README.md", "how to run\n"), FINISH, FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    chat.run("verify one outcome")
    assert chat.agent._plan.steps[0].status == "in_progress"


def test_a_handoff_line_does_not_complete_a_reopened_step(llm, cloud, project, store, monkeypatch):
    """Found in review: a handoff's `PLAN: 1=done` line was taken as proof when the step's check was still green,
    so a step its review had reopened came back completed in the next session, unreviewed."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",program-checks")
    cloud.models["test"].context_length = 1000  # the call with 800 prompt tokens hands off
    steps = ("Plan", {"steps": [{"step": "outcome 1", "status": "in_progress", "check": "test -f one.txt"},
                                {"step": "outcome 2", "status": "pending"}]})
    queue(llm, steps, write(), done(1), review(False, "one.txt is empty of the outcome"))
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=800)
    llm.add_text("PLAN: 1=done 2=doing\n## Next\nOutcome 2.\n\n## Do not retry\nNone\n\n## Decisions\nNone\n\n"
                 "## Done\nOutcome 1.")
    queue(llm, FINISH, FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    chat.run("two outcomes")
    assert [e for e in events if e["type"] == "handoff"]
    assert chat.agent._plan.steps[0].status == "in_progress"


def test_a_continue_keeps_a_reopened_step_and_a_dropped_check(llm, cloud, project, store, monkeypatch):
    """Found in review: what the plan alone does not say (a check dropped as useless, a step its review reopened)
    lived only in the agent, and four of five local runs needed a Continue."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",program-checks,task-state")
    steps = ("Plan", {"steps": [{"step": "outcome 1", "status": "in_progress", "check": "test -f one.txt"},
                                {"step": "the page", "status": "pending", "check": "test -f page.html || true"}]})
    queue(llm, steps, write(), done(1), review(False, "one.txt is empty of the outcome"), ("Glob", {"pattern": "*"}))
    llm.add_text("## Next\nFix outcome 1.\n\n## Do not retry\nNone\n\n## Decisions\nNone\n\n## Done\nNothing.")
    chat = session(cloud, project, store, [], step_review="on", max_steps=4)
    assert chat.run("two outcomes").reason == "max_steps"
    saved = store.tasks(chat.chat_id)[-1].state
    assert saved["reopened"] == [1] and saved["dropped_checks"]["2"][0] == "test -f page.html || true"

    queue(llm, done(1, 2), FINISH, FINISH)
    resumed = session(cloud, project, store, [], step_review="on", chat_id=chat.chat_id)
    result = resumed.run("", continues=chat.task_id)
    assert resumed.agent._plan.steps[0].status == "in_progress"  # still reopened: no file written since
    assert result.reason == "finished"
    # The dropped check still counts as unproven (this run wrote nothing, so its own verdict is n/a).
    assert "test -f page.html || true" in resumed.agent._unproven_steps()


def test_a_step_review_gets_its_own_short_instructions(llm, cloud, project, store):
    """Measured: given the whole task's review instructions in 8 steps, 9 of 10 local step reviews and 2 of 3 cloud
    ones ran out of steps without a verdict. A step review checks the step's acceptance, with a deadline."""
    queue(llm, plan(), write(), done(1), review(), FINISH)
    assert session(cloud, project, store, [], step_review="on").run("one outcome").success
    [prompt] = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"]
    assert "You are checking one step of another model's work" in prompt and "Step 1: outcome 1" in prompt
    assert "Call finish by step 6 at the latest" in prompt
    assert "Run the tests with RunTests" not in prompt  # the whole task's instructions are the final review's


@pytest.mark.parametrize("said,clean", [("VERDICT: problems\n1. one.txt: the outcome is missing", False),
                                        ("VERDICT: clean\nNot verified: the page", True)])
def test_a_reviewer_out_of_steps_gives_its_verdict_instead_of_notes(llm, cloud, project, store, said, clean):
    """Measured: a reviewer's notes at its step limit said "the evidence is complete, only finish remains", and the
    review counted as giving no verdict. At its limit it is asked for the verdict, which counts."""
    queue(llm, plan(), write(), done(1), *[("Read", {"file_path": "one.txt"})] * 8)
    llm.add_text(said)
    queue(llm, FINISH, FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    chat.run("one outcome")
    [step_review] = reviews(events)
    assert step_review["clean"] is clean
    asked = [r for r in llm.requests if r["model"] == "review-model"][-1]["messages"][-1]["content"]
    assert asked.startswith("You have no steps left. Give your verdict now")
    if not clean:
        assert "1. one.txt: the outcome is missing" in step_review["findings"]
        assert chat.agent._plan.steps[0].status == "in_progress"


def test_the_final_review_asks_for_the_key_user_flow_tried_as_a_user(llm, cloud, project, store):
    """Measured: a final review read the code, ran 33 passing tests and judged the restaurant site clean, while booking
    from the page failed in any time zone but UTC; another missed that logging out never ran its handler."""
    queue(llm, write(), FINISH, review())
    assert session(cloud, project, store, [], review=True).run("one outcome").success
    [prompt] = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"]
    assert "Try the one thing a user most needs from the result, the way a user would" in prompt
    assert "write `Not verified:` and name it" in prompt


def test_a_step_review_is_given_the_steps_check_and_what_to_judge_without_an_acceptance(llm, cloud, project, store):
    """Found in review: in the runs reviewed, all nine steps under review had no acceptance written, and the
    step's check was not given either, so the short prompt asked the reviewer to check nothing."""
    queue(llm, plan(check="test -f one.txt"), write(), ("Bash", {"command": "test -f one.txt"}), review(), FINISH)
    session(cloud, project, store, [], step_review="on").run("one outcome")
    [prompt] = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"]
    assert "Its check: `test -f one.txt`" in prompt
    steps = ("Plan", {"steps": [{"step": "the page shows the menu", "status": "in_progress"}]})
    queue(llm, steps, write("two.txt"), done(1), review(), FINISH)
    session(cloud, project, store, [], step_review="on").run("another outcome")
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]
    assert "Accept: (none written: judge by the outcome the step's text names)" in prompt


@pytest.mark.parametrize("text,expected", [
    ("VERDICT: clean\nchecked one.txt", True),
    ("**VERDICT: problems**\n1. one.txt: the outcome is missing", False),
    ("Quoting the format:\nVERDICT: clean", None),  # the first line is not a verdict
    ("> VERDICT: clean\nVERDICT: problems\n1. a.py: broken", None),  # a quoted verdict is not one
    ("VERDICT: problems\nNot verified: logging in", None),  # problems with nothing found are no verdict
    ("", None),
])
def test_a_reviewers_text_is_read_for_a_verdict_on_its_first_line(text, expected):
    from familiar.agent.review import read_verdict

    found = read_verdict(text)
    assert (None if found is None else found[0]) == expected


def test_a_reopened_steps_second_review_reads_its_fix_from_where_the_first_review_saw_it(llm, cloud, project, store):
    """Measured on a voxel-island run: step 1's review found a page that loads blank; the fix landed while the model
    went on with step 2, step 1 was marked again with nothing changed since, and its second review never ran."""
    queue(llm, plan(2), write(), done(1), review(False, "one.txt needs a greeting"), ("Read", {"file_path": "one.txt"}),
          write(content="hello\n"), write("two.txt", "second\n"), done(2), review(), done(1), review(), FINISH)
    events = []
    assert session(cloud, project, store, events, step_review="on").run("two outcomes").success
    assert [(e["steps"], e["round"]) for e in reviews(events)] == [([1], 1), ([2], 1), ([1], 2)]
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]
    assert "+hello" in prompt  # the fix, made before step 2 was marked
    assert "What an earlier review of this step found" in prompt and "one.txt needs a greeting" in prompt


def test_the_task_review_is_told_what_the_step_reviews_left(llm, cloud, project, store):
    """Measured on a voxel-island run: the model wrote the scene under step 1, so steps 3-5 changed nothing when
    marked and had no step review; only the task's review read their work, without knowing it was its alone."""
    queue(llm, plan(3), write(), done(1), review(False, "one.txt needs a greeting"), write("two.txt", "second\n"),
          done(2), review(), done(3), FINISH, review())
    events = []
    assert session(cloud, project, store, events, step_review="on", review=True).run("three outcomes").success
    assert [e["steps"] for e in reviews(events)] == [[1], [2]]  # step 3 changed nothing: no review of its own
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]
    assert "Left to this review by the step reviews" in prompt
    # Each step as a step review is shown it, its acceptance with it.
    assert "Step 3: outcome 3\nAccept: acceptance 3\nNo step review read it" in prompt
    assert ("Step 1: outcome 1\nAccept: acceptance 1\nIts step review found this, and no later review settled it:\n"
            "one.txt needs") in prompt
    [final] = [e for e in events if e["type"] == "review"]
    assert final["carried"] == {"unreviewed": [3], "open": [1]}


def test_every_round_of_the_task_review_is_shown_the_open_findings(llm, cloud, project, store):
    """Found in review: only the first round was given them, while a clean second round settled every finding,
    those it had never been shown too."""
    queue(llm, plan(), write(), done(1), review(False, "one.txt needs a greeting"), FINISH,
          review(False, "1. two.txt is missing"), write("two.txt", "second\n"), FINISH, review())
    events = []
    result = session(cloud, project, store, events, step_review="on", review=True).run("one outcome")
    prompts = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"]
    assert len(prompts) == 3 and all("one.txt needs a greeting" in p for p in prompts[1:])
    assert [e.get("carried", {}).get("open") for e in events if e["type"] == "review"] == [[1], [1]]
    assert result.success and not [e for e in events if e["type"] == "notice"
                                   and e["text"].startswith("not verified: what the review")]  # settled by round 2


def test_a_task_review_that_settles_a_finding_releases_its_reopen_ref(llm, cloud, project, store):
    """A clean task review releases the ref when it settles the finding, before task cleanup."""
    queue(llm, plan(), write(), done(1), review(False, "one.txt needs a greeting"), FINISH,
          review(False, "1. two.txt is missing"), write("two.txt", "second\n"), FINISH, review())
    refs_at_reviews = []
    chat = session(cloud, project, store, [], step_review="on", review=True)

    def observe(event):
        if event["type"] == "review":
            refs_at_reviews.append((event["clean"], reopen_refs(chat)))

    chat.on_event = observe
    assert chat.run("one outcome").success
    first, second = refs_at_reviews
    assert first[0] is False and set(first[1]) == {f"{git.REOPEN_REFS}{chat.task_id}/1"}
    assert second == (True, {}) and reopen_refs(chat) == {}


def test_a_continue_keeps_the_open_findings(llm, cloud, project, store, monkeypatch):
    """Found in review: a Continue kept which step was reopened but not why; its old check passing again said
    nothing of the finding, and the task could end verified."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state")
    queue(llm, plan(), write(), done(1), review(False, "one.txt needs a greeting"), ("Glob", {"pattern": "*"}))
    llm.add_text("## Next\nFix step 1.\n\n## Do not retry\nNone\n\n## Decisions\nNone\n\n## Done\nNothing.")
    chat = session(cloud, project, store, [], step_review="on", max_steps=4)
    assert chat.run("one outcome").reason == "max_steps"
    assert store.tasks(chat.chat_id)[-1].state["open_findings"] == {"1": "one.txt needs a greeting"}

    queue(llm, ("Read", {"file_path": "one.txt"}), write(content="hello\n"), done(1), review(), FINISH)
    resumed = session(cloud, project, store, [], step_review="on", chat_id=chat.chat_id)
    assert resumed.run("", continues=chat.task_id).success
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]
    assert "What an earlier review of this step found" in prompt and "one.txt needs a greeting" in prompt
    assert resumed._open_findings == {}  # settled by that review


def test_a_continue_keeps_the_steps_owed_to_the_task_review(llm, cloud, project, store, monkeypatch):
    """Found in review: open findings were kept across a Continue, the steps no step review read were not, so the
    task review after the Continue was no longer told to look at them."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state,continue-review")  # it reviews the first task's work
    queue(llm, plan(2), write(), done(1), review(), done(2))
    llm.add_text("## Next\nFinish.\n\n## Do not retry\nNone\n\n## Decisions\nNone\n\n## Done\nBoth steps.")
    chat = session(cloud, project, store, [], step_review="on", max_steps=4)
    assert chat.run("two outcomes").reason == "max_steps"
    assert store.tasks(chat.chat_id)[-1].state["unreviewed"] == [2]

    queue(llm, FINISH, review())
    events = []
    resumed = session(cloud, project, store, events, step_review="on", review=True, chat_id=chat.chat_id)
    assert resumed.run("", continues=chat.task_id).success
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]
    assert "Step 2: outcome 2\nAccept: acceptance 2\nNo step review read it" in prompt
    assert [e["carried"] for e in events if e["type"] == "review"] == [{"unreviewed": [2], "open": []}]


def test_a_continue_only_checkpoints_newly_completed_steps(llm, cloud, project, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state")
    queue(llm, plan(3), write(), done(1), review(), ("Glob", {"pattern": "*"}))
    llm.add_text("## Next\nWork on step 2.\n\n## Do not retry\nNone\n\n## Decisions\nNone\n\n## Done\nStep 1.")
    first_events = []
    chat = session(cloud, project, store, first_events, step_review="on", max_steps=4)
    assert chat.run("three outcomes").reason == "max_steps"
    assert [(e["steps"], e["clean"]) for e in reviews(first_events)] == [([1], True)]

    restated = plan(3)
    restated[1]["steps"][0]["status"] = "completed"
    queue(llm, restated, write("two.txt"), done(2), review(), FINISH)
    events = []
    resumed = session(cloud, project, store, events, step_review="on", chat_id=chat.chat_id)
    assert resumed.run("", continues=chat.task_id).success
    assert [e["steps"] for e in events if e["type"] == "checkpoint"] == [[2]]
    assert not any(e["text"].startswith("no step review read") for e in events if e["type"] == "notice")
    assert [(e["steps"], e["clean"]) for e in reviews(events)] == [([2], True)]


def test_without_a_task_review_the_steps_no_step_review_read_are_named(llm, cloud, project, store):
    queue(llm, plan(2), write(), done(1), review(), done(2), FINISH)
    events = []
    assert session(cloud, project, store, events, step_review="on").run("two outcomes").success
    assert "no step review read step(s) 2: their work was done under earlier steps" in [
        e["text"] for e in events if e["type"] == "notice"]


@pytest.mark.parametrize("task_review", [False, True])
def test_a_finding_no_later_review_settled_keeps_the_task_unverified(llm, cloud, project, store, task_review):
    """Measured on a voxel-island run: `npm ls three` passed before and after the fix of a page that loaded blank,
    so passing checks said nothing of what the step review had found."""
    (project / "check.py").write_text("print('ok')\n", encoding="utf-8")
    queue(llm, plan(check=CHECK), write(), ("Bash", {"command": CHECK}), review(False, "one.txt is wrong"),
          FINISH, FINISH)
    if task_review:
        queue(llm, review())
    events = []
    result = session(cloud, project, store, events, step_review="on", review=task_review).run("one outcome")
    assert result.verdict == (VERIFIED if task_review else UNVERIFIED)
    said = [e["text"] for e in events if e["type"] == "notice" and e["text"].startswith("not verified")]
    expected = "not verified: what the review of step(s) 1 found was not seen fixed by a later review"
    assert said == ([] if task_review else [expected])


def test_a_task_that_ends_with_an_open_finding_keeps_no_reopen_ref(llm, cloud, project, store):
    """A successful end drops the ref even when the step's finding remains open."""
    (project / "check.py").write_text("print('ok')\n", encoding="utf-8")
    queue(llm, plan(check=CHECK), write(), ("Bash", {"command": CHECK}), review(False, "one.txt is wrong"),
          FINISH, FINISH)
    refs_at_reviews = []
    chat = session(cloud, project, store, [], step_review="on", review=False)

    def observe(event):
        if event["type"] == "step_review":
            refs_at_reviews.append(reopen_refs(chat))

    chat.on_event = observe
    result = chat.run("one outcome")
    assert result.success and result.verdict == UNVERIFIED
    assert chat._open_findings == {1: "one.txt is wrong"}
    [held] = refs_at_reviews
    assert set(held) == {f"{git.REOPEN_REFS}{chat.task_id}/1"}
    assert reopen_refs(chat) == {}


def test_a_reviewer_that_replies_in_text_is_not_taken_as_clean(llm, cloud, project, store):
    """Found in review: a reviewer that ended by writing text, no finish, counted as a pass whatever it listed."""
    queue(llm, plan(), write(), done(1))
    for _ in range(3):
        llm.add_text("1. one.txt: the outcome is missing.")
    queue(llm, FINISH)
    events = []
    chat = session(cloud, project, store, events, step_review="on")
    chat.run("one outcome")
    [step_review] = reviews(events)
    assert step_review["clean"] is None and chat.agent._plan.steps[0].status == "completed"


@pytest.mark.parametrize("isolate", [False, True])
def test_a_continue_reviews_a_reopened_step_from_where_it_was_reopened(
        llm, cloud, project, store, monkeypatch, request, isolate):
    """A fix written before the step limit is in the second review's diff: it starts where the step was reopened,
    not at this run's start, which already holds the fix."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state")
    root = request.getfixturevalue("repo") if isolate else project
    queue(llm, plan(), write(), done(1), review(False, "one.txt needs a greeting"),
          ("Read", {"file_path": "one.txt"}), write(content="hello\n"))
    llm.add_text("## Next\nMark step 1 complete.\n\n## Done\nWrote the greeting.")
    chat = session(cloud, root, store, [], isolate=isolate, step_review="on", max_steps=5)
    assert chat.run("write a greeting").reason == "max_steps"
    state = store.tasks(chat.chat_id)[-1].state
    assert state["reopen_base"]["1"] and state["review_rounds"] == {"1": 1}

    # A reopened step is marked again only after a file changed in this run.
    queue(llm, write("two.txt", "second\n"), done(1), review(), FINISH)
    events = []
    resumed = session(cloud, root, store, events, isolate=isolate, step_review="on", chat_id=chat.chat_id)
    assert resumed.run("", continues=chat.task_id).success
    [second] = reviews(events)
    assert (second["steps"], second["round"], second["clean"]) == ([1], 2, True)
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]
    assert "+hello" in prompt


@pytest.mark.parametrize("isolate", [False, True])
def test_a_reopen_ref_moves_to_the_continuing_task_and_goes_when_settled(
        llm, cloud, project, store, monkeypatch, request, isolate):
    """A Continue hands over the same checkpoint until a later step review settles the finding."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state")
    root = request.getfixturevalue("repo") if isolate else project
    first = reopened_task(llm, cloud, root, store, isolate=isolate)
    sha = store.tasks(first.chat_id)[-1].state["reopen_base"]["1"]
    assert reopen_refs(first) == {f"{git.REOPEN_REFS}{first.task_id}/1": sha}

    queue(llm, ("Glob", {"pattern": "*"}))
    llm.add_text("## Next\nMark step 1 complete.\n\n## Done\nWrote the greeting.")
    resumed = session(cloud, root, store, [], isolate=isolate, step_review="on", max_steps=1, chat_id=first.chat_id)
    assert resumed.run("", continues=first.task_id).reason == "max_steps"
    assert reopen_refs(resumed) == {f"{git.REOPEN_REFS}{resumed.task_id}/1": sha}

    queue(llm, write("two.txt", "second\n"), done(1), review(), FINISH)
    refs_at_reviews = []
    final = session(cloud, root, store, [], isolate=isolate, step_review="on", chat_id=first.chat_id)

    def observe(event):
        if event["type"] == "step_review":
            refs_at_reviews.append((event["clean"], reopen_refs(final)))

    final.on_event = observe
    assert final.run("", continues=resumed.task_id).success
    assert refs_at_reviews == [(True, {})] and reopen_refs(final) == {}


def test_a_continue_keeps_the_review_round_limit(llm, cloud, project, store, monkeypatch):
    """A step reviewed once before the limit can be reviewed only once on Continue."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state")
    queue(llm, plan(), write(), done(1), review(False, "one.txt needs a greeting"))
    llm.add_text("## Next\nFix step 1.")
    chat = session(cloud, project, store, [], step_review="on", max_steps=3)
    assert chat.run("write a greeting").reason == "max_steps"

    queue(llm, ("Read", {"file_path": "one.txt"}), write(content="hello\n"), done(1),
          review(False, "one.txt needs punctuation"),
          ("Plan", {"update": [{"id": 1, "status": "in_progress"}]}),
          write(content="hello!\n"), done(1), FINISH)
    events = []
    resumed = session(cloud, project, store, events, step_review="on", chat_id=chat.chat_id)
    assert resumed.run("", continues=chat.task_id).success
    [second] = reviews(events)
    assert (second["steps"], second["round"], second["clean"]) == ([1], 2, False)
    assert [e["steps"] for e in events if e["type"] == "checkpoint"] == [[1], [1]]


@pytest.mark.parametrize("settled", [False, True])
def test_a_finding_stays_open_across_continues_until_a_review_settles_it(
        llm, cloud, project, store, monkeypatch, settled):
    """A passing check and a review without a verdict cannot settle a carried finding."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state")
    (project / "check.py").write_text("print('ok')\n", encoding="utf-8")
    run = ("Bash", {"command": CHECK})
    finding = "one.txt needs a greeting"
    queue(llm, plan(check=CHECK), write(), run, review(False, finding))
    llm.add_text("## Next\nFix step 1.")
    chat = session(cloud, project, store, [], step_review="on", max_steps=3)
    assert chat.run("write a greeting").reason == "max_steps"

    queue(llm, run)
    llm.add_text("## Next\nFix step 1.\n\n## Done\nThe check still passes.")
    resumed = session(cloud, project, store, [], step_review="on", max_steps=1, chat_id=chat.chat_id)
    assert resumed.run("", continues=chat.task_id).reason == "max_steps"
    assert resumed.agent.checks.latest()[0].passed
    assert store.tasks(chat.chat_id)[-1].state["open_findings"] == {"1": finding}

    queue(llm, ("Read", {"file_path": "one.txt"}), write(content="hello\n"), run)
    if settled:
        queue(llm, review())
    else:
        llm.add_error(400, "review unavailable")
    queue(llm, FINISH)
    events = []
    final = session(cloud, project, store, events, step_review="on", chat_id=chat.chat_id)
    result = final.run("", continues=resumed.task_id)
    [second] = reviews(events)
    assert (second["round"], second["clean"]) == (2, True if settled else None)
    assert result.success and result.verdict == (VERIFIED if settled else UNVERIFIED)
    assert final._open_findings == ({} if settled else {1: finding})
    notice = "not verified: what the review of step(s) 1 found was not seen fixed by a later review"
    assert any(e["type"] == "notice" and e["text"] == notice for e in events) == (not settled)


@pytest.mark.parametrize("escalation", [False, True])
def test_a_crash_after_a_step_review_keeps_what_it_found(llm, cloud, project, store, monkeypatch, escalation):
    """Both ordinary and escalated findings reach SQLite before the next event can interrupt the run."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state")
    finding = "one.txt needs a greeting"
    if escalation:
        (project / "check.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
        run = ("Bash", {"command": CHECK})
        queue(llm, plan(check=CHECK), write(), done(1), run, run, run, review(False, finding))
    else:
        queue(llm, plan(), write(), done(1), review(False, finding))
    events, saved = [], []
    chat = session(cloud, project, store, events, step_review="on")

    def crash(event):
        if reviews(events) and not saved:
            # Inspect the durable boundary before the exception handler can also save the state.
            saved.append(store.tasks(chat.chat_id)[-1].state)
            raise KeyboardInterrupt("after step review")
        events.append(event)

    chat.on_event = crash
    with pytest.raises(KeyboardInterrupt, match="after step review"):
        chat.run("write a greeting")
    [step_review] = reviews(events)
    assert step_review["escalation"] is escalation
    [state] = saved
    assert state["open_findings"] == {"1": finding} and state["review_rounds"] == {"1": 1}
    if not escalation:
        assert state["reopen_base"]["1"]


def test_a_continue_killed_before_its_first_plan_keeps_what_it_continues(llm, cloud, project, store, monkeypatch):
    """A Continue interrupted before its first plan event still leaves the previous task's plan and findings."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state,continue-review")
    chat = reopened_task(llm, cloud, project, store)
    previous = store.tasks(chat.chat_id)[-1]
    assert previous.state["open_findings"] == {"1": "one.txt needs a greeting"}
    saved = []
    resumed = session(cloud, project, store, [], step_review="on", chat_id=chat.chat_id)

    def crash(event):
        if event["type"] == "step_start":
            record = store.tasks(chat.chat_id)[-1]
            saved.append((record.state, record.plan))
            raise KeyboardInterrupt("before the first plan")

    resumed.on_event = crash
    with pytest.raises(KeyboardInterrupt, match="before the first plan"):
        resumed.run("", continues=previous.id)
    [(state, saved_plan)] = saved
    assert state["plan"] == previous.state["plan"]
    assert state["open_findings"] == previous.state["open_findings"]
    assert state["notes"]
    assert state["review_base"]
    assert saved_plan == previous.plan


@pytest.mark.parametrize("clean", [True, False])
def test_a_finding_of_a_step_the_new_plan_dropped_reaches_the_task_review(llm, cloud, project, store, clean):
    """Replacing the plan leaves a dropped step's finding open until a task review sees it and says clean."""
    (project / "check.py").write_text(
        "from pathlib import Path\nassert Path('two.txt').read_text(encoding='utf-8') == 'second\\n'\n",
        encoding="utf-8",
    )
    finding = "one.txt needs a greeting"
    replacement = ("Plan", {"steps": [{"id": 2, "step": "outcome 2", "status": "pending", "check": CHECK}]})
    queue(llm, plan(2), write(), done(1), review(False, finding), replacement, write("two.txt", "second\n"),
          ("Bash", {"command": CHECK}), review(), FINISH, review() if clean else review(False, finding))
    if not clean:
        queue(llm, FINISH, review(False, finding))
    events = []
    chat = session(cloud, project, store, events, step_review="on", review=True)
    result = chat.run("two outcomes")
    assert result.success and result.verdict == (VERIFIED if clean else UNVERIFIED)
    assert chat._open_findings == ({} if clean else {1: finding})
    step_reviews = reviews(events)
    assert [e["steps"] for e in step_reviews] == [[1], [2]]
    task_reviews = [e for e in events if e["type"] == "review"]
    assert [(e["clean"], e["carried"]["open"]) for e in task_reviews] == [(clean, [1])] * (1 if clean else 2)
    prompts = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][len(step_reviews):]
    assert len(prompts) == len(task_reviews)
    assert all(finding in prompt and "no longer in the plan" in prompt for prompt in prompts)
    notice = "not verified: what the review of step(s) 1 found was not seen fixed by a later review"
    assert any(e["type"] == "notice" and e["text"] == notice for e in events) == (not clean)


@pytest.mark.parametrize("step_review", ["on", "off"])
def test_a_step_the_finish_ticks_is_handed_to_the_task_review(llm, cloud, project, store, step_review):
    """A step the program ticks at finish had no step review: the task review is told, unless step review is off."""
    (project / "check.py").write_text(
        "from pathlib import Path\nassert Path('two.txt').read_text(encoding='utf-8') == 'second\\n'\n",
        encoding="utf-8",
    )
    two_steps = ("Plan", {"steps": [{"step": "outcome 1"}, {"step": "outcome 2", "check": CHECK}]})
    # While step 1 is open, the passing check is recorded but cannot tick the pending step 2.
    queue(llm, two_steps, write(), write("two.txt", "second\n"), ("Bash", {"command": CHECK}), done(1))
    if step_review == "on":
        queue(llm, review())
    queue(llm, FINISH, review())
    events = []
    chat = session(cloud, project, store, events, step_review=step_review, review=True)
    result = chat.run("two outcomes")
    assert result.success and result.verdict == VERIFIED
    assert [e["steps"] for e in reviews(events)] == ([[1]] if step_review == "on" else [])
    assert [e["steps"] for e in events if e["type"] == "checkpoint"] == [[1], [2]]
    plan_events = [e for e in events if e["type"] == "plan"]
    assert plan_events[-2]["steps"][1]["status"] == "pending"
    assert plan_events[-1]["steps"][1]["by"] == "check"
    [task_review] = [e for e in events if e["type"] == "review"]
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-1]
    if step_review == "on":
        assert task_review["carried"]["unreviewed"] == [2]
        assert "Step 2: outcome 2" in prompt and "No step review read it" in prompt
    else:
        assert "unreviewed" not in task_review.get("carried", {})
        assert "No step review read it" not in prompt


def test_a_reopened_steps_review_starts_at_the_task_when_its_checkpoint_is_gone(
        llm, cloud, project, store, monkeypatch):
    """A missing reopen baseline widens the review and leaves later checkpoints working."""
    monkeypatch.setenv("FAMILIAR_RULES", RULES + ",task-state,continue-review")
    queue(llm, plan(2), write(), done(1), review(False, "one.txt needs a greeting"),
          ("Read", {"file_path": "one.txt"}), write(content="hello\n"))
    llm.add_text("## Next\nMark step 1 complete and do step 2.\n\n## Done\nWrote the greeting.")
    chat = session(cloud, project, store, [], step_review="on", max_steps=5)
    assert chat.run("two outcomes").reason == "max_steps"
    record = store.tasks(chat.chat_id)[-1]
    record.state["reopen_base"]["1"] = "0" * 40
    store.save_task_state(record.id, record.plan, record.state)

    queue(llm, write("greeting.txt", "a greeting\n"), done(1), review(),
          write("two.txt", "second\n"), done(2), review(), FINISH)
    events = []
    resumed = session(cloud, project, store, events, step_review="on", chat_id=chat.chat_id)
    assert resumed.run("", continues=record.id).success
    assert [(e["steps"], e["round"]) for e in reviews(events)] == [([1], 2), ([2], 1)]
    prompt = [r["messages"][1]["content"] for r in llm.requests if r["model"] == "review-model"][-2]
    assert f"one.txt needs a greeting\n{REOPEN_BASE_GONE}" in prompt
    assert "+hello" in prompt
    assert not resumed._checkpoint_failed
    assert [e["steps"] for e in events if e["type"] == "checkpoint"] == [[1], [2]]
