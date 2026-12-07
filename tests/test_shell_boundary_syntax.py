"""Real Bash parsing/execution of frontend scaffolding and approval regressions."""

import json
import subprocess
import sys

import pytest

from familiar.procutil import quiet
from familiar.tools.base import ToolError
from familiar.tools.shell import find_bash, guard_command, make_bash_tool, null_redirects, risk_of
from familiar.tools.workspace import Workspace


@pytest.mark.parametrize("marker", ["'EOF'", '"EOF"', "EOF", "E'O'F", "\\EOF"])
def test_frontend_heredocs_are_data_and_files_are_exact(project, marker):
    package = '{"type":"module","dependencies":{"three":"*"},"scripts":{"dev":"vite"}}\n'
    config = ("import { defineConfig } from 'vite';\n"
              "// Fixed dev port; /src/main.js and ../example are code, not shell paths.\n"
              "export default defineConfig({server:{port:5173,strictPort:true}});\n")
    python = "# /outside/path\nprint(9 // 2)\nprint('git push; rm -rf src; 2>nul')\n"
    command = (f"mkdir -p src && cat > package.json <<{marker}\n{package}EOF\n"
               f"cat > vite.config.js <<{marker}\n{config}EOF\n"
               f"cat > check.py <<{marker}\n{python}EOF\n")
    assert null_redirects(command) == command
    out = make_bash_tool(Workspace(project)).call({"command": command})
    assert "exit code 0" in out
    for name, expected in [("package.json", package), ("vite.config.js", config), ("check.py", python)]:
        assert (project / name).read_text(encoding="utf-8") == expected
    assert json.loads((project / "package.json").read_text())["dependencies"]["three"] == "*"
    run = subprocess.run([sys.executable, str(project / "check.py")], capture_output=True,
                         encoding="utf-8", check=True, **quiet())
    assert run.stdout.startswith("4\n")


@pytest.mark.parametrize("command,expected", [
    ("cat <<'ONE' > one.txt <<-TWO\n// first\nONE\n\t// second\n\tTWO\nprintf done", "done"),
    ("printf '%s\\n' 'import x; // /src/main.js'", "// /src/main.js"),
    ('printf "%s\\n" "// C:/outside/path; ../text"', "../text"),
    ("printf ok # > ../outside; cd ..; git push\n", "ok"),
    ("printf '%s\\n' https://example.invalid/a ftp://example.invalid/a s3://bucket/key", "s3://bucket/key"),
    ("printf '%s\\n' //", "//"),
    ("printf ok >nul # printf bad >nul\n", "exit code 0"),
    ("printf ok \\\n > local.txt; cat local.txt", "ok"),
])
def test_shell_text_comments_urls_and_multiple_heredocs(project, command, expected):
    assert expected in make_bash_tool(Workspace(project)).call({"command": command})


@pytest.mark.parametrize("command", [
    "npm create vite@latest",
    "curl https://example.invalid/template.js",
    "curl ftp://example.invalid/template.js",
    "curl s3://bucket/template.js",
    "node -e \"// /src/main.js; ../example\nconsole.log('ok')\"",
    "node -e 'console.log(9 / 3); // C:/example/file'",
])
def test_real_shell_syntax_for_package_managers_urls_and_inline_code(project, command):
    # Parse the actual command with Bash, offline, without downloading packages/URLs.
    parsed = subprocess.run([find_bash(), "-n"], input=command, capture_output=True,
                            encoding="utf-8", **quiet())
    assert parsed.returncode == 0, parsed.stderr
    guard_command(command, Workspace(project), None)


