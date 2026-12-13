"""What a task knows about its project before it starts: kept facts, notes already written, instruction files."""

import hashlib
import os
import re
import subprocess
from datetime import datetime

import pytest
from conftest import make_pdf, rules_except
from starlette.testclient import TestClient

from familiar.agent import ChatSession
from familiar.agent.loop import Agent
from familiar.agent.prompts import (MAX_INSTRUCTION_TOKENS, build_system_prompt, estimate_tokens, format_instructions,
                                    root_instructions)
from familiar.agent.research import notes_index, notes_path, save_notes
from familiar.memory import (
    MAX_MEMORY_CHARS, REPLACE_WARNING, STALE_WARNING, add_memory, change_memory, clean_proposals, memory_block, memory_path,
    read_memory, read_user_memory, remember, user_memory_block, user_memory_path,
)
from familiar.procutil import quiet
from familiar.server import create_app
from familiar.store import Store
from familiar.worktree.git import git, head


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "memory.db")
    s.save_settings({"memory_auto_keep": False})  # these tests cover facts and pointers waiting for Keep
    yield s
    s.close()


def first_user_text(request):
    content = next(m for m in request["messages"] if m["role"] == "user")["content"]
    return content if isinstance(content, str) else " ".join(p.get("text", "") for p in content)


def finish_schema(request):
    return next(t["function"] for t in request["tools"] if t["function"]["name"] == "finish")


def item(text, kind="fact", scope="project"):
    return {"type": kind, "text": text, "scope": scope}


@pytest.fixture(autouse=True)
def said_unchecked(monkeypatch):
    """These tests store memories; whether the user said them is tests/test_memory_said.py's (H32)."""
    monkeypatch.setenv("FAMILIAR_RULES", rules_except("memory-said"))


@pytest.fixture
def memory_repo(project):
    git("init", "-q", "-b", "main", cwd=project)
    git("config", "user.name", "Test", cwd=project)
    git("config", "user.email", "test@example.com", cwd=project)
    (project / "Makefile").write_text("check:\n\techo check\n", encoding="utf-8")
    (project / "other.txt").write_text("other\n", encoding="utf-8")
    git("add", ".", cwd=project)
    git("commit", "-qm", "initial", cwd=project)
    return project


def memory_line(project):
    return next(line for line in memory_path(project).read_text(encoding="utf-8").splitlines()
                if line.startswith("- "))


def commit_file(project, file):
    (project / file).write_text("changed\n", encoding="utf-8")
    git("add", "--", file, cwd=project)
    git("commit", "-qm", "change file", cwd=project)


