"""Workspace containment: /tmp & mktemp refusal, custom venv / conda-prefix discovery & pinning,
global-environment protection, and non-caching global_install approvals."""

import os
import sys
import tempfile
import threading
from pathlib import Path

import pytest
from rich.console import Console

from familiar.agent.automode import survey
from familiar.agent.checks import KeptFiles
from familiar.agent.delegation import _own_workspace
from familiar.agent.prompts import build_system_prompt, instruction_sources
from familiar.agent.rules import RunState, TaintedEgress
from familiar.agent.checks import CheckLog
from familiar.cli.console_input import ConsoleInput
from familiar.models.types import ToolCall
from familiar.server.runner import Approvals
from familiar.tools.base import ToolError
from familiar.tools.search import list_files, make_search_tools
from familiar.tools.shell import (
    GLOBAL_INSTALL,
    command_env,
    duplicate_venv_reason,
    global_install_reason,
    global_mutation_reason,
    guard_command,
    make_bash_tool,
    run_command,
    system_temp_reason,
)
from familiar.tools.workspace import (
    Workspace,
    find_venv,
    is_conda_env,
    is_usable_venv,
    is_venv_dir,
    list_venvs,
    venv_bin_dirs,
    venv_program_in,
)
from familiar.worktree import direct, git, manager


def _make_venv(directory: Path, name: str, *, platform: str | None = None) -> Path:
    """Create a minimal realistic Python virtualenv directory with pyvenv.cfg and python executable."""
    win = (sys.platform == "win32") if platform is None else (platform == "win32")
    venv = directory / name
    venv.mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.13.0\n", encoding="utf-8")
    bin_dir = venv / ("Scripts" if win else "bin")
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / ("python.exe" if win else "python")).write_bytes(b"stub")
    (bin_dir / ("pip.exe" if win else "pip")).write_bytes(b"stub")
    return venv


def _make_conda_env(directory: Path, name: str, *, platform: str | None = None) -> Path:
    """Create a minimal realistic in-project conda prefix environment."""
    win = (sys.platform == "win32") if platform is None else (platform == "win32")
    env_dir = directory / name
    (env_dir / "conda-meta").mkdir(parents=True, exist_ok=True)
    if win:
        (env_dir / "python.exe").write_bytes(b"stub")
        (env_dir / "Library" / "bin").mkdir(parents=True, exist_ok=True)
        (env_dir / "Scripts").mkdir(parents=True, exist_ok=True)
        (env_dir / "Scripts" / "pip.exe").write_bytes(b"stub")
    else:
        (env_dir / "bin").mkdir(parents=True, exist_ok=True)
        (env_dir / "bin" / "python").write_bytes(b"stub")
        (env_dir / "bin" / "pip").write_bytes(b"stub")
    return env_dir


# ----- 1. /tmp & mktemp refusal -----------------------------------------------------


@pytest.mark.parametrize("command", [
    "cd /tmp",
    "cd /tmp 2>/dev/null; curl -s -o /tmp/three170.js https://example.invalid/three.js",
    "cat /tmp/three170.js",
    "curl -s -o /tmp/a.js https://example.invalid/a.js",
    'cat "$TEMP/foo.txt"',
    "cat $TMPDIR/foo.txt",
    "cd $TMP",
    "printf hi > %TEMP%/foo.txt",
    "mktemp",
    "mktemp -d",
    "d=$(mktemp -d) && echo \"$d\"",
    "mktemp -t scratch.XXXXXX",
    "mktemp --tmpdir",
    "mktemp -d -p /tmp",
])
def test_system_temp_and_mktemp_are_hard_refused_without_asking_approver(project, command):
    asked = []
    ws = Workspace(project)
    with pytest.raises(ToolError) as refused:
        guard_command(command, ws, lambda c, r, kind="command": asked.append((c, r, kind)) or True)
    msg = str(refused.value)
    assert "leaves the working directory" in msg
    assert "./tmp/" in msg
    assert "auto-clean" not in msg.lower() and "automatically cleaned" not in msg.lower()
    assert asked == []  # never even asks, including under --yes