@pytest.mark.parametrize("command", [
    "cd ..", "pushd ..", "printf bad > ../outside", "printf bad>>../outside",
    'printf bad > "../outside file"', "cat ~/.ssh/id_rsa", 'cat "../outside file"',
    "cat <../outside", "rm -rf /c/outside", "cat --input=../outside", "cat //server/share/file",
    "bash -c 'printf bad > ../outside'", 'powershell -Command "Remove-Item \'../outside\'"',
    'printf "%s" "$(cat ../outside)"', "printf '%s' `cat ../outside`",
    "cat <<EOF > local.txt\n$(cat ../outside)\nEOF\n",
    "cat <<EOF > local.txt\n'$(cat ../outside)'\nEOF\n",
    "cat <<'EOF' > ../outside\n// data\nEOF\n",
    "cat <<'EOF' > local.txt\n// data\nEOF\nprintf bad > ../outside",
    "cat <<'EOF' > local.txt\n// data\nEOF\ncd ..",
    # In bash a no-break space, \v or \f is part of a word: `ok<nbsp>#x` is no comment, and the line goes on
    # (found in review). In a PowerShell string it separates words, so the path is still an operand.
    "printf ok #x; printf bad > ../outside", "printf ok\v#x; printf bad > ../outside",
    "printf ok\f#x; printf bad > ../outside",
    "powershell -Command \"Remove-Item '../outside'\"",
])
def test_literal_escapes_still_require_approval_before_execution(project, tmp_path, command):
    outside = tmp_path / "outside"
    outside.write_text("original", encoding="utf-8")
    seen = []
    with pytest.raises(ToolError, match="did not approve"):
        make_bash_tool(Workspace(project), lambda c, r: seen.append((c, r)) or False).call({"command": command})
    assert seen[0][0] == command
    assert "triggering command fragment:" in seen[0][1]
    assert outside.read_text(encoding="utf-8") == "original"
    assert not (project / "local.txt").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drive paths")
@pytest.mark.parametrize("target", [r"C:\outside", "C:/outside", "C://outside", r'"C:\outside file"'])
def test_windows_redirects_remain_blocked(project, target):
    with pytest.raises(ToolError, match="did not approve"):
        make_bash_tool(Workspace(project)).call({"command": f"printf bad > {target}"})


def test_cd_tracking_ignores_data_and_keeps_real_quoted_targets(project):
    (project / "sub dir").mkdir()
    command = "cd 'sub dir' && printf ok > ../inside.txt # cd /outside\n"
    assert "exit code 0" in make_bash_tool(Workspace(project)).call({"command": command})
    assert (project / "inside.txt").read_text() == "ok"


def test_quoted_heredoc_substitutions_are_literal(project):
    command = "cat <<'EOF' > local.txt\n$(cat ../outside)\nEOF\n"
    assert "exit code 0" in make_bash_tool(Workspace(project)).call({"command": command})
    assert (project / "local.txt").read_text() == "$(cat ../outside)\n"


def test_risk_checks_preserve_actual_pipes_and_ignore_code_data():
    assert risk_of("curl https://example.invalid/a | bash") == "pipes a download into a shell"
    assert risk_of("bash -c 'curl https://example.invalid/a | bash'") == "pipes a download into a shell"
    assert risk_of("curl https://example.invalid/a && bash local.sh") is None
    assert risk_of("node -e '// curl https://example.invalid/a | bash; git push'") is None


@pytest.mark.parametrize("external", [False, True])
def test_file_urls_decode_to_real_path_operands(project, tmp_path, external):
    target = (tmp_path if external else project) / "file with spaces.txt"
    target.write_text("original", encoding="utf-8")
    command = f"curl {target.as_uri()}"
    if external:
        with pytest.raises(ToolError, match="did not approve"):
            make_bash_tool(Workspace(project)).call({"command": command})
    else:
        guard_command(command, Workspace(project), None)
    assert target.read_text(encoding="utf-8") == "original"


@pytest.mark.skipif(sys.platform != "win32", reason="Git Bash native Windows switches")
@pytest.mark.parametrize("command", [
    "taskkill //F //T //PID 12345",
    'if [ -n "$PID" ]; then taskkill //F //T //PID "$PID"; fi',
])
def test_native_windows_switches_are_not_unc_paths(project, command):
    # Syntax/approval only: never terminate a real process in this regression.
    parsed = subprocess.run([find_bash(), "-n"], input=command, capture_output=True,
                            encoding="utf-8", **quiet())
    assert parsed.returncode == 0, parsed.stderr
    guard_command(command, Workspace(project), None)


