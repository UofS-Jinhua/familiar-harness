"""The rules layer (agent/rules.py): gates that only refuse or append, at most so often, all recorded."""

import shlex
import sys
from pathlib import Path

import pytest

from familiar.agent import Agent
from familiar.agent.rules import (
    MAX_FINISH_REFUSALS,
    Rule,
    default_rules,
    enabled,
    excluded,
    feature,
    guidance_of,
    merge_refusals,
    rules_setting,
)
from familiar.models.registry import ModelSpec, Provider, Registry, RegistryError, RoleSpec

PYTHON = shlex.quote(Path(sys.executable).as_posix())


def allow(command, reason):
    return True


def failing_check(project):
    (project / "check.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    return ("Bash", {"command": f"{PYTHON} check.py"})


class Always(Rule):
    """A test rule that refuses every finish."""

    name = "always"
    max_refusals = None

    def before_finish(self, success, summary, state):
        return "Error: finish rejected. Not yet.", "not yet"


class NoBash(Rule):
    name = "no-bash"

    def before_tool(self, call, args, state):
        return "Error: no Bash here; use Read." if call.name == "Bash" else None

    def after_tool(self, call, args, output, is_error, state):
        return "\n[note: read it]" if call.name == "Read" else ""

    def turn_end(self, state):
        return f"\n[{len(state.files_written)} file(s) written]"


def test_a_reply_without_a_tool_call_meets_the_finish_gates(llm, registry, project):
    llm.add_tool_calls([failing_check(project)])
    llm.add_text("All done.")
    llm.add_text("All done.")  # the second reply without a tool call: an implicit finish, refused
    llm.add_text("Done; check.py fails on purpose.")
    llm.add_text("Done; check.py fails on purpose.")  # the checks rule refuses once a run: accepted
    events = []
    result = Agent(registry, project, on_event=events.append, approver=allow).run("make it pass")

    assert result.success and result.reason == "implicit_finish"
    refused = llm.requests[3]["messages"][-1]
    assert refused["role"] == "user" and "called no tool" in refused["content"] and "check.py" in refused["content"]
    assert [e["rule"] for e in events if e["type"] == "rule"] == ["checks-before-finish"]


def test_finish_problems_come_in_one_refusal(llm, registry, project):
    llm.add_tool_calls([failing_check(project)])
    llm.add_tool_calls([("finish", {"success": True, "summary": "See above."})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "The check fails on purpose: it is the demo."})])
    events = []
    result = Agent(registry, project, on_event=events.append, approver=allow).run("t")

    refusal = llm.requests[2]["messages"][-1]["content"]
    assert refusal.startswith("Error: finish rejected, for 2 reasons:")
    assert "1. Your summary points to a reply" in refusal and "2. These checks failed" in refusal
    assert result.success and result.steps == 3
    assert sorted(e["rule"] for e in events if e["type"] == "rule") == ["checks-before-finish", "pointer-finish"]


def test_finish_is_refused_at_most_twice_a_run_and_again_in_the_next_run(llm, registry, project):
    for _ in range(MAX_FINISH_REFUSALS + 1):
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    agent = Agent(registry, project)
    agent.rules.rules.append(Always())
    result = agent.run("t")
    assert result.success and result.steps == MAX_FINISH_REFUSALS + 1

    for _ in range(MAX_FINISH_REFUSALS + 1):
        llm.add_tool_calls([("finish", {"success": True, "summary": "fixed"})])
    assert agent.run("fix what the review found").steps == MAX_FINISH_REFUSALS + 1  # counts are per run


def test_steering_refuses_finish_outside_the_cap(llm, registry, project):
    llm.add_tool_calls([("Glob", {"pattern": "*"}), ("finish", {"success": True})])  # no summary, but unread steering first
    for _ in range(MAX_FINISH_REFUSALS + 2):  # the task's memory reminder follows the capped gates
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    agent = Agent(registry, project)
    agent.rules.rules.append(Always())
    agent.on_event = lambda e: agent.steer("one more thing") if e["type"] == "tool_call" else None
    result = agent.run("t")
    assert "The user sent a new message" in llm.requests[1]["messages"][-2]["content"]
    assert result.success and result.steps == MAX_FINISH_REFUSALS + 3


