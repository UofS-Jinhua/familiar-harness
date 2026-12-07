"""The Plan tool: a plan made in a tool call outlives the thinking that made it."""

import json

import pytest

from familiar.agent import Agent, ChatSession
from familiar.agent.chat import STALE_STATUSES, format_history
from familiar.agent.prompts import OUTLINE_RULE, PLAN_RULE
from familiar.store import Store, TaskRecord
from familiar.tools import ToolError
from familiar.tools.plan import Plan, make_plan_tool, parse_plan, plan_from_text

STEPS = [{"step": "index.html + main.js skeleton; check: npm run build", "status": "in_progress"},
         {"step": "terrain.js: voxel heightmap; check: screenshot", "status": "pending"}]
NOTES = "Heightmap 96x96 from 3 octaves of value noise; waterfall follows steepest descent from the peak."


def pairs(plan: Plan) -> list[tuple[str, str]]:
    return [(step.text, step.status) for step in plan.steps]


def test_a_plan_is_read_the_way_models_write_it():
    todo_write = parse_plan([{"content": "write the skeleton", "status": "done"}, {"content": "add terrain"}])
    assert pairs(todo_write) == [("write the skeleton", "completed"), ("add terrain", "pending")]
    strings = parse_plan(["- [x] skeleton", "- [>] terrain", "waterfall"])
    assert pairs(strings) == [("skeleton", "completed"), ("terrain", "in_progress"), ("waterfall", "pending")]
    as_json = parse_plan(json.dumps(STEPS), NOTES)
    assert [s.text for s in as_json.steps] == [s["step"] for s in STEPS] and as_json.notes == NOTES
    assert pairs(parse_plan("1. skeleton\n2. terrain"))[1] == ("2. terrain", "pending")
    assert pairs(parse_plan([{"step": "x", "status": "In Progress"}])) == [("x", "in_progress")]
    assert pairs(parse_plan([{"step": "x", "status": "blocked"}])) == [("x", "pending")]
    checked = parse_plan([{"step": "x", "status": "pending", "check": "`npm test`", "accept": "the menu opens"}])
    assert (checked.steps[0].check, checked.steps[0].accept) == ("npm test", "the menu opens")
    for empty in ([], "", [{"status": "pending"}], ["  "]):
        with pytest.raises(ToolError, match="no steps"):
            parse_plan(empty)


def test_the_tool_records_the_plan_and_points_to_the_next_step():
    recorded = []
    tool = make_plan_tool(recorded.append, lambda: recorded[-1] if recorded else None)
    said = tool.call({"steps": STEPS, "notes": NOTES})
    assert said.startswith(f"Plan recorded: 0 of 2 steps completed. Next: 1. {STEPS[0]['step']}\nNot completed yet: 1, 2.")
    assert "No step names a check" in said  # said where it can be acted on, not only in the tool's description
    assert recorded[0].render() == (f"1. [>] {STEPS[0]['step']}\n2. [ ] {STEPS[1]['step']}\n\nNotes:\n{NOTES}")
    done = [{**s, "status": "completed"} for s in STEPS]
    assert tool.call({"steps": done}) == "Plan recorded: all 2 steps completed."
    assert recorded[1].notes == NOTES  # a list sent again without notes keeps the decisions


def test_steps_keep_their_numbers_when_the_list_is_sent_again():
    """H2a: a number is given once, in order, and never reused, so an update can name a step."""
    first = parse_plan([{"step": "a", "status": "completed"}, {"step": "b"}, {"step": "c", "check": "pytest -q"}])
    assert [s.id for s in first.steps] == [1, 2, 3] and first.last_id == 3
    first.steps[0].by = "self"
    again = parse_plan([{"id": 1, "step": "a, reworded", "status": "completed"}, {"step": " c "}, {"step": "d"}],
                       previous=first)  # b is dropped, c repeated by its text, a reworded under its number
    assert [(s.id, s.text) for s in again.steps] == [(1, "a, reworded"), (3, "c"), (4, "d")]
    assert again.steps[1].check == "pytest -q" and again.steps[0].by == "self" and again.last_id == 4
    third = parse_plan([{"step": "b"}, {"id": 4, "step": "d"}, {"id": 9, "step": "e"}, {"id": 4, "step": "f"}],
                       previous=again)  # 2 is not given again; a number the plan never had is not taken over
    assert [(s.id, s.text) for s in third.steps] == [(5, "b"), (4, "d"), (6, "e"), (7, "f")]
    reopened = parse_plan([{"id": 1, "step": "a", "status": "pending"}], previous=first)
    assert reopened.steps[0].by == ""  # no longer completed: nobody vouches for it