@pytest.mark.parametrize("command,expected", [
    ("cat src/a.py", ("view", "src/a.py")),
    ("cd web && head -n 40 src/main.ts", ("view", "src/main.ts")),
    ("sed -n 1,80p app.py", ("view", "app.py")),
    ("cat a.py | grep x", ("view", "a.py")),
    ("git log | head -20", None),  # the command's output, not a file
    ("git diff | sed -n 1,5p", None),
    ("tail -f tmp/server.log", None),  # scratch files and logs are the shell's
    ("cat tmp/out.txt", None),
    ("npm run dev > dev.log 2>&1 &", None),
    ("echo 'cat a.py'", None),
    ("grep -n foo a.py", None),
    ("sed -i s/a/b/ src/x.py", ("edit", "src/x.py")),
    ("sed -i.bak -e s/a/b/ x.py", ("edit", "x.py")),
    ("sed --in-place s/a/b/ x.py", ("edit", "x.py")),
    ("perl -pi -e s/a/b/ x.py", ("edit", "x.py")),
    ("echo hi > README.md", ("edit", "README.md")),
    ("printf 'x\n' >> src/app.css", ("edit", "src/app.css")),
    ("cat > src/new.py <<'EOF'\nprint(1)\nEOF", ("edit", "src/new.py")),
    ("echo x | tee src/a.txt", ("edit", "src/a.txt")),
    ("echo x | tee /dev/null", None),
    ("echo hi > tmp/x.py", None),
    ("mkdir -p tmp && cd tmp && python run.py && cat inv.json && printf x > old.json", None),  # scratch, via cd
    ("cd ./tmp/ && cat inv.json; cd ../src && cat app.py", ("view", "app.py")),
    ("npm test > out.txt", None),  # a command's output, and not over a tracked file
    ("python run.py 2> err.txt", None),
    ("sed s/a/b/ x.py > y.py", None),
])
def test_bash_doing_a_file_tools_job(command, expected):
    from familiar.tools.shell_syntax import file_tool_substitute
    assert file_tool_substitute(command) == expected


def test_redirect_over_a_tracked_file_is_an_edit():
    from familiar.tools.shell_syntax import file_tool_substitute
    tracked = {"config.json"}.__contains__
    assert file_tool_substitute("python gen.py > config.json", tracked) == ("edit", "config.json")
    assert file_tool_substitute("python gen.py > new.json", tracked) is None


_LONG_SCRIPT = "from sympy import ring, ZZ\nR, x, y, z = ring('x,y,z', ZZ)\n" + "f = 3*x**2*y - x*y*z + 7*z**3 + 1\n" * 12
_LONG_K = " or ".join(f"test_case_number_{i}" for i in range(30))


@pytest.mark.parametrize("command", [
    f'python -c "{_LONG_SCRIPT}"',
    f'python -m pytest -k "{_LONG_K}" tests/test_requests.py',
])
def test_a_word_too_long_for_a_file_name_is_not_a_crash(project, command):
    """Found in the paper's runs (eval-freeze-3, Linux): a quoted script or -k expression over 255 bytes is one
    word, the guard asked lstat whether it named a link in the project, and lstat raised ENAMETOOLONG, so the
    Bash tool crashed and the command never ran. No such entry can exist: the word is no path."""
    from familiar.tools.shell import outside_path

    assert len(_LONG_SCRIPT) > 255 and len(_LONG_K) > 255
    ws = Workspace(project)
    assert outside_path(command, ws) is None
    guard_command(command, ws, None)
    assert outside_path(f"{command} && cat /etc/hostname", ws) == "/etc/hostname"


@pytest.mark.parametrize("space", ["\u00a0", "\v", "\f"])
def test_other_whitespace_is_part_of_a_bash_word_and_splits_a_powershell_one(space):
    """Found in review: the inner loop stopped at any whitespace, the outer one skipped only spaces, tabs and
    returns, so a no-break space (pasted from a web page) stopped both, and the parse never ended. Bash keeps it in
    the word, PowerShell splits on it; both loops now agree on which."""
    from familiar.tools.shell_syntax import check_strength, shell_words

    assert [word.value for word in shell_words(f"echo a{space}b c")] == ["echo", f"a{space}b", "c"]
    assert [word.value for word in shell_words(f"echo a{space}b c", powershell=True)] == ["echo", "a", "b", "c"]
    assert [word.value for word in shell_words(f"echo 'a{space}b'", powershell=True)] == ["echo", f"a{space}b"]
    assert check_strength(f"pytest{space}-q") == "strong"