def test_explicit_os_tempdir_path_is_refused_but_sibling_of_temp_workspace_still_asks(project, tmp_path):
    ws = Workspace(project)
    # Explicit path directly under system temp (not a sibling inside tmp_path) is refused as system temp.
    temp_root = Path(tempfile.gettempdir()).resolve()
    direct_temp_file = str(temp_root / "familiar_unrelated_three170.js").replace("\\", "/")
    asked = []
    with pytest.raises(ToolError, match=r"\./tmp/"):
        guard_command(f"cat {direct_temp_file}", ws, lambda c, r, kind="command": asked.append(r) or True)
    assert asked == []

    # Relative escape to tmp_path/outside (sibling of pytest project) still goes through normal outside_path approval.
    asked_sibling = []
    with pytest.raises(ToolError, match="did not approve"):
        guard_command("cat ../outside", ws, lambda c, r: asked_sibling.append(r) or False)
    assert len(asked_sibling) == 1 and "triggering command fragment:" in asked_sibling[0]


def test_in_workspace_tmp_and_mktemp_with_workspace_dir_are_allowed(project):
    ws = Workspace(project)
    for cmd in [
        "mkdir -p ./tmp && printf ok > ./tmp/three.js && cat ./tmp/three.js",
        "mkdir -p ./tmp && d=$(mktemp -d -p ./tmp) && test -d \"$d\"",
        "mkdir -p ./tmp && f=$(mktemp ./tmp/item.XXXXXX) && test -f \"$f\"",
        "mkdir -p ./tmp && mktemp --tmpdir=./tmp item.XXXXXX",
        "TMPDIR=./tmp echo ok",
        "echo $TEMP",
        "grep '$TEMP' a.py",
        "cat <<'EOF'\ncd /tmp\nmktemp -d\nEOF",
    ]:
        assert system_temp_reason(cmd, ws) is None, cmd
        guard_command(cmd, ws, None)
    # Execute a real in-workspace ./tmp and mktemp -p ./tmp command via Bash.
    out = make_bash_tool(ws).call({"command": "mkdir -p ./tmp && d=$(mktemp -d -p ./tmp) && test -d \"$d\" && echo OK"})
    assert "OK" in out and "[exit code 0]" in out


# ----- 2. Custom venv & in-project conda-meta/ discovery, pinning & exclusions ------


def test_custom_venv_is_discovered_pinned_and_refuses_duplicate_creation(project, monkeypatch):
    monkeypatch.delenv("FAMILIAR_VENV", raising=False)
    monkeypatch.delenv("LOCALAGENT_VENV", raising=False)
    custom = _make_venv(project, ".venv_project1")
    ws = Workspace(project)
    assert ws.venv() == custom
    assert ws.has_existing_venv()
    env = command_env(ws)
    assert env["VIRTUAL_ENV"] == str(custom)
    assert env["PATH"].split(os.pathsep)[0] == str(venv_bin_dirs(custom)[0])
    assert env["PIP_REQUIRE_VIRTUALENV"] == "1"
    assert env["PIP_USER"] == "0"
    assert env["UV_SYSTEM_PYTHON"] == "false"

    prompt = build_system_prompt(project, venv=ws.venv(), venv_candidates=ws.venv_candidates())
    assert ".venv_project1" in prompt
    assert "python -m venv .venv" not in prompt

    # Pinning: creating `.venv` on disk mid-task must NOT hijack PATH away from `.venv_project1`.
    _make_venv(project, ".venv")
    assert ws.venv() == custom
    assert _own_workspace(ws).venv() == custom

    # Guard refuses creating another project-root venv, while allowing throwaway ./tmp/ test venvs.
    for blocked in ("python -m venv .venv", "python3 -m venv myenv", "virtualenv venv2", "uv venv", "uv venv .venv2"):
        assert duplicate_venv_reason(blocked, ws) is not None, blocked
        with pytest.raises(ToolError, match=r"\.venv_project1"):
            guard_command(blocked, ws, lambda *a, **kw: True)
    for allowed in ("python -m venv ./tmp/test_venv", "uv venv ./tmp/scratch_env", "python -m venv --help"):
        assert duplicate_venv_reason(allowed, ws) is None, allowed
        guard_command(allowed, ws, None)