def test_one_step_is_updated_by_its_number():
    recorded = []
    tool = make_plan_tool(recorded.append, lambda: recorded[-1] if recorded else None)
    with pytest.raises(ToolError, match="give steps"):
        tool.call({})
    with pytest.raises(ToolError, match="no plan to update yet"):
        tool.call({"update": [{"id": 1, "status": "completed"}]})
    tool.call({"steps": [{"step": "a", "status": "in_progress"}, {"step": "b", "status": "pending", "check": "pytest -q"},
                         {"step": "c", "status": "pending"}], "notes": NOTES})
    said = tool.call({"update": [{"id": 1, "status": "done"}, {"id": "2", "status": "in_progress"}]})
    assert said == "Plan recorded: 1 of 3 steps completed. Next: 2. b (check: `pytest -q`)\nNot completed yet: 2, 3."
    assert pairs(recorded[-1]) == [("a", "completed"), ("b", "in_progress"), ("c", "pending")]
    assert recorded[-1].notes == NOTES and pairs(recorded[0])[0] == ("a", "in_progress")  # the earlier one is not edited
    with pytest.raises(ToolError, match="no step 7; its steps are numbered 1, 2, 3"):
        tool.call({"update": [{"id": 7, "status": "completed"}]})
    with pytest.raises(ToolError, match="changes nothing"):
        tool.call({"update": [{"id": 3}]})
    tool.call({"update": '{"id": 3, "check": "npm test"}'})  # as JSON text, one object: a check added later
    assert recorded[-1].steps[2].check == "npm test" and recorded[-1].steps[2].status == "pending"
    tool.call({"update": [{"id": 1, "status": "pending"}]})  # found a problem: back to not completed
    assert pairs(recorded[-1])[0] == ("a", "pending") and len(recorded) == 4


def test_the_checklist_carries_numbers_and_checks_and_reads_back():
    plan = parse_plan([{"step": "a", "status": "completed", "check": "pytest -q"},
                       {"step": "b (the cli)", "status": "in_progress", "accept": "--category works"},
                       {"step": "c()", "status": "pending", "check": "npm test", "accept": "it builds"}], NOTES)
    plan.steps[0].by = "check"
    text = plan.render()
    assert text == ("1. [x] a (check: `pytest -q`, passed)\n2. [>] b (the cli) (done when: --category works)\n"
                    f"3. [ ] c() (done when: it builds; check: `npm test`)\n\nNotes:\n{NOTES}")
    assert plan_from_text(text) == plan
    assert plan.to_event()["steps"][0] == {"id": 1, "step": "a", "status": "completed", "check": "pytest -q",
                                           "accept": "", "by": "check", "strength": "strong"}
    assert pairs(plan_from_text("- [ ] the rest")) == [("the rest", "pending")] and plan_from_text("") is None


def test_a_plan_stays_in_the_conversation_the_next_steps_see(llm, registry, project):
    """Thinking is not sent back; the plan is, as the Plan call's own arguments."""
    llm.add_tool_calls([("Plan", {"steps": STEPS, "notes": NOTES})])
    llm.add_tool_calls([("Write", {"file_path": "index.html", "content": "<canvas></canvas>\n"})])
    llm.add_tool_calls([("Plan", {"steps": [{**STEPS[0], "status": "completed"}, STEPS[1]], "notes": NOTES})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "skeleton written"})])  # the terrain is open: refused
    llm.add_tool_calls([("finish", {"success": True, "summary": "skeleton written; the terrain is left for later"})])
    events = []

    result = Agent(registry, project, on_event=events.append).run("build a voxel landscape")

    first = llm.requests[0]
    assert "Plan" in [t["function"]["name"] for t in first["tools"]]
    assert PLAN_RULE in first["messages"][0]["content"] and OUTLINE_RULE not in first["messages"][0]["content"]
    later = json.dumps(llm.requests[2]["messages"], ensure_ascii=False)
    assert NOTES in later and "0 of 2 steps completed. Next: 1. index.html" in later
    plans = [e for e in events if e["type"] == "plan"]
    calls = [e["id"] for e in events if e["type"] == "tool_call" and e["name"] == "Plan"]
    assert [p["id"] for p in plans] == calls and plans[1]["steps"][0]["status"] == "completed"
    assert plans[1]["steps"][0]["by"] == "self" and plans[1]["steps"][1]["by"] == ""  # the model's word, said so
    assert result.plan.startswith(f"1. [x] {STEPS[0]['step']}\n2. [ ] {STEPS[1]['step']}")