def test_source_metadata_records_time_project_head_and_existing_workspace_paths(memory_repo, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    fact = item(f"Tests run with Makefile; missing.py and {outside.as_posix()} are unrelated")
    before = datetime.now().strftime("%Y-%m-%d %H:%M")
    add_memory(memory_repo, [fact])
    after = datetime.now().strftime("%Y-%m-%d %H:%M")
    line = memory_line(memory_repo)
    source = re.search(r"<!-- familiar: (.*?), commit ([0-9a-f]{12}), files: (.*?) -->$", line)
    assert source and before <= source[1] <= after
    assert source[2] == head(memory_repo)[:12] and source[3] == "Makefile"
    assert read_memory(memory_repo) == [fact]
    assert "<!--" not in memory_block(memory_repo) and STALE_WARNING not in memory_block(memory_repo)


def test_paths_include_directories_quotes_links_absolute_paths_and_at_most_five(memory_repo):
    for name in ("source folder", "src", "docs", "tests", "sixth"):
        (memory_repo / name).mkdir()
    text = (f'Locations: `./Makefile`, [build](Makefile), "{memory_repo / "source folder"}", '
            "src/; docs; tests; sixth; ../outside")
    add_memory(memory_repo, [item(text, "pointer")])
    assert memory_line(memory_repo).endswith("files: Makefile; source folder; src; docs; tests -->")


def test_the_folder_itself_and_words_in_another_case_are_not_sources(memory_repo):
    (memory_repo / "tests").mkdir()
    add_memory(memory_repo, [item("Tests run from . with make check")])
    assert "files:" not in memory_line(memory_repo)


@pytest.mark.parametrize("kind,scope", [("preference", "project"), ("preference", "all"), ("user", "all")])
def test_preferences_and_profiles_only_record_time(memory_repo, kind, scope):
    direct = item("Use Makefile", kind, scope)
    remember(memory_repo, [direct])
    path = memory_path(memory_repo) if scope == "project" else user_memory_path()
    line = next(line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("- "))
    assert re.fullmatch(r"- \[" + kind + r"\] Use Makefile <!-- familiar: \d{4}-\d\d-\d\d \d\d:\d\d -->", line)


@pytest.mark.parametrize("empty_repo", [False, True])
def test_non_repository_and_unborn_head_omit_commit(project, empty_repo):
    if empty_repo:
        git("init", "-q", cwd=project)
    (project / "Makefile").write_text("check", encoding="utf-8")
    add_memory(project, [item("Tests run with Makefile")])
    assert ", files: Makefile -->" in memory_line(project) and "commit " not in memory_line(project)


@pytest.mark.parametrize("file,stale", [("Makefile", True), ("other.txt", False)])
def test_only_commits_touching_source_paths_mark_a_fact(memory_repo, file, stale):
    add_memory(memory_repo, [item("Tests run with Makefile")])
    saved = memory_path(memory_repo).read_bytes()
    commit_file(memory_repo, file)
    assert (STALE_WARNING in memory_block(memory_repo)) is stale
    assert memory_path(memory_repo).read_bytes() == saved
    assert read_memory(memory_repo) == [item("Tests run with Makefile")]


def test_directory_source_checks_commits_to_children(memory_repo):
    folder = memory_repo / "tests"
    folder.mkdir()
    (folder / "check.txt").write_text("check", encoding="utf-8")
    git("add", ".", cwd=memory_repo)
    git("commit", "-qm", "add tests", cwd=memory_repo)
    add_memory(memory_repo, [item("Checks live in tests", "pointer")])
    commit_file(memory_repo, "tests/check.txt")
    assert "- Checks live in tests" + STALE_WARNING in memory_block(memory_repo)


def test_a_source_commit_removed_by_rewriting_history_is_stale(memory_repo):
    add_memory(memory_repo, [item("Tests run with Makefile")])
    old = head(memory_repo)
    git("commit", "--amend", "-qm", "rewritten initial", cwd=memory_repo)
    git("reflog", "expire", "--expire=now", "--all", cwd=memory_repo)
    git("gc", "--prune=now", cwd=memory_repo)
    assert git("cat-file", "-e", old, cwd=memory_repo, check=False).returncode != 0
    assert STALE_WARNING in memory_block(memory_repo)


@pytest.mark.parametrize("repository", [False, True])
@pytest.mark.parametrize("change", ["mtime", "deleted"])
def test_without_a_source_commit_checks_mtime_and_missing_files(project, repository, change):
    file = project / "Makefile"
    file.write_text("check", encoding="utf-8")
    add_memory(project, [item("Tests run with Makefile")])
    if repository:
        git("init", "-q", cwd=project)
    kept = datetime.strptime(re.search(r"familiar: (.*?), files:", memory_line(project))[1], "%Y-%m-%d %H:%M").timestamp()
    os.utime(file, (kept - 60, kept - 60))
    assert STALE_WARNING not in memory_block(project)
    if change == "deleted":
        file.unlink()
    else:
        os.utime(file, (kept + 60, kept + 60))
    assert STALE_WARNING in memory_block(project)


def test_old_lines_preferences_profiles_and_lines_without_files_are_never_marked(project):
    path = memory_path(project)
    path.parent.mkdir()
    source = " <!-- familiar: 2000-01-01 00:00, files: missing.py -->"
    text = ("- old fact\n- [pointer] old pointer\n- [fact] no paths <!-- familiar: 2000-01-01 00:00 -->\n"
            + "- [preference] Prefer missing.py" + source + "\n- [user] Knows missing.py" + source + "\n")
    path.write_text(text, encoding="utf-8")
    assert STALE_WARNING not in memory_block(project)
    user_memory_path().parent.mkdir(parents=True, exist_ok=True)
    user_memory_path().write_text("- [user] Knows missing.py" + source, encoding="utf-8")
    assert STALE_WARNING not in user_memory_block()
    add_memory(project, [item("new fact")])
    assert path.read_text(encoding="utf-8").startswith(text)


@pytest.mark.parametrize("source,stale", [
    ("<!-- familiar: 2000-01-01 00:00, files: missing.py", False),
    ("<!-- familiar: invalid time, files: Makefile -->", False),
    ("<!-- familiar: 2000-01-01 00:00, commit broken, files: Makefile -->", True),
    ("<!-- familiar: 2000-01-01 00:00, files:  -->", False),
    ("<!-- familiar: 2000-01-01 00:00, files: ../outside -->", False),
    ("<!-- familiar: 2000-01-01 00:00, unknown: x -->", False),
    ("<!-- other metadata -->", False),
])
def test_user_damaged_metadata_keeps_the_text_and_ignores_unrecognized_parts(project, source, stale):
    (project / "Makefile").write_text("check", encoding="utf-8")
    path = memory_path(project)
    path.parent.mkdir()
    path.write_text("- [fact] Tests run with Makefile " + source + "\n", encoding="utf-8")
    assert read_memory(project) == [item("Tests run with Makefile")]
    assert (STALE_WARNING in memory_block(project)) is stale


def test_edit_preserves_original_source_and_does_not_add_a_second_comment(memory_repo):
    fact = item("Tests run with Makefile")
    add_memory(memory_repo, [fact])
    original_source = memory_line(memory_repo).split(" <!--", 1)[1]
    commit_file(memory_repo, "Makefile")
    assert change_memory(memory_repo, fact, "Check the Makefile")
    assert memory_line(memory_repo) == "- [fact] Check the Makefile <!--" + original_source
    assert STALE_WARNING in memory_block(memory_repo)


@pytest.mark.parametrize("mode", ["code", "research", "write"])
def test_stale_fact_is_in_the_real_first_http_message_only(memory_repo, llm, registry, store, mode):
    fact = item("Tests run with Makefile")
    add_memory(memory_repo, [fact])
    commit_file(memory_repo, "Makefile")
    saved = memory_path(memory_repo).read_bytes()
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    chat = ChatSession(registry, memory_repo, store=store, isolate=False, mode=mode)
    assert chat.run("inspect").success
    request = llm.requests[-1]
    assert "- Tests run with Makefile" + STALE_WARNING in first_user_text(request)
    assert STALE_WARNING not in request["messages"][0]["content"]
    assert "<!--" not in first_user_text(request)
    assert memory_path(memory_repo).read_bytes() == saved
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        response = client.get("/api/memory", headers={"Authorization": "Bearer t0ken"}, params={"chat_id": chat.chat_id})
        assert response.json()["items"] == [fact]


def test_web_keep_records_the_project_head_at_keep_time_instead_of_the_chat_branch(memory_repo, store):
    from familiar.worktree import manager

    chat = store.new_chat(memory_repo, "memory")
    worktree = manager.prepare(memory_repo, chat).worktree
    store.set_chat_branch(chat, worktree.branch, worktree.base)
    (worktree.path / "branch-only.txt").write_text("branch", encoding="utf-8")
    git("add", ".", cwd=worktree.path)
    git("commit", "-qm", "branch change", cwd=worktree.path)
    commit_file(memory_repo, "other.txt")
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        response = client.post("/api/memory", headers={"Authorization": "Bearer t0ken"}, json={
            "chat_id": chat, "facts": [item("Tests run with Makefile; branch-only.txt is unrelated", "pointer")]})
        assert response.status_code == 200
    assert memory_line(memory_repo).endswith(f"commit {head(memory_repo)[:12]}, files: Makefile -->")
    assert head(memory_repo) != head(worktree.path) and not memory_path(worktree.path).exists()


def test_staleness_snapshot_survives_handoff_and_continue_checks_again(memory_repo, llm, registry, store):
    add_memory(memory_repo, [item("Tests run with Makefile")])
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    notes = "## Next\nInspect the folder.\n## Decisions\nKeep files.\n## Do not retry\nNone."
    llm.add_text(notes)
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text(notes)

    def change_on_handoff(event):
        if event["type"] == "handoff":
            commit_file(memory_repo, "Makefile")

    chat = ChatSession(registry, memory_repo, store=store, isolate=False, max_steps=3,
                       step_extension="off", on_event=change_on_handoff)
    result = chat.run("inspect")
    assert result.sessions == 2 and result.reason == "max_steps"
    assert STALE_WARNING not in first_user_text(llm.requests[0])
    assert STALE_WARNING not in first_user_text(llm.requests[-1])
    registry.models["test"].context_length = 8192
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    ChatSession(registry, memory_repo, store=store, chat_id=chat.chat_id, isolate=False).run("", continues=chat.task_id)
    assert STALE_WARNING in first_user_text(llm.requests[-1])


def test_staleness_disabled_first_request_matches_the_original_byte_for_byte(memory_repo, llm, registry, store, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,handoff-facts,plan-checks")
    fact = item("Tests run with Makefile")
    add_memory(memory_repo, [fact])
    assert memory_path(memory_repo).read_text(encoding="utf-8").endswith("- [fact] Tests run with Makefile\n")
    original_block = ("## Project memory\n### Facts\n- Tests run with Makefile\n"
                      "They were true when kept; if the files say otherwise now, the files win.")
    assert memory_block(memory_repo) == original_block
    finish = ("finish", {"success": True, "summary": "done"})
    llm.add_tool_calls([finish])
    ChatSession(registry, memory_repo, store=store, isolate=False).run("same task")
    original = llm.requests[-1]
    path = memory_path(memory_repo)
    path.write_text("- [fact] Tests run with Makefile <!-- familiar: 2000-01-01 00:00, files: missing.py -->\n", encoding="utf-8")
    llm.add_tool_calls([finish])
    ChatSession(registry, memory_repo, store=store, isolate=False).run("same task")
    assert llm.requests[-1] == original
    monkeypatch.setenv("FAMILIAR_RULES", "memory-types,memory-staleness,handoff-facts,plan-checks")
    llm.add_tool_calls([finish])
    ChatSession(registry, memory_repo, store=store, isolate=False).run("same task")
    enabled = llm.requests[-1]
    assert first_user_text(enabled).replace(STALE_WARNING, "") == first_user_text(original)
    assert enabled["messages"][0] == original["messages"][0] and enabled["tools"] == original["tools"]


def test_staleness_alone_without_types_preserves_legacy_write_and_opening(project, monkeypatch):
    monkeypatch.setenv("FAMILIAR_RULES", "memory-staleness")
    add_memory(project, ["Tests run with Makefile"])
    assert "<!--" not in memory_line(project)
    assert memory_block(project) == ("## Project memory (facts the user kept from earlier tasks in this folder)\n"
                                     "- Tests run with Makefile\n"
                                     "They were true when kept; if the files say otherwise now, the files win.")


def test_kept_facts_live_in_the_folder_and_stay_out_of_git(project):
    subprocess.run(["git", "init", "-q"], cwd=project, check=True, **quiet())
    assert add_memory(project, clean_proposals(["Tests run with  .venv/bin/python -m pytest", "Docs are in Chinese"])) == [
        item("Tests run with .venv/bin/python -m pytest"), item("Docs are in Chinese")]
    assert add_memory(project, clean_proposals(["docs are in chinese", "The API lives in server/app.py"])) == [
        item("The API lives in server/app.py")]
    assert read_memory(project) == [item("Tests run with .venv/bin/python -m pytest"), item("Docs are in Chinese"),
                                    item("The API lives in server/app.py")]
    assert memory_path(project).read_text(encoding="utf-8").startswith("# Project memory")
    status = subprocess.run(["git", "status", "--porcelain", "--ignored=no"], cwd=project, capture_output=True,
                            text=True, check=True, **quiet())
    assert status.stdout == ""  # .familiar/ ignores itself, like the attachments folder


def test_the_block_shows_the_newest_facts_when_there_are_too_many(project):
    assert memory_block(project) == ""
    add_memory(project, [item(f"fact {n:03d} " + "x" * 200) for n in range(40)])
    block = memory_block(project)
    assert len(block) < MAX_MEMORY_CHARS + 400
    assert "fact 039" in block and "fact 000" not in block and "older ones are left out" in block
    assert block.endswith("the files win.\n" + REPLACE_WARNING)


def test_proposals_are_cleaned_to_three_short_lines():
    assert clean_proposals(None) == [] and clean_proposals("one fact") == [item("one fact")]
    assert clean_proposals(["a", " A ", " b\n c ", 3, "", "d", "e"]) == [item("a"), item("b c"), item("d")]
    assert len(clean_proposals(["y" * 1000])[0]["text"]) == 300


def test_the_notes_index_says_what_is_answered_and_what_is_stale(project):
    assert notes_index(project) == ""
    paper = project / "paper.pdf"
    paper.write_bytes(make_pdf(["A Study of Routers", "Routing saves 40 percent."]))
    digest = hashlib.sha256(paper.read_bytes()).hexdigest()[:12]
    save_notes(notes_path(project, paper), "paper.pdf", 2, "How much does routing save?", digest, "m", "1 part", "40%")
    save_notes(notes_path(project, paper), "paper.pdf", 2, "Summarize the paper", "000000000000", "m", "1 part", "…")
    gone = project / "old.pdf"
    save_notes(notes_path(project, gone), "old.pdf", 1, "What was it?", "111111111111", "m", "1 part", "…")

    index = notes_index(project)
    assert "- notes/paper.md — paper.pdf\n  - How much does routing save?\n" in index
    assert "  - Summarize the paper (on an older version of the document)" in index
    assert "- notes/old.md — old.pdf (the document is no longer there)" in index
    assert "only for what the notes do not answer" in index


def test_a_new_research_chat_starts_from_the_notes_and_the_memory(llm, registry, project, store):
    paper = project / "paper.pdf"
    paper.write_bytes(make_pdf(["A Study of Routers"]))
    digest = hashlib.sha256(paper.read_bytes()).hexdigest()[:12]
    save_notes(notes_path(project, paper), "paper.pdf", 1, "How much does routing save?", digest, "m", "1 part", "40%")
    add_memory(project, [item("The user cares about inference cost")])

    llm.add_tool_calls([("finish", {"success": True, "summary": "40%"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    ChatSession(registry, project, store=store, isolate=False, mode="research").run("routing savings?")
    ChatSession(registry, project, store=store, isolate=False, mode="code").run("fix it")

    research, coding = (first_user_text(r) for r in llm.requests)
    assert "The user cares about inference cost" in research and "How much does routing save?" in research
    assert research.index("Project memory") < research.index("Notes already in notes/") < research.index("# Task")
    assert "The user cares about inference cost" in coding and "Notes already" not in coding  # notes are research's


def test_a_new_fact_leaves_the_system_prompt_alone(llm, registry, project, store):
    """Memory goes in the first message: the cached prefix of the next task is the same as the last one's."""
    llm.add_tool_calls([("finish", {"success": True, "summary": "one"})])
    llm.add_tool_calls([("finish", {"success": True, "summary": "two"})])
    ChatSession(registry, project, store=store, isolate=False).run("first")
    add_memory(project, [item("Something worth knowing")])
    ChatSession(registry, project, store=store, isolate=False).run("second")
    first, second = llm.requests
    assert first["messages"][0] == second["messages"][0] and first["tools"] == second["tools"]
    assert "Something worth knowing" in first_user_text(second)


def test_only_the_main_agent_proposes_and_only_a_finish_counts(llm, registry, project, store):
    llm.add_tool_calls([("finish", {"success": True, "summary": "done",
                                    "remember": ["Run tests with pytest -q", "", "Run tests with pytest -q"]})])
    events = []
    result = ChatSession(registry, project, store=store, isolate=False, on_event=events.append).run("x")
    assert result.remember == [item("Run tests with pytest -q")]
    assert next(e for e in events if e["type"] == "finish")["remember"] == [item("Run tests with pytest -q")]
    assert read_memory(project) == []  # a proposal only: nothing is kept until the user says so
    assert "remember" in finish_schema(llm.requests[0])["parameters"]["properties"]

    llm.add_tool_calls([("finish", {"success": True, "summary": "ok"})])
    Agent(registry, project, role="subagent").run("y")
    assert "remember" not in finish_schema(llm.requests[-1])["parameters"]["properties"]

    llm.add_text("The answer is 42.")
    llm.add_text("The answer is 42.")
    assert Agent(registry, project).run("z").remember == []  # an implicit finish proposes nothing


def test_the_page_keeps_what_the_user_accepts(project, tmp_path, store):
    chat_id = store.new_chat(str(project), title="t")
    auth = {"Authorization": "Bearer t0ken"}
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        assert client.get("/api/memory", params={"chat_id": chat_id}).status_code == 401
        assert client.get("/api/memory", headers=auth, params={"chat_id": chat_id}).json()["facts"] == []
        kept = client.post("/api/memory", headers=auth, json={"chat_id": chat_id, "facts": ["Docs are in Chinese"]})
        assert kept.status_code == 200 and kept.json()["added"] == ["Docs are in Chinese"]
        assert read_memory(project) == [item("Docs are in Chinese")]
        assert client.post("/api/memory", headers=auth, json={"chat_id": "nope", "facts": ["x"]}).status_code == 404
        assert client.post("/api/memory", headers=auth, json={"chat_id": chat_id, "facts": "x"}).status_code == 400


def test_types_scope_and_model_boundary():
    assert clean_proposals([
        {"type": "unexpected", "text": " old\n fact ", "scope": "all"},
        {"type": "preference", "text": "pytest first"},
        {"type": "user", "text": "Python developer", "scope": "project"},
        item("fourth"),
    ]) == [item("old fact"), item("pytest first", "preference"), item("Python developer", "user", "all")]
    assert clean_proposals([{}, None, {"text": 5}, " ", item("One"), item(" oNe ", "pointer")]) == [item("One")]
    assert clean_proposals([item("global", "preference", "all"), item("here", "pointer", "all")]) == [
        item("global", "preference", "all"), item("here", "pointer")]


def test_files_types_headers_metadata_and_manual_edits(project):
    all_types = [item("Chinese", "preference"), item("Python", "user"), item("Layout", "fact"), item("pytest", "pointer")]
    add_memory(project, all_types)
    assert read_memory(project) == all_types
    assert "Preferences for this project" in memory_path(project).read_text(encoding="utf-8")
    global_item = item("Python developer", "user", "all")
    assert remember(project, [global_item]) == [global_item]
    assert "shared across all projects and things about you" in user_memory_path().read_text(encoding="utf-8")
    path = memory_path(project)
    old = "# My own heading\nprose\n- old fact <!-- source: old -->\n- [pointer] pytest -x <!-- future metadata -->\n- [user]\n- \n- [unknown] keep this\n"
    path.write_text(old, encoding="utf-8")
    assert read_memory(project) == [item("old fact"), item("pytest -x", "pointer"), item("[unknown] keep this")]
    add_memory(project, [item("Added")])
    assert path.read_text(encoding="utf-8").startswith(old)
    assert change_memory(project, item("pytest -x", "pointer"), "pytest -q")
    assert "- [pointer] pytest -q <!-- future metadata -->" in path.read_text(encoding="utf-8")
    assert change_memory(project, item("old fact"), None)
    assert "old fact" not in path.read_text(encoding="utf-8")
    assert not change_memory(project, item("not there"), None)


def test_blocks_group_by_type_and_only_facts_have_the_warning(project):
    add_memory(project, [item("place", "pointer"), item("knowledge"), item("correction", "preference"), item("profile", "user")])
    block = memory_block(project)
    assert block.index("### User") < block.index("### Preferences") < block.index("### Facts") < block.index("### Pointers")
    assert "true when kept" not in block.split("### Facts")[0]
    assert block.count("the files win.") == 1 and block.endswith("the files win.\n" + REPLACE_WARNING)
    remember(project, [item("Chinese", "preference", "all"), item("Python", "user", "all")])
    assert user_memory_block().index("### User") < user_memory_block().index("### Preferences")
    assert "the files win" not in user_memory_block()


def test_trimming_drops_old_facts_and_pointers_before_profiles(project):
    protected = [item("profile " + "u" * 180, "user"), item("preference " + "p" * 180, "preference")]
    add_memory(project, protected + [item(f"old {n} " + "f" * 200, ("fact", "pointer")[n % 2]) for n in range(30)])
    block = memory_block(project)
    assert len(block) <= MAX_MEMORY_CHARS and "profile" in block and "preference" in block
    assert "old 0 " not in block and "old 1 " not in block and "old 29 " in block
    add_memory(project, [item(f"new preference {n} " + "p" * 200, "preference") for n in range(30)])
    block = memory_block(project)
    assert "old 29 " not in block and "- profile " not in block and "new preference 29 " in block


@pytest.mark.parametrize("mode", ["code", "research", "write"])
def test_direct_items_and_proposals_share_limit_and_next_task_reads_them(llm, registry, project, store, mode):
    batches = [
        [item("pytest -x first", "preference"), item("Python developer", "user", "project"), item("API convention")],
        [item("Chinese everywhere", "preference", "all"), item("test command", "pointer", "all")],
    ]
    expected = [item("pytest -x first", "preference"), item("Python developer", "user", "all"),
                item("Chinese everywhere", "preference", "all")]
    for memories in batches:
        llm.add_tool_calls([("finish", {"success": True, "summary": "done", "remember": memories})])
        chat = ChatSession(registry, project, store=store, isolate=False, mode=mode)
        result = chat.run("small change")
        events = store.events(chat.task_id)
        assert next(event for event in events if event["type"] == "remembered")["items"]
        assert all(entry["type"] in ("fact", "pointer") for entry in result.remember)
        assert next(event for event in events if event["type"] == "finish")["remember"] == result.remember
    assert read_memory(project) == [expected[0]]
    assert read_user_memory() == expected[1:]
    llm.add_tool_calls([("finish", {"success": True, "summary": "next"})])
    ChatSession(registry, project, store=store, isolate=False, mode=mode).run("next")
    text = first_user_text(llm.requests[-1])
    assert text.index("## User memory") < text.index("## Project memory") < text.index("# Task")
    assert "Python developer" in text and "Chinese everywhere" in text and "pytest -x first" in text
    assert "API convention" not in text and "test command" not in text
    assert "pytest -x first" not in first_user_text(llm.requests[0])
    assert llm.requests[0]["messages"][0] == llm.requests[-1]["messages"][0]


def test_duplicates_emit_nothing_and_user_scope_is_shared_across_projects(llm, registry, project, store, tmp_path):
    direct = item("  Reply IN Chinese ", "preference", "all")
    for index in range(2):
        llm.add_tool_calls([("finish", {"success": True, "summary": "done", "remember": [direct]})])
        chat = ChatSession(registry, project, store=store, isolate=False)
        chat.run("one")
        assert len([event for event in store.events(chat.task_id) if event["type"] == "remembered"]) == (1 if index == 0 else 0)
    second = tmp_path / "another-project"
    second.mkdir()
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])
    ChatSession(registry, second, store=store, isolate=False).run("two")
    assert "Reply IN Chinese" in first_user_text(llm.requests[-1])
    assert not memory_path(project).exists() and len(read_user_memory()) == 1


def test_four_model_items_are_capped_at_three_and_unfinished_tasks_write_nothing(llm, registry, project, store):
    memories = [item("project rule", "preference"), item("profile", "user", "all"),
                item("fact"), item("fourth pointer", "pointer")]
    llm.add_tool_calls([("finish", {"success": True, "summary": "done", "remember": memories})])
    chat = ChatSession(registry, project, store=store, isolate=False)
    result = chat.run("inspect")
    assert result.memories == memories[:2] and result.remember == memories[2:3]
    assert len(read_memory(project)) + len(read_user_memory()) + len(result.remember) == 3
    assert "fourth pointer" not in str(store.events(chat.task_id))
    llm.add_tool_calls([("Glob", {"pattern": "*"})])
    llm.add_text("## Next\nContinue inspecting, without changing files.\n## Decisions\nKeep all files.\n## Do not retry\nNo failures.")
    stopped = ChatSession(registry, project, store=store, isolate=False, max_steps=1, step_extension="off")
    assert stopped.run("inspect more").reason == "max_steps"
    assert not any(event["type"] == "remembered" for event in store.events(stopped.task_id))


def test_handoff_reuses_both_files_snapshot(llm, registry, project, store):
    add_memory(project, [item("original project")])
    remember(project, [item("original user", "user", "all")])
    registry.models["test"].context_length = 1000
    llm.add_tool_calls([("Glob", {"pattern": "*"})], prompt_tokens=100)
    llm.add_tool_calls([("Glob", {"pattern": "*.py"})], prompt_tokens=800)
    llm.add_text("## Next\nFinish inspecting the folder.\n## Decisions\nKeep existing files.\n## Do not retry\nNothing failed.")
    llm.add_tool_calls([("finish", {"success": True, "summary": "done"})])

    def change_on_handoff(event):
        if event["type"] == "handoff":
            add_memory(project, [item("later project")])
            remember(project, [item("later user", "user", "all")])

    result = ChatSession(registry, project, store=store, isolate=False, on_event=change_on_handoff).run("inspect")
    assert result.sessions == 2
    last = first_user_text(llm.requests[-1])
    assert "original project" in last and "original user" in last
    assert "later project" not in last and "later user" not in last


def test_chat_reads_only_user_memory_and_helpers_have_none(llm, registry, project, store):
    from familiar.config import chat_dir

    add_memory(project, [item("project secret")])
    remember(project, [item("user secret", "user", "all")])
    for options in ({"role": "subagent"}, {"mode": "reader"}):
        llm.add_tool_calls([("finish", {"success": True, "summary": "done", "remember": [item("do not write", "preference")]})])
        Agent(registry, project, **options).run("inspect")
        assert "remember" not in finish_schema(llm.requests[-1])["parameters"]["properties"]
        assert "user secret" not in first_user_text(llm.requests[-1])
    llm.add_text("Hello")
    ChatSession(registry, chat_dir(), store=store, isolate=False).run("hi")
    request = llm.requests[-1]
    assert "remember" not in finish_schema(request)["parameters"]["properties"]
    assert "user secret" in first_user_text(request) and "project secret" not in first_user_text(request)


def test_disabled_schema_opening_events_and_cli_are_legacy(llm, registry, project, store, monkeypatch):
    from familiar.agent.prompts import FINISH_TOOL
    from familiar.memory import LEGACY_HEADER

    monkeypatch.setenv("FAMILIAR_RULES", "handoff-facts,plan-checks")
    add_memory(project, ["Old fact"])
    assert memory_path(project).read_text(encoding="utf-8") == LEGACY_HEADER + "- Old fact\n"
    old_block = ("## Project memory (facts the user kept from earlier tasks in this folder)\n- Old fact\n"
                 "They were true when kept; if the files say otherwise now, the files win.")
    assert memory_block(project) == old_block
    response = ("finish", {"success": True, "summary": "done", "remember": ["new fact", "new fact"]})
    llm.add_tool_calls([response])
    first = ChatSession(registry, project, store=store, isolate=False)
    result = first.run("same task")
    original = llm.requests[-1]
    user_memory_path().parent.mkdir(parents=True, exist_ok=True)
    user_memory_path().write_text("- [user] Do not inject me\n", encoding="utf-8")
    llm.add_tool_calls([response])
    ChatSession(registry, project, store=store, isolate=False).run("same task")
    assert original == llm.requests[-1]
    assert first_user_text(original).startswith(old_block + "\n\n")
    assert result.remember == ["new fact"] and read_memory(project) == ["Old fact"]
    assert not any(event["type"] == "remembered" for event in store.events(first.task_id))
    schema = finish_schema(original)
    assert schema["parameters"]["properties"] == {
        **FINISH_TOOL["function"]["parameters"]["properties"],
        "remember": {"type": "array", "items": {"type": "string"}, "description": (
            "Optional and usually empty: at most 3 short facts about this project that a later task "
            "would otherwise have to find out again -- a convention, a decision the user made, where "
            "something lives, a command that works, what notes/ already covers. Not what you did in "
            "this task, and nothing the next change could make wrong. The user decides whether to "
            "keep each one.")}}


def test_api_undo_edit_and_keep_are_scoped_and_preserve_events(project, store):
    chat = store.new_chat(project, "memory")
    task = store.add_task(chat, "task", "test", project)
    project_item = item("pytest -x", "preference")
    global_item = item("Python developer", "user", "all")
    remember(project, [project_item, global_item])
    event = {"type": "remembered", "items": [project_item, global_item]}
    store.record_event(task, event)
    auth = {"Authorization": "Bearer t0ken"}
    with TestClient(create_app("t0ken", store=store, static_dir=None)) as client:
        body = {"chat_id": chat, "task_id": task, "item": global_item, "text": "Python and SQL developer"}
        assert client.put("/api/memory", json=body).status_code == 401
        response = client.put("/api/memory", headers=auth, json=body)
        assert response.status_code == 200 and response.json()["changed"]
        assert read_user_memory() == [item("Python and SQL developer", "user", "all")]
        assert store.events(task)[0] == event
        assert store.events(task)[-1] == {"type": "memory_edited", "item": global_item, "text": body["text"]}
        assert client.request("DELETE", "/api/memory", headers=auth, json={"chat_id": chat, "item": project_item}).status_code == 200
        assert read_memory(project) == []
        kept = client.post("/api/memory", headers=auth, json={"chat_id": chat, "facts": [item("pytest", "pointer")]})
        assert kept.json()["items"] == [item("pytest", "pointer")]
        assert client.put("/api/memory", headers=auth, json={**body, "text": " "}).status_code == 400
        assert client.put("/api/memory", headers=auth, json={**body, "task_id": "missing"}).status_code == 404
        assert client.request("DELETE", "/api/memory", headers=auth, json={"chat_id": chat, "item": item("x")}).status_code == 400


def test_instruction_files_left_by_other_agents_are_all_read(project):
    assert format_instructions(root_instructions(project)) is None
    (project / "AGENTS.md").write_text("# Codex notes\nUse uv run pytest.\n", encoding="utf-8")
    assert format_instructions(root_instructions(project)) == ("AGENTS.md", "# Codex notes\nUse uv run pytest.")
    (project / "CLAUDE.md").write_text("See AGENTS.md for everything.\n", encoding="utf-8")
    assert format_instructions(root_instructions(project))[0] == "AGENTS.md"  # a file that only points to another adds nothing
    (project / "CLAUDE.md").write_text("# Claude notes\n" + "Never touch the migrations folder.\n" * 8, encoding="utf-8")
    names, text = format_instructions(root_instructions(project))
    assert names == "AGENTS.md, CLAUDE.md"
    assert "## From AGENTS.md" in text and "uv run pytest" in text and "migrations" in text
    (project / "CLAUDE.md").write_text((project / "AGENTS.md").read_text(encoding="utf-8"), encoding="utf-8")
    assert format_instructions(root_instructions(project))[0] == "AGENTS.md"  # a copy is read once
    assert 'source="AGENTS.md"' in build_system_prompt(project, None, None)


def test_instructions_are_cut_by_tokens_and_say_where_the_rest_is(project):
    # English well past the old 8,000 characters still fits 4,000 tokens whole.
    english = "\n".join(f"- Rule {n}: run the formatter before every commit." for n in range(250))
    (project / "AGENTS.md").write_text(english, encoding="utf-8")
    assert len(english) > 12_000 and format_instructions(root_instructions(project))[1] == english

    # Chinese costs about a token a character: the cut comes at a line, and says where to read on.
    chinese = "\n".join(f"第{n}条：提交之前先运行格式化工具，并检查所有的测试都能通过。" for n in range(400))
    (project / "AGENTS.md").write_text(chinese, encoding="utf-8")
    (project / "CLAUDE.md").write_text("# Claude notes\n" + "Never touch the migrations folder.\n" * 10, encoding="utf-8")
    names, text = format_instructions(root_instructions(project))
    shown = [line for line in text.splitlines() if line.startswith("第")]
    first_missing = len(shown) + 1
    assert names == "AGENTS.md, CLAUDE.md" and 100 < len(shown) < 400
    assert estimate_tokens(text) <= MAX_INSTRUCTION_TOKENS + 100
    assert f"AGENTS.md goes on from line {first_missing} (of 400)" in text
    assert "## From CLAUDE.md" in text and "migrations" in text
    assert text.rstrip().endswith("Read the rest when the task touches what it may cover.]")


def test_facts_and_pointers_are_saved_without_a_keep_by_default(llm, registry, project, tmp_path):
    """The user asked for it: no Keep click for every fact. Each saved one still has Undo under the task."""
    fresh = Store(tmp_path / "auto.db")  # memory_auto_keep never set: on
    try:
        memories = [item("pytest -x first", "preference"), item("the API lives in app/api.py"),
                    item("make test runs the suite", "pointer")]
        llm.add_tool_calls([("finish", {"success": True, "summary": "done", "remember": memories})])
        chat = ChatSession(registry, project, store=fresh, isolate=False)
        result = chat.run("small change")
        events = fresh.events(chat.task_id)
        assert result.remember == [] and "remember" not in next(e for e in events if e["type"] == "finish")
        saved = next(e for e in events if e["type"] == "remembered")["items"]
        assert [entry["type"] for entry in saved] == ["preference", "fact", "pointer"]
        assert {entry["text"] for entry in read_memory(project)} == {entry["text"] for entry in memories}

        auth = {"Authorization": "Bearer t0ken"}
        with TestClient(create_app("t0ken", store=fresh, static_dir=None)) as client:
            body = {"chat_id": chat.chat_id, "task_id": chat.task_id, "memory_index": 1, "item": memories[1]}
            assert client.request("DELETE", "/api/memory", headers=auth, json=body).json() == {"changed": True}
        assert "the API lives in app/api.py" not in {entry["text"] for entry in read_memory(project)}
    finally:
        fresh.close()


def test_scripts_still_wait_for_a_keep_when_facts_do_not():
    from familiar.memory import CHECK, VERIFIER, needs_keep

    assert not needs_keep(item("x"), True) and not needs_keep(item("x", "pointer"), True)
    assert needs_keep({**item("x"), "type": CHECK}, True) and needs_keep({**item("x"), "type": VERIFIER}, True)
    assert needs_keep(item("x")) and not needs_keep(item("x", "preference"))