def test_multiple_custom_venvs_are_not_guessed_and_support_familiar_venv_override(project, monkeypatch):
    monkeypatch.delenv("FAMILIAR_VENV", raising=False)
    monkeypatch.delenv("LOCALAGENT_VENV", raising=False)
    v1 = _make_venv(project, ".venv_py311")
    v2 = _make_venv(project, ".venv_py312")
    ws = Workspace(project)
    assert ws.venv() is None
    assert ws.has_existing_venv()
    assert {p.name for p in ws.venv_candidates()} == {".venv_py311", ".venv_py312"}

    prompt = build_system_prompt(project, venv=ws.venv(), venv_candidates=ws.venv_candidates())
    assert ".venv_py311" in prompt and ".venv_py312" in prompt
    assert "do not create" in prompt.lower() or "never install packages globally or create a new .venv" in prompt.lower()

    # Creating `.venv` mid-task must not let it silently take over when multiple envs already existed.
    _make_venv(project, ".venv")
    assert ws.venv() is None
    assert duplicate_venv_reason("python -m venv .venv", ws) is not None

    # Explicit FAMILIAR_VENV selects and pins the chosen one.
    monkeypatch.setenv("FAMILIAR_VENV", ".venv_py312")
    ws_override = Workspace(project)
    assert ws_override.venv() == v2.resolve()
    assert v1 != v2


def test_empty_project_allows_creating_venv_and_pins_it_once_created(project, monkeypatch):
    monkeypatch.delenv("FAMILIAR_VENV", raising=False)
    monkeypatch.delenv("LOCALAGENT_VENV", raising=False)
    ws = Workspace(project)
    assert ws.venv() is None and not ws.has_existing_venv()
    assert duplicate_venv_reason("python -m venv .venv", ws) is None
    guard_command("python -m venv .venv", ws, None)

    created = _make_venv(project, ".venv")
    assert ws.venv() == created
    assert ws.has_existing_venv()
    # Once pinned, a second creation is refused.
    assert duplicate_venv_reason("python -m venv .venv2", ws) is not None


def test_custom_venv_in_main_checkout_is_used_from_worktree(tmp_path, monkeypatch):
    monkeypatch.delenv("FAMILIAR_VENV", raising=False)
    monkeypatch.delenv("LOCALAGENT_VENV", raising=False)
    main = tmp_path / "repo"
    worktree = main / ".la-worktrees" / "chat1"
    worktree.mkdir(parents=True)
    custom = _make_venv(main, "venv_project1")
    ws = Workspace(worktree, venv_roots=[main])
    assert ws.venv() == custom
    assert command_env(ws)["VIRTUAL_ENV"] == str(custom)


def test_in_project_conda_env_windows_and_posix_layouts_and_command_env(tmp_path, monkeypatch):
    monkeypatch.delenv("FAMILIAR_VENV", raising=False)
    monkeypatch.delenv("LOCALAGENT_VENV", raising=False)
    monkeypatch.setenv("PIP_REQUIRE_VIRTUALENV", "1")  # host setting must be cleared for conda-prefix

    win_proj = tmp_path / "win_proj"
    win_proj.mkdir()
    win_conda = _make_conda_env(win_proj, "conda_env", platform="win32")
    assert is_conda_env(win_conda) and is_venv_dir(win_conda)
    assert is_usable_venv(win_conda, platform="win32")
    assert venv_bin_dirs(win_conda, platform="win32") == [win_conda, win_conda / "Library" / "bin", win_conda / "Scripts"]
    assert venv_program_in(win_conda, "python", platform="win32") == win_conda / "python.exe"
    assert venv_program_in(win_conda, "pip", platform="win32") == win_conda / "Scripts" / "pip.exe"
    assert find_venv([win_proj], platform="win32") == win_conda

    posix_proj = tmp_path / "posix_proj"
    posix_proj.mkdir()
    posix_conda = _make_conda_env(posix_proj, "conda_env", platform="linux")
    assert is_conda_env(posix_conda) and is_usable_venv(posix_conda, platform="linux")
    assert venv_bin_dirs(posix_conda, platform="linux") == [posix_conda / "bin"]
    assert venv_program_in(posix_conda, "python", platform="linux") == posix_conda / "bin" / "python"
    assert find_venv([posix_proj], platform="linux") == posix_conda

    # Native layout test with Workspace & command_env.
    native_proj = tmp_path / "native_proj"
    native_proj.mkdir()
    native_conda = _make_conda_env(native_proj, "conda_env")
    ws = Workspace(native_proj)
    assert ws.venv() == native_conda
    env = command_env(ws)
    expected_dirs = [str(d) for d in venv_bin_dirs(native_conda)]
    assert env["PATH"].split(os.pathsep)[:len(expected_dirs)] == expected_dirs
    assert env["CONDA_PREFIX"] == str(native_conda)
    assert "VIRTUAL_ENV" not in env
    assert "PIP_REQUIRE_VIRTUALENV" not in env
    assert env["PIP_USER"] == "0" and env["UV_SYSTEM_PYTHON"] == "false"
    prompt = build_system_prompt(native_proj, venv=ws.venv(), venv_candidates=ws.venv_candidates())
    assert "conda environment (conda_env)" in prompt


