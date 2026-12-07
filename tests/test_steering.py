from familiar.agent import Agent
from familiar.agent.loop import NUDGE


def test_queued_message_is_added_before_the_next_model_call(llm, registry, project):
    llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
    agent = Agent(registry, project)
    agent.steer("also update the README")
    agent.run("fix the bug")
    last = llm.requests[0]["messages"][-1]
    assert last["role"] == "user" and "also update the README" in last["content"]


def test_finish_waits_for_a_pending_message(llm, registry, project):
    llm.add_tool_calls([("Glob", {"pattern": "*"}), ("finish", {"success": True, "summary": "early"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "handled the new request"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "handled the new request"})])
    events = []
    agent = Agent(registry, project, on_event=events.append)

    def steer_during_first_tool(event):
        events.append(event)
        if event["type"] == "tool_call" and event["name"] == "Glob":
            agent.steer("please also run the tests")

    agent.on_event = steer_during_first_tool
    result = agent.run("task")

    assert result.summary == "handled the new request" and result.steps == 3
    second = llm.requests[1]["messages"]
    assert "finish rejected" in second[-2]["content"]
    assert second[-1]["role"] == "user" and "please also run the tests" in second[-1]["content"]
    assert [e["text"] for e in events if e["type"] == "steer"] == ["please also run the tests"]


def test_blank_messages_are_ignored(llm, registry, project):
    llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
    agent = Agent(registry, project)
    agent.steer("   ")
    agent.run("task")
    assert llm.requests[0]["messages"][-1]["content"] == "task"


NOTES = "Done: looked at the files. Next: fix the bug in a.txt and verify it. " * 2


def test_what_the_user_said_opens_every_later_session_in_their_words(llm, registry, project):
    """H15. Measured: the correction went into the handoff notes, and the next session did the original task."""
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)  # crosses the handoff threshold
    llm.add_text(NOTES)  # the notes do not mention the user's message
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    agent = Agent(registry, project)
    agent.on_event = lambda e: agent.steer("Change the code, but do not push yet.") if e["type"] == "step_start" \
        and e["step"] == 1 else None
    result = agent.run("fix the bug")

    assert result.sessions == 2 and agent.steers == ["Change the code, but do not push yet."]
    opening = llm.requests[3]["messages"][1]["content"]
    assert "# Messages the user sent while you worked" in opening
    assert "1. Change the code, but do not push yet." in opening
    assert opening.index("# Task (work on it now)") < opening.index("# Messages the user sent") \
        < opening.index("# Progress so far")
    assert "# Messages the user sent" not in llm.requests[0]["messages"][1]["content"]

    # A review's fix pass is another run of the same task: it opens with the user's words too.
    llm.add_tool_calls([("finish", {"success": True, "summary": "fixed"})])
    agent.on_event = None
    agent.run("fix what the reviewer found")
    assert "1. Change the code, but do not push yet." in llm.requests[5]["messages"][1]["content"]


def test_many_messages_keep_the_newest_and_say_how_many_were_left_out():
    from familiar.agent.prompts import build_session_message, capped_steers

    steers = [f"message {n}: " + "x" * 900 for n in range(1, 4)]
    text = capped_steers(steers)
    assert text.startswith("(1 earlier message omitted.)") and "2. message 2" in text and "3. message 3" in text
    assert "message 1" not in text
    assert capped_steers(["y" * 5000]).endswith("[... cut]")
    assert build_session_message("t", steers=["also the README"]).startswith("# Task (work on it now)\n\nt\n\n# Messages")


def test_without_the_feature_a_fresh_session_opens_as_before(llm, registry, project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "off")
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*.txt"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    llm.add_text(NOTES)
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    agent = Agent(registry, project)
    agent.on_event = lambda e: agent.steer("do not push") if e["type"] == "step_start" and e["step"] == 1 else None
    agent.run("fix the bug")
    assert "do not push" not in llm.requests[3]["messages"][1]["content"]


def test_a_message_sent_during_a_text_reply_is_read_once_and_not_nudged(llm, registry, project):
    """A message queued during a text reply is read once on a new step, without a tool-call nudge."""
    llm.add_text("I will look into it.")
    finish = [("finish", {"success": True, "summary": "Handled the new request."})]
    llm.add_tool_calls(finish)
    llm.add_tool_calls(finish)  # the correction can prompt the memory reminder at finish
    events = []
    agent = Agent(registry, project, mode="code")

    def steer_after_text(event):
        events.append(event)
        if event["type"] == "assistant":
            agent.steer("please also run the tests")

    agent.on_event = steer_after_text
    result = agent.run("task")

    last = llm.requests[1]["messages"][-1]
    assert last["role"] == "user" and "please also run the tests" in last["content"]
    assert all(NUDGE not in message["content"] for request in llm.requests for message in request["messages"])
    assert [event["text"] for event in events if event["type"] == "steer"] == ["please also run the tests"]
    assert result.success and result.steps == len(llm.requests)