def test_the_status_line_counts_the_completed_steps_of_the_plan(llm, registry, project):
    """Measured: three runs recorded a plan once and never marked a step done; now every step shows the count."""
    from familiar.agent.handoff import session_digest

    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_tool_calls([("Plan", {"steps": STEPS})])
    llm.add_tool_calls([("Plan", {"steps": [{**STEPS[0], "status": "completed"}, STEPS[1]]})])
    for _ in range(2):  # a step is open: the first finish is refused (H2e)
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    Agent(registry, project).run("build a voxel landscape")

    results = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]
    assert results[0].endswith("tokens]")  # no plan yet, nothing to count
    assert results[1].endswith("tokens · plan 0/2 done]") and results[2].endswith("tokens · plan 1/2 done]")
    digest = session_digest(llm.requests[-1]["messages"])  # the mechanical handoff still drops the status line
    assert "Plan recorded: 1 of 2 steps completed" in digest and "plan 1/2 done" not in digest


def test_an_agent_that_only_reads_has_no_plan_to_make(llm, registry, project):
    llm.add_tool_calls([("finish", {"success": True, "summary": "read it"})])
    Agent(registry, project, read_only=True).run("what does a.txt say?")
    assert "Plan" not in [t["function"]["name"] for t in llm.requests[0]["tools"]]
    assert OUTLINE_RULE in llm.requests[0]["messages"][0]["content"]


def test_a_fresh_session_starts_from_the_plan(llm, registry, project):
    registry.models["test"].context_length = 1000  # hands off past the 750-token hard threshold
    llm.add_tool_calls([("Plan", {"steps": STEPS, "notes": NOTES})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=800)
    llm.add_text("Done: planned the scene. Next: the skeleton, as the plan says. " * 2)
    for _ in range(2):  # the plan's steps are open: the first finish is refused (H2e)
        llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    result = Agent(registry, project).run("build a voxel landscape")

    assert result.sessions == 2
    opening = llm.requests[3]["messages"][1]["content"]
    assert "# Plan so far" in opening and f"1. [>] {STEPS[0]['step']}" in opening and NOTES in opening
    assert "statuses may be out of date" in opening and "handoff notes and the files" in opening
    assert opening.index("# Plan so far") < opening.index("# Continue")


def test_thinking_stopped_at_its_limit_is_told_to_keep_what_it_decided_in_a_plan(llm, registry, project):
    registry.models["test"].max_thinking_tokens = 3_000
    llm.add_long_think(10_000)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    Agent(registry, project).run("build a voxel landscape")

    assert "record it with Plan" in llm.requests[1]["messages"][-1]["content"]


def plan_record(n: int, success: bool | None, plan: str) -> TaskRecord:
    return TaskRecord(f"t{n}", "c", float(n), float(n), f"task {n}", "result", success, "finished",
                      "m", ".", 1, 1, 10, 1.0, plan=plan)


def test_only_an_unfinished_task_hands_its_plan_to_the_next_one():
    text = format_history([plan_record(1, True, "- [x] all of it"), plan_record(2, False, "- [ ] the rest"),
                           plan_record(3, None, "- [>] half")])
    assert "Plan 1" not in text and "all of it" not in text
    # Models seldom mark steps done after recording them, so the next task is told not to trust the ticks.
    assert f"### Plan 2 when it stopped ({STALE_STATUSES})\n- [ ] the rest" in text
    assert "### Plan 3 when it stopped" in text


def test_trying_again_starts_from_the_plan_of_the_task_that_stopped(llm, registry, project, tmp_path):
    """Seen live: after an error, "try again" designed the whole project again for 16 minutes."""
    store = Store(tmp_path / "chat.db")
    session = ChatSession(registry, project, store=store, isolate=False)
    llm.add_tool_calls([("Plan", {"steps": STEPS, "notes": NOTES})])
    llm.add_tool_calls([("finish", {"success": False, "summary": "the model server went away"})])
    session.run("build a voxel landscape")
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    session.run("try again")

    stored = store.tasks(session.chat_id)[0]
    assert stored.plan.startswith(f"1. [>] {STEPS[0]['step']}") and NOTES in stored.plan
    opening = llm.requests[2]["messages"][1]["content"]
    assert "### Where the previous run stopped" in opening and "### Plan 1 when it stopped" not in opening
    assert all(step["step"] in opening for step in STEPS)
    assert "Unfinished steps:" in opening and stored.state["plan"][0]["status"] == "in_progress"
    store.close()