def test_unignored_custom_venv_and_conda_env_are_excluded_everywhere(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    git.git("init", "--quiet", cwd=repo)
    git.git("add", "app.py", cwd=repo)
    git.git(*git.identity_args(repo), "commit", "--quiet", "--no-verify", "-m", "init", cwd=repo)

    custom = _make_venv(repo, ".venv_project1")
    (custom / "lib_secret.py").write_text("TOKEN = 'inside_venv'\n", encoding="utf-8")
    (custom / "AGENTS.md").write_text("Do not load this rule file.\n", encoding="utf-8")
    conda = _make_conda_env(repo, "conda_local")
    (conda / "pkg_file.py").write_text("TOKEN = 'inside_conda'\n", encoding="utf-8")

    # Search tools (git repo without .gitignore) & list_files skip both custom envs.
    ws = Workspace(repo)
    listed = {p.relative_to(repo).as_posix() for p in list_files(repo, ws)}
    assert "app.py" in listed
    assert not any(p.startswith((".venv_project1/", "conda_local/")) for p in listed)
    grep = next(t for t in make_search_tools(ws) if t.name == "Grep")
    assert "No matches" in grep.call({"pattern": "inside_venv"})
    assert "No matches" in grep.call({"pattern": "inside_conda"})

    # Scoped instructions never load AGENTS.md from inside a custom venv.
    assert instruction_sources(custom, repo) == []

    # Automode survey skips custom non-dot conda/venv directories.
    found = survey(repo)
    assert found.sources == 1  # only app.py, not conda_local/pkg_file.py

    # KeptFiles skips custom venvs when recording files.
    with KeptFiles(repo) as kept:
        assert "app.py" in kept._before
        assert not any(k.startswith((".venv_project1/", "conda_local/")) for k in kept._before)

    # Worktree prepare/copy_uncommitted & commit_changes exclude unignored custom envs.
    wt = manager.prepare(repo, "chat-custom-venv").worktree
    assert wt is not None
    assert not (wt.path / ".venv_project1").exists()
    assert not (wt.path / "conda_local").exists()
    _make_venv(wt.path, ".venv_inside_wt")
    (wt.path / "new.py").write_text("y = 2\n", encoding="utf-8")
    committed = manager.commit_changes(wt, lambda diff: "add new.py")
    assert committed is not None
    tracked = git.out("ls-tree", "-r", "--name-only", "HEAD", cwd=wt.path).splitlines()
    assert "new.py" in tracked and not any(".venv_inside_wt" in f for f in tracked)
    assert manager.local_only(wt.path) == []
    manager.discard(wt)

    # Direct snapshot also excludes unignored custom envs.
    snap = direct.take(repo)
    snap_files = git.out(f"--git-dir={snap.git_dir}", "ls-tree", "-r", "--name-only", snap.tree, cwd=repo).splitlines()
    assert "app.py" in snap_files
    assert not any(f.startswith((".venv_project1/", "conda_local/")) for f in snap_files)


# ----- 3. Global environment protection & non-caching global_install approvals ------


def test_pip_require_virtualenv_blocks_base_python_and_allows_project_venv(project, monkeypatch):
    monkeypatch.delenv("FAMILIAR_VENV", raising=False)
    monkeypatch.delenv("LOCALAGENT_VENV", raising=False)
    ws_empty = Workspace(project)
    base_py = Path(sys.base_prefix) / ("python.exe" if sys.platform == "win32" else "bin/python3")
    if not base_py.is_file():
        base_py = Path(sys.base_prefix) / "bin" / "python"
    if base_py.is_file() and Path(sys.prefix).resolve() != Path(sys.base_prefix).resolve():
        out, code, _ = run_command(f'"{base_py.as_posix()}" -m pip install --dry-run pip', ws_empty, timeout=30)
        assert code != 0 and "virtualenv" in out.lower()

    # Inside a real virtualenv (Familiar's own test interpreter), PIP_REQUIRE_VIRTUALENV=1 still lets pip run.
    if Path(sys.prefix).resolve() != Path(sys.base_prefix).resolve():
        env = command_env(ws_empty)
        env.pop("VIRTUAL_ENV", None)
        assert env["PIP_REQUIRE_VIRTUALENV"] == "1"
        import subprocess
        from familiar.procutil import quiet
        res = subprocess.run([sys.executable, "-m", "pip", "check"], env=env, capture_output=True, text=True, **quiet())
        assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("command,expected_hint", [
    ("npm install -g typescript", "--prefix ./tmp/tools"),
    ("npm i --global serve", "npx"),
    ("npm -g install eslint", "npm install"),
    ("pnpm add -g vitest", "pnpm install"),
    ("yarn global add vite", "yarn add"),
    ("npm config set --global registry https://example.invalid", ".npmrc"),
    ("pip install --user requests", "virtualenv"),
    ("python -m pip install --break-system-packages requests", "virtualenv"),
    ("uv pip install --system requests", "virtualenv"),
    ("pip config --global set global.timeout 60", "pip configuration"),
    ("git config --global user.name Bob", "--local"),
    ("git config --system core.autocrlf false", "--local"),
    ("git config --global --unset user.name", "--local"),
    ("setx MY_GLOBAL_VAR 1", "VAR=value"),
])
def test_global_mutations_with_local_alternatives_are_hard_refused(project, command, expected_hint):
    asked = []
    ws = Workspace(project)
    assert global_mutation_reason(command) is not None
    with pytest.raises(ToolError) as refused:
        guard_command(command, ws, lambda c, r, kind="command": asked.append(kind) or True)
    assert expected_hint in str(refused.value)
    assert asked == []


@pytest.mark.parametrize("command", [
    "npm ls -g --depth=0",
    "npm install",
    "npm install --prefix ./tmp/tools esbuild",
    "npx vitest --version",
    "git config --global --get user.name",
    "git config --global --list",
    "git config --global user.name",
    "git config --local user.name Alice",
    "pip install requests",
    "pip install --help",
    "conda create -p ./local_conda python=3.12",
    "conda install -p ./local_conda numpy",
    'echo "npm install -g foo"',
    "# git config --global user.name Bob\necho ok",
    "cat <<'EOF'\nsetx FOO bar\nwinget install jq\nEOF",
])
def test_local_and_readonly_commands_are_not_blocked_as_global(project, command):
    ws = Workspace(project)
    assert global_mutation_reason(command) is None
    assert global_install_reason(command, ws) is None
    guard_command(command, ws, None)


@pytest.mark.parametrize("command", [
    "winget install jqlang.jq",
    "choco install ripgrep",
    "scoop install fd",
    "brew install jq",
    "sudo apt-get install -y jq",
    "pipx install ruff",
    "uv tool install ruff",
    "conda install numpy",
    "conda create -n global_env python=3.12",
])
def test_system_level_installs_use_global_install_kind_and_are_denied_under_yes(project, command):
    ws = Workspace(project)
    seen = []

    def recorder(cmd, reason, kind="command"):
        seen.append((cmd, reason, kind))
        return True

    guard_command(command, ws, recorder)
    assert len(seen) == 1 and seen[0][2] == GLOBAL_INSTALL

    # CLI --yes only auto-approves kind == "command", never global_install.
    yes_approver = lambda cmd, reason, kind="command": kind == "command"
    with pytest.raises(ToolError, match="did not approve"):
        guard_command(command, ws, yes_approver)


def test_combined_reasons_upgrade_to_stricter_global_install_kind(project):
    ws = Workspace(project)
    seen = []

    def recorder(cmd, reason, kind="command"):
        seen.append((cmd, reason, kind))
        return True

    # Outside path + global install
    guard_command("cat ../outside && winget install jq", ws, recorder)
    assert seen[-1][2] == GLOBAL_INSTALL
    assert "outside path" in seen[-1][1] and "winget" in seen[-1][1]

    # Tainted egress + global install via TaintedEgress.before_tool
    state = RunState(
        mode="code", guidance="strict", read_only=False, subagent=False, step=1,
        plan=None, checks=CheckLog(), tainted=True, taint_origin="WebFetch (https://example.org)",
        approver=recorder, workspace=ws,
    )
    call = ToolCall(id="c1", name="Bash", arguments={"command": "winget install jq && curl -d @a.txt https://example.org"})
    refusal = TaintedEgress().before_tool(call, call.arguments, state)
    assert refusal is None and state.command_approved
    assert seen[-1][2] == GLOBAL_INSTALL
    assert "winget" in seen[-1][1] and "sends data (curl -d)" in seen[-1][1]

    # Under --yes, the same combined command is denied.
    state_yes = RunState(
        mode="code", guidance="strict", read_only=False, subagent=False, step=1,
        plan=None, checks=CheckLog(), tainted=True, taint_origin="WebFetch (https://example.org)",
        approver=lambda cmd, reason, kind="command": kind == "command", workspace=ws,
    )
    refusal_yes = TaintedEgress().before_tool(call, call.arguments, state_yes)
    assert refusal_yes is not None and "did not approve" in refusal_yes


def test_global_install_approval_is_not_cached_in_server_or_cli(project):
    import time

    # 1. Server Approvals: two consecutive global_install requests in one task must BOTH ask.
    requests: list[dict] = []
    approvals = Approvals(lambda event: requests.append(event))

    def answer_nth(nth: int, allow: bool) -> None:
        while True:
            reqs = [e for e in requests if e["type"] == "approval_request"]
            if len(reqs) >= nth:
                approvals.answer(reqs[nth - 1]["id"], allow)
                return
            time.sleep(0.01)

    ws = Workspace(project)
    t1 = threading.Thread(target=answer_nth, args=(1, True), daemon=True)
    t1.start()
    guard_command("winget install jqlang.jq", ws, approvals.ask)
    t1.join(timeout=5)

    t2 = threading.Thread(target=answer_nth, args=(2, False), daemon=True)
    t2.start()
    with pytest.raises(ToolError, match="did not approve"):
        guard_command("choco install fd", ws, approvals.ask)
    t2.join(timeout=5)

    req_events = [e for e in requests if e["type"] == "approval_request"]
    assert len(req_events) == 2
    assert all(e["kind"] == GLOBAL_INSTALL for e in req_events)

    # 2. CLI ConsoleInput: two consecutive global_install requests must BOTH prompt (not cached).
    from io import StringIO

    buf = StringIO()
    cli_in = ConsoleInput(Console(file=buf, width=120), lambda msg: None)

    def feed(answer: str) -> None:
        while cli_in._answers is None:
            time.sleep(0.01)
        cli_in._answers.put(answer)

    f1 = threading.Thread(target=feed, args=("y",), daemon=True)
    f1.start()
    assert cli_in.confirm("winget install jq", "installs system software (winget)", kind=GLOBAL_INSTALL) is True
    f1.join(timeout=5)

    f2 = threading.Thread(target=feed, args=("n",), daemon=True)
    f2.start()
    assert cli_in.confirm("choco install fd", "installs system software (choco)", kind=GLOBAL_INSTALL) is False
    f2.join(timeout=5)
    printed = buf.getvalue()
    assert "winget install jq" in printed and "choco install fd" in printed
