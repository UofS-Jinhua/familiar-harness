"""What a user of the program from before it was renamed (LocalAgent -> Familiar) keeps."""

import sqlite3

from familiar import config
from familiar.memory import add_memory, clean_proposals, memory_path, read_memory
from familiar.skills import project_skills_dir
from familiar.store import Store


def test_the_old_environment_variables_still_count(monkeypatch):
    monkeypatch.delenv("FAMILIAR_BROWSER", raising=False)
    monkeypatch.setenv("LOCALAGENT_BROWSER", "off")
    assert config.env("FAMILIAR_BROWSER") == "off"
    monkeypatch.setenv("FAMILIAR_BROWSER", "edge")  # the new name wins
    assert config.env("FAMILIAR_BROWSER") == "edge"


def test_the_old_database_moves_over_with_its_history(tmp_path, monkeypatch):
    monkeypatch.setenv("FAMILIAR_HOME", str(tmp_path))
    old = sqlite3.connect(tmp_path / "localagent.db")
    old.execute("CREATE TABLE kept (x)")
    old.execute("INSERT INTO kept VALUES (1)")
    old.commit()
    old.close()

    store = Store()
    try:
        assert store.path == tmp_path / "familiar.db" and not (tmp_path / "localagent.db").exists()
        assert store._db.execute("SELECT x FROM kept").fetchone()[0] == 1
    finally:
        store.close()


def test_a_projects_old_memory_and_skills_folder_is_still_used(tmp_path):
    (tmp_path / ".localagent" / "skills").mkdir(parents=True)
    (tmp_path / ".localagent" / "memory.md").write_text("- tests run with make check\n", encoding="utf-8")

    assert read_memory(tmp_path) == clean_proposals(["tests run with make check"])
    add_memory(tmp_path, clean_proposals(["the docs are in Chinese"]))  # added where the other facts are
    assert memory_path(tmp_path) == tmp_path / ".localagent" / "memory.md"
    assert read_memory(tmp_path) == clean_proposals(["tests run with make check", "the docs are in Chinese"])
    assert project_skills_dir(tmp_path) == tmp_path / ".localagent" / "skills"

    fresh = tmp_path / "new-project"
    fresh.mkdir()
    assert memory_path(fresh) == fresh / ".familiar" / "memory.md"
    assert project_skills_dir(fresh) == fresh / ".familiar" / "skills"