def test_rules_refuse_tools_and_append_to_results(llm, registry, project):
    (project / "a.txt").write_text("a\n", encoding="utf-8")
    llm.add_tool_calls([("Bash", {"command": "touch hi.txt"})])
    llm.add_tool_calls([("Read", {"file_path": "a.txt"}), ("Write", {"file_path": "b.txt", "content": "b"})])
    llm.add_tool_calls([("Bash", {"command": "touch hi.txt"})])  # refused once a run: now it runs
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    agent = Agent(registry, project, on_event=events.append, approver=allow)
    agent.rules.rules.append(NoBash())
    agent.run("t")

    first = llm.requests[1]["messages"][-1]["content"]
    assert first.startswith("Error: no Bash here") and "[0 file(s) written]" in first
    assert (project / "hi.txt").is_file()
    read, written = [m["content"] for m in llm.requests[2]["messages"][-2:]]
    assert read.endswith("[note: read it]") and "[1 file(s) written]" in written
    refused = [e for e in events if e["type"] == "rule"]
    assert [(e["rule"], e["action"]) for e in refused] == [("no-bash", "refused")]
    assert agent.files_written == ["b.txt"]


def test_the_plan_and_files_belong_to_the_task_not_the_run(llm, registry, project):
    llm.add_tool_calls([("Plan", {"steps": [{"step": "write it", "status": "completed"}]})])
    llm.add_tool_calls([("Write", {"file_path": "a.txt", "content": "a"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    llm.add_tool_calls([("Edit", {"file_path": "a.txt", "old_string": "a", "new_string": "b"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "fixed"})])
    agent = Agent(registry, project)
    agent.run("write a.txt")
    fixed = agent.run("fix what the review found")
    assert "write it" in fixed.plan  # the review's fix pass used to lose it
    assert "write it" not in llm.requests[3]["messages"][1]["content"]  # ...without opening the fix pass
    assert agent.files_written == ["a.txt"]


def test_familiar_rules_narrows_the_set_but_keeps_the_old_gates(monkeypatch, registry, project):
    rules = [*default_rules(), Always(), NoBash()]
    assert [r.name for r in enabled(rules, "")] == [r.name for r in rules]
    builtin = ["steering-before-finish", "pointer-finish", "checks-before-finish"]
    assert [r.name for r in enabled(rules, "off")] == builtin
    assert [r.name for r in enabled(rules, "no-bash")] == [*builtin, "no-bash"]

    events = []
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    agent = Agent(registry, project, on_event=events.append)
    assert [r.name for r in agent.rules.rules] == builtin
    agent.rules.rules.clear()  # no model call needed: task_start is sent before the first request
    agent.max_steps = 0
    agent.run("t")
    start = next(e for e in events if e["type"] == "task_start")
    assert start["harness"]["rules"] == "off" and start["guidance"] == "strict"


def test_an_exclusion_turns_off_one_rule_and_keeps_the_rest():
    """A single exclusion preserves the rest of the rule set and the original enable-list behavior."""
    rules = default_rules()
    all_names = {rule.name for rule in rules}
    builtin = {"steering-before-finish", "pointer-finish", "checks-before-finish"}
    assert {r.name for r in enabled(rules, "all,-plan-stale")} == all_names - {"plan-stale"}
    assert {r.name for r in enabled(rules, "all,-steering-before-finish")} == all_names
    assert {r.name for r in enabled(rules, "")} == all_names
    assert {r.name for r in enabled(rules, "on")} == all_names
    assert {r.name for r in enabled(rules, "all")} == all_names
    assert {r.name for r in enabled(rules, "off")} == builtin
    assert {r.name for r in enabled(rules, "checkpoints,plan-stale")} == builtin | {"plan-stale"}
    assert {r.name for r in enabled(rules, "plan-stale,-plan-stale")} == builtin


def test_features_follow_the_same_exclusions():
    """Features follow the rule setting, while omission from an enable list is not an explicit exclusion."""
    assert feature("task-state", "all,-plan-stale")
    assert not feature("task-state", "all,-task-state")
    assert not feature("task-state", "checkpoints")
    assert not feature("plan-stale-text", "checkpoints")
    assert not excluded("plan-stale-text", "checkpoints")


def test_the_recorded_setting_keeps_its_exclusions(monkeypatch):
    """The recorded setting keeps an exclusion even when it also selects all rules."""
    monkeypatch.delenv("LOCALAGENT_RULES", raising=False)
    monkeypatch.setenv("FAMILIAR_RULES", "")
    assert rules_setting() == ""
    monkeypatch.setenv("FAMILIAR_RULES", "ALL")
    assert rules_setting() == ""
    monkeypatch.setenv("FAMILIAR_RULES", " all , -Plan-Stale-Text ")
    assert rules_setting() == "all,-plan-stale-text"


def test_merge_keeps_a_single_refusal_as_it_is():
    assert merge_refusals(["Error: finish rejected. A."]) == "Error: finish rejected. A."
    assert merge_refusals(["Error: finish rejected. A.", "Error: B."]) == (
        "Error: finish rejected, for 2 reasons:\n\n1. A.\n\n2. B.")


def test_guidance_by_model_and_where_it_runs():
    local = Provider(name="local", base_url="http://127.0.0.1:1234/v1")
    cloud = Provider(name="cloud", base_url="https://api.example.com/v1")
    models = {"a": ModelSpec(name="a", provider="local", model_id="a"),
              "b": ModelSpec(name="b", provider="cloud", model_id="b"),
              "c": ModelSpec(name="c", provider="cloud", model_id="c", guidance="light")}
    registry = Registry(providers={"local": local, "cloud": cloud}, models=models, roles={"main": RoleSpec(model="a")})
    assert [guidance_of(registry.resolve("main", name)) for name in "abc"] == ["strict", "standard", "light"]

    data = registry.to_dict()
    data["models"]["a"]["guidance"] = "firm"
    with pytest.raises(RegistryError, match="guidance must be one of"):
        Registry.from_dict(data)


def test_guidance_follows_a_model_switch(llm, project):
    provider = Provider(name="scripted", base_url=llm.base_url)
    models = {"one": ModelSpec(name="one", provider="scripted", model_id="m1"),
              "two": ModelSpec(name="two", provider="scripted", model_id="m2", guidance="light", switchable=True)}
    registry = Registry(providers={"scripted": provider}, models=models, roles={"main": RoleSpec(model="one")})
    seen = []

    class Watch(Rule):
        name = "watch"

        def before_finish(self, success, summary, state):
            seen.append(state.guidance)

    agent = Agent(registry, project)
    agent.rules.rules.append(Watch())
    agent.request_model("two")  # taken before the first step
    llm.add_tool_calls([("finish", {"success": True, "summary": "x"})])
    agent.run("t")
    assert seen == ["light"]


def test_near_the_step_limit_the_model_is_told_twice_to_wrap_up(llm, registry, project):
    """H18b: [step 97/100] alone changes nothing; the reminder comes after the status line, once per mark."""
    for index in range(30):
        llm.add_tool_calls([("Glob", {"pattern": f"*{index}*"})])  # exercise the limit without repeating a call
    llm.add_text("Notes: looked at the files thirty times; nothing is left to do but stop. " * 2)
    events = []
    result = Agent(registry, project, on_event=events.append, max_steps=30).run("t")
    assert result.reason == "max_steps"

    def last_result(step):  # what the model reads after its step-th turn
        return llm.requests[step]["messages"][-1]["content"]

    assert last_result(20).endswith("[step 20/30 · context 120/8,192 tokens]\n[10 steps left of 30. Finish the step "
                                    "you are on and run its check; do not start a new one. If the task will not be "
                                    "done by then, leave the files in a working state: what is unfinished can be "
                                    "continued from your notes.]")
    assert "[3 steps left of 30. Wrap up now" in last_result(27)
    told = [n for n in range(1, 30) if "steps left of" in last_result(n)]
    assert told == [20, 27]
    reminded = [e for e in events if e["type"] == "rule"]
    assert [(e["rule"], e["action"]) for e in reminded] == [("step-reserve", "reminded")] * 2
    assert reminded[0]["detail"] == "10 steps left of 30: the model was told to wrap up"


def test_a_small_step_limit_gets_only_the_marks_that_fit(llm, registry, project, monkeypatch):
    for index in range(8):
        llm.add_tool_calls([("Glob", {"pattern": f"*{index}*"})])
    llm.add_text("Notes: nothing was changed; there is nothing left to do here. " * 2)
    Agent(registry, project, max_steps=8).run("t")
    told = [n for n in range(1, 8) if "steps left of" in llm.requests[n]["messages"][-1]["content"]]
    assert told == [5]  # 3 left; "10 left" of 8 would be noise

    monkeypatch.setenv("FAMILIAR_RULES", "off")
    for _ in range(8):
        llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text("Notes: nothing was changed; there is nothing left to do here. " * 2)
    Agent(registry, project, max_steps=8).run("t")
    assert not any("steps left of" in str(m.get("content")) for m in llm.requests[-1]["messages"])


def results(llm, request):
    """The tool results the model has read by its *request*-th request, oldest first."""
    return [m["content"] for m in llm.requests[request]["messages"] if m["role"] == "tool"]


def test_bash_does_not_view_project_files(llm, registry, project):
    """H5: the first two views of a project file are refused with the Read to use; what is not one runs."""
    (project / "src").mkdir()
    (project / "src" / "app.py").write_text("print('app')\n", encoding="utf-8")
    (project / "tmp").mkdir()
    (project / "tmp" / "out.log").write_text("log line\n", encoding="utf-8")
    commands = ["cat src/app.py", "cd src && head -n 5 app.py", "sed -n 1,3p src/app.py",  # the third one runs
                "cat tmp/out.log", "git --version | head -1", "cat missing.py", "tail -3 'src/app.py'"]
    for command in commands:
        llm.add_tool_calls([("Bash", {"command": command})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "looked"})])
    events = []
    Agent(registry, project, on_event=events.append, approver=allow).run("t")

    said = results(llm, len(commands))
    assert said[0].startswith("Error: not run. src/app.py is a file in the project: read it with Read")
    assert said[1].startswith("Error: not run. src/app.py")  # found through the cd
    assert "print('app')" in said[2] and "log line" in said[3] and "git version" in said[4]
    assert "No such file" in said[5] and "print('app')" in said[6]
    rules = [(e["rule"], e["action"]) for e in events if e["type"] == "rule"]
    assert rules == [("file-tools", "refused")] * 2


def test_bash_writes_a_file_once_refused_then_allowed(llm, registry, project):
    """H5: a shell write is refused once; run again it goes through, and Edit then asks for a fresh Read."""
    (project / "a.py").write_text("x = 1\n", encoding="utf-8")
    llm.add_tool_calls([("Read", {"file_path": "a.py"})])
    llm.add_tool_calls([("Bash", {"command": "sed -i 's/1/2/' a.py"})])
    llm.add_tool_calls([("Bash", {"command": "sed -i 's/1/2/' a.py"})])
    llm.add_tool_calls([("Edit", {"file_path": "a.py", "old_string": "x = 2", "new_string": "x = 3"})])
    llm.add_tool_calls([("Bash", {"command": "cat > b.py <<'EOF'\ny = 1\nEOF"})])  # the one refusal is spent
    llm.add_tool_calls([("Bash", {"command": "echo note > tmp/n.txt; echo done"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    Agent(registry, project, on_event=events.append, approver=allow).run("t")

    said = results(llm, 6)
    assert said[1].startswith("Error: not run. This command writes a.py from the shell.")
    assert "refused only once" in said[1]
    assert (project / "a.py").read_text(encoding="utf-8") == "x = 2\n"  # the second call ran; the Edit did not
    assert "Read it again" in said[3]
    assert (project / "b.py").is_file() and "done" in said[5]
    assert [e["rule"] for e in events if e["type"] == "rule"] == ["file-tools"]


def test_scratch_reached_through_a_cd_is_still_scratch(llm, registry, project):
    """Measured: `cd tmp && printf ... > legacy.json` was refused; the path alone does not say it is under tmp/."""
    (project / "tmp").mkdir()
    llm.add_tool_calls([("Bash", {"command": "cd tmp && printf '[1]' > legacy.json && cat legacy.json"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    events = []
    Agent(registry, project, on_event=events.append, approver=allow).run("t")
    assert "[1]" in results(llm, 1)[0] and not [e for e in events if e["type"] == "rule"]


def test_a_redirect_is_a_write_only_over_a_tracked_file(llm, registry, project):
    from familiar.worktree import git
    git.git("init", "-q", cwd=project)
    (project / "config.json").write_text("{}\n", encoding="utf-8")
    git.git("add", "config.json", cwd=project)
    llm.add_tool_calls([("Bash", {"command": "git --version > versions.txt"})])  # a command's output, a new file
    llm.add_tool_calls([("Bash", {"command": "git --version > versions.txt"})])  # ...and again: still untracked
    llm.add_tool_calls([("Bash", {"command": "git --version > config.json"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    Agent(registry, project, approver=allow).run("t")

    said = results(llm, 3)
    assert not said[0].startswith("Error") and not said[1].startswith("Error")
    assert said[2].startswith("Error: not run. This command writes config.json")
    assert (project / "config.json").read_text(encoding="utf-8") == "{}\n"


def test_without_the_file_tools_rule_bash_views_and_writes(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    (project / "a.py").write_text("x = 1\n", encoding="utf-8")
    llm.add_tool_calls([("Bash", {"command": "cat a.py"})])
    llm.add_tool_calls([("Bash", {"command": "sed -i 's/1/2/' a.py"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    Agent(registry, project, approver=allow).run("t")
    assert "x = 1" in results(llm, 2)[0]
    assert (project / "a.py").read_text(encoding="utf-8") == "x = 2\n"
