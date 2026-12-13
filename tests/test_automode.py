"""Auto mode: one short request before the task decides between research and code."""

from conftest import make_pdf
from familiar.agent import ChatSession
from familiar.agent.automode import by_folder, parse, settings_mode, survey
from familiar.store import Store


def tool_names(request):
    return {t["function"]["name"] for t in request.get("tools", [])}


def finish(llm, summary="done"):
    llm.add_tool_calls([("finish", {"success": True, "summary": summary})])


def task_start(events):
    return next(e for e in events if e["type"] == "task_start")


def papers(project):
    (project / "papers").mkdir()
    for name in ("routing.pdf", "caching.pdf"):
        (project / "papers" / name).write_bytes(make_pdf(["A Study", "Results"]))


def test_a_task_about_papers_runs_in_research_mode(llm, registry, project, tmp_path):
    papers(project)
    llm.add_text("RESEARCH")
    llm.add_tool_calls([("Read", {"file_path": "papers/routing.pdf", "pages": "2"})])
    finish(llm, "The routing study has a results page [papers/routing.pdf, page 2].")
    events = []
    store = Store(tmp_path / "auto.db")
    chat = ChatSession(registry, project, store=store, isolate=False, mode="auto", on_event=events.append)
    assert chat.run("Compare what the two papers say about cost").success

    asked, working, _ = llm.requests
    # The question: the task and what the folder holds, no tools, no thinking, a one-word answer.
    prompt = asked["messages"][0]["content"]
    assert len(asked["messages"]) == 1 and "tools" not in asked
    assert "Compare what the two papers say about cost" in prompt
    assert "2 PDF, Word or PowerPoint documents, 0 source code files" in prompt and "papers/routing.pdf" in prompt
    assert asked["reasoning_effort"] == "none" and asked["max_tokens"] == 16
    # The task itself: research's prompt and tools from the first request on.
    assert "research mode" in working["messages"][0]["content"]
    assert "ReadPaper" in tool_names(working) and "RunTests" not in tool_names(working)
    start = task_start(events)
    assert start["mode"] == "research" and start["auto_mode"]["by"] == "model"
    assert start["auto_mode"]["model"] == "test"
    [record] = store.tasks(chat.chat_id)
    assert record.mode == "research"

    # The follow-up is asked with the mode the chat ran in, and may go the other way.
    llm.add_text("CODE")
    finish(llm)
    events.clear()
    assert chat.run("Now write a script that plots the two numbers").success
    choosing, working = llm.requests[-2:]
    prompt = choosing["messages"][0]["content"]
    assert 'previous task ran in RESEARCH mode: "Compare what the two papers say about cost"' in prompt
    assert "RunTests" in tool_names(working) and task_start(events)["mode"] == "code"
    assert [t.mode for t in store.tasks(chat.chat_id)] == ["research", "code"]
    store.close()


def test_a_coding_task_runs_in_code_mode(llm, registry, project):
    (project / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (project / "app.py").write_text("print('hi')\n", encoding="utf-8")
    llm.add_text("CODE.")
    finish(llm)
    events = []
    chat = ChatSession(registry, project, isolate=False, mode="auto", on_event=events.append)
    assert chat.run("Make app.py greet by name").success

    asked, working = llm.requests
    assert "1 source code files" in asked["messages"][0]["content"]
    assert "project file" in asked["messages"][0]["content"]
    assert {"RunTests", "Plan"} <= tool_names(working) and "ReadPaper" not in tool_names(working)
    assert "research mode" not in working["messages"][0]["content"]
    start = task_start(events)
    assert start["mode"] == "code" and start["auto_mode"]["by"] == "model"


def test_the_system_prompt_is_the_one_a_manual_choice_gets(llm, registry, project):
    papers(project)
    llm.add_text("RESEARCH")
    finish(llm)
    finish(llm)
    ChatSession(registry, project, isolate=False, mode="auto").run("Summarize the papers")
    ChatSession(registry, project, isolate=False, mode="research").run("Summarize the papers")
    auto, manual = llm.requests[1], llm.requests[2]
    assert auto["messages"][0]["content"] == manual["messages"][0]["content"]  # invariant 2: the prefix is shared
    assert tool_names(auto) == tool_names(manual)


def test_without_an_answer_the_folder_decides(llm, registry, project):
    papers(project)
    llm.add_text("I am not sure what you mean.")
    finish(llm)
    events = []
    ChatSession(registry, project, isolate=False, mode="auto", on_event=events.append).run("What do these say?")
    start = task_start(events)
    assert start["mode"] == "research" and start["auto_mode"]["by"] == "folder"
    assert "I am not sure" in start["auto_mode"]["detail"]

    (project / "main.go").write_text("package main\n", encoding="utf-8")
    llm.add_error(400, '{"error": "bad request"}')
    finish(llm)
    events.clear()
    ChatSession(registry, project, isolate=False, mode="auto", on_event=events.append).run("What do these say?")
    start = task_start(events)
    assert start["mode"] == "code" and start["auto_mode"]["by"] == "folder"
    assert "no answer" in start["auto_mode"]["detail"]


def test_a_mode_the_user_chose_asks_nothing(llm, registry, project):
    papers(project)
    finish(llm)
    events = []
    ChatSession(registry, project, isolate=False, mode="code", on_event=events.append).run("Summarize the papers")
    assert len(llm.requests) == 1
    assert task_start(events)["mode"] == "code" and "auto_mode" not in task_start(events)


def test_the_answer_and_the_folder_rules():
    assert parse("RESEARCH") == "research" and parse("code") == "code"
    assert parse("**Research** (not code)") == "research" and parse("Code, not research") == "code"
    assert parse("Either") is None


def test_the_folder_survey_skips_tool_folders(project):
    papers(project)
    (project / "node_modules" / "x").mkdir(parents=True)
    (project / "node_modules" / "x" / "index.js").write_text("", encoding="utf-8")
    (project / "notes").mkdir()
    found = survey(project)
    assert (found.documents, found.sources, found.notes) == (2, 0, True)
    assert by_folder(found, []) == "research"
    (project / "src.py").write_text("", encoding="utf-8")
    assert by_folder(survey(project), []) == "code"
    assert by_folder(survey(project / "notes"), []) == "code"  # nothing at all: code


def test_the_status_bar_setting_reads_the_old_switch():
    assert settings_mode({"agent_mode": "auto", "research": True}) == "auto"
    assert settings_mode({"research": True}) == "research"
    assert settings_mode({}) == "code" and settings_mode({"agent_mode": "bogus"}) == "code"
