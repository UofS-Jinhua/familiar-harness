"""Lexical shell words for approval heuristics, without executing the command.

This is deliberately not a shell interpreter. Keep data (quotes, comments and
here-documents) together so path checks do not mistake embedded code for paths.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import re
import shutil


@dataclass
class Word:
    value: str
    source: str
    operator: bool = False
    start: int = 0
    separator: str = ""


def command_name(group: list[Word]) -> str:
    word = next((word for word in group if word.value not in (
        "if", "then", "else", "elif", "do", "!", "command", "exec"
    )), group[0])
    return word.value.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def shell_words(command: str, *, powershell: bool = False) -> list[Word]:
    """The words and operators of *command*.

    Bash splits words on spaces, tabs (and here returns) only: a no-break space, ``\\v`` or ``\\f`` is part of the
    word, so ``a<no-break space>#x; rm ...`` is one word, then a command, not a comment. PowerShell splits on
    every whitespace, so a nested ``powershell -Command`` string is read with *powershell* set. Found in review:
    the word loop stopped at any whitespace while the outer loop skipped only these three, so a no-break space
    stopped both loops for good; splitting on it in Bash instead hid the rest of such a line as a comment.
    """
    def blank(c: str) -> bool:
        return c in " \t\r" or (powershell and c.isspace() and c != "\n")

    words: list[Word] = []
    documents: list[tuple[str, bool, bool]] = []
    delimiter: str | None = None
    i = 0
    while i < len(command):
        c = command[i]
        if blank(c):
            i += 1
            continue
        if c == "#":
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        if c == "\n":
            words.append(Word(c, c, True))
            i += 1
            for marker, tabs, expand in documents:
                body_start = i
                while i < len(command):
                    line_start = i
                    end = command.find("\n", i)
                    end = len(command) if end < 0 else end + 1
                    line = command[i:end].rstrip("\r\n")
                    i = end
                    if (line.lstrip("\t") if tabs else line) == marker:
                        if expand:
                            # Only substitutions execute; the remaining body is data.
                            for nested in substitutions(command[body_start:line_start], quotes=False):
                                words.append(Word("substitution", nested, True))
                        break
            documents.clear()
            continue
        if c in ";&|()<>":
            match = re.match(r"<<<|<<-|<<|>>|&&|\|\||[<>]&|&>>?|;;|.", command[i:])
            assert match is not None
            op = match[0]
            words.append(Word(op, op, True, start=i))  # start: `2>` is a redirect only when nothing lies between
            delimiter = op if op in ("<<", "<<-") else None
            i += len(op)
            continue
        start, quote, value = i, "", ""
        while i < len(command):
            c = command[i]
            if c == "`" and quote != "'":
                end = command.find("`", i + 1)
                if end >= 0:
                    value += command[i:end + 1]
                    i = end + 1
                    continue
            if not quote and (blank(c) or c in "\n;&|()<>"):  # the same separators as the loop above
                break
            if c in "'\"" and (not quote or quote == c):
                quote = "" if quote else c
                i += 1
                continue
            if c == "\\" and quote != "'" and i + 1 < len(command):
                following = command[i + 1]
                if following == "\n":
                    i += 2
                    continue
                # Retain Windows path separators as the existing guard does.
                if following in ("\\", '"', "$", "`") or (not quote and following in " '\t;&|()<>"):
                    value += following
                    i += 2
                    continue
            value += c
            i += 1
        word = Word(value, command[start:i], start=start)
        words.append(word)
        if delimiter:
            documents.append((value, delimiter == "<<-", word.source == value))
            delimiter = None
    return words


def shell_commands(command: str, depth: int = 0, powershell: bool = False) -> list[list[Word]]:
    """Simple commands, plus explicit shell/PowerShell command-string operands.

    Arbitrary interpreter code and dynamically generated commands remain outside
    this heuristic's guarantees. Quoted path operands still participate in checks.
    *powershell*: *command* is a PowerShell command string (its words split on every whitespace).
    """
    if depth > 8:
        return []
    groups: list[list[Word]] = []
    current: list[Word] = []
    nested_commands: list[str] = []
    for word in shell_words(command, powershell=powershell):
        if word.operator and word.value == "substitution":
            nested_commands.append(word.source)
        elif word.operator and word.value in (";", "&&", "||", "|", "&", "\n", "(", ")", ";;"):
            if current:
                current[-1].separator = word.value
                groups.append(current)
                current = []
        else:
            current.append(word)
    if current:
        groups.append(current)
    for nested in nested_commands:
        groups.extend(shell_commands(nested, depth + 1, powershell))
    for group in list(groups):
        for word in group:
            if not word.operator:
                for nested in substitutions(word.source):
                    groups.extend(shell_commands(nested, depth + 1, powershell))
        executable = command_name(group)
        if executable in ("sh", "bash", "zsh", "dash", "powershell", "pwsh", "cmd"):
            for index, word in enumerate(group[:-1]):
                if word.value.lower() in ("-c", "-command", "/c"):
                    groups.extend(shell_commands(group[index + 1].value, depth + 1,
                                                 executable in ("powershell", "pwsh")))
                    break
    return groups


def substitutions(source: str, *, quotes: bool = True) -> list[str]:
    """Literal command substitutions in unquoted/double-quoted shell words."""
    result: list[str] = []
    quote, i = "", 0
    while i < len(source):
        c = source[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quotes and c in "'\"" and (not quote or quote == c):
            quote = "" if quote else c
        elif quote != "'" and source.startswith("$(", i):
            start, end, nesting, inner_quote = i + 2, i + 2, 1, ""
            while end < len(source) and nesting:
                char = source[end]
                if char == "\\" and inner_quote != "'":
                    end += 2
                    continue
                if char in "'\"" and (not inner_quote or inner_quote == char):
                    inner_quote = "" if inner_quote else char
                elif not inner_quote:
                    nesting += (char == "(") - (char == ")")
                end += 1
            if not nesting:
                result.append(source[start:end - 1])
                i = end
                continue
        elif quote != "'" and c == "`":
            end = source.find("`", i + 1)
            if end >= 0:
                result.append(source[i + 1:end])
                i = end
        i += 1
    return result


def path_words(group: list[Word]) -> list[Word]:
    """Exclude text operands; keep redirection destinations and literal paths."""
    result: list[Word] = []
    executable = command_name(group)
    data_next = False
    redirect = False
    for index, word in enumerate(group):
        if word.operator:
            redirect = word.value not in ("<<", "<<-", "<<<")
            data_next = not redirect
            continue
        if data_next:
            data_next = False
            continue
        if redirect:
            result.append(word)
            redirect = False
        elif index == 0 or executable not in ("echo", "printf"):
            if word.value.lower() in ("-c", "-e", "-command", "/c") and executable in (
                "node", "python", "python3", "sh", "bash", "zsh", "dash", "powershell", "pwsh", "cmd"
            ):
                data_next = True
            else:
                result.append(word)
    return result


VIEWERS = {"cat", "head", "tail", "less", "more", "nl"}
LITERAL_WRITERS = {"echo", "printf", "cat"}
VALUE_FLAGS = {"-n", "-c", "--lines", "--bytes"}  # head / tail options that take the next word
SOURCE_SUFFIXES = (
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte", ".css", ".scss", ".html",
    ".json", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".md", ".rst", ".txt", ".sh", ".ps1", ".rs", ".go",
    ".java", ".kt", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".sql",
)


def _scratch(path: str) -> bool:
    """A file the agent may look at with the shell: scratch files, logs, devices."""
    clean = path.replace("\\", "/").removeprefix("./")
    return (clean.startswith(("tmp/", "/tmp/", "/dev/", "/proc/")) or clean in ("tmp", "/dev/null")
            or clean.endswith((".log", ".out", ".err")) or clean.lower() == "nul")


def _in_place(flags: list[str]) -> bool:
    """``sed -i``, ``-i.bak``, ``-Ei``, ``--in-place``; ``perl -pi``, ``-i.orig``."""
    for flag in flags:
        if flag == "--in-place" or flag.startswith("--in-place="):
            return True
        letters = flag[1:].split(".", 1)[0]
        if not flag.startswith("--") and letters.isalpha() and len(letters) <= 3 and "i" in letters:
            return True
    return False


def file_tool_substitute(command: str, tracked: Callable[[str], bool] | None = None) -> tuple[str, str] | None:
    """``("view" | "edit", path)`` when *command* does what Read, Edit or Write are for; else ``None``.

    view: ``cat`` / ``head`` / ``tail`` / ``less`` / ``more`` / ``nl`` / ``sed -n`` of a file, not downstream of a pipe
    (``cmd | head`` reads the command's output). edit: ``sed -i``, ``perl -i``, ``tee <file>``, ``echo`` /
    ``printf`` / ``cat`` (a here-document included) redirected into a file, and -- when *tracked* says the
    target is a tracked file -- any command redirected over it. Scratch files under ``tmp/``, logs and
    background commands are not counted. Judged on the words alone; *tracked* is the only look at the disk.
    """
    groups = shell_commands(command)
    in_scratch = False
    for index, group in enumerate(groups):
        if group[-1].separator == "&" or not group:
            continue
        downstream = index > 0 and groups[index - 1][-1].separator == "|"
        name = command_name(group)
        if name == "cd" and len(group) > 1 and not group[1].operator:
            # `cd tmp && cat inv.json` looks at scratch: the relative paths after it are under tmp/.
            in_scratch = _scratch(group[1].value.rstrip("/") + "/")
            continue
        if in_scratch:
            continue
        operands: list[str] = []
        redirects: list[str] = []
        heredoc = False
        skip_value = False
        for position, word in enumerate(group):
            if word.operator:
                if word.value in ("<<", "<<-"):
                    heredoc = True
                continue
            previous = group[position - 1] if position else None
            if previous is not None and previous.operator:
                if previous.value in (">", ">>", "&>", "&>>"):
                    stderr = position >= 2 and not group[position - 2].operator and group[position - 2].value == "2"
                    if not stderr:
                        redirects.append(word.value)
                continue  # the word after any operator is its target or delimiter, not an operand
            if position == 0 or word is group[0]:
                continue
            if skip_value:
                skip_value = False
                continue
            if word.value.startswith("-"):
                skip_value = name in ("head", "tail") and word.value in VALUE_FLAGS
                continue
            if word.value == "2" and position + 1 < len(group) and group[position + 1].operator:
                continue  # the 2 of 2> err
            operands.append(word.value)
        flags = [w.value for w in group[1:] if not w.operator and w.value.startswith("-")]
        if name in ("sed", "perl") and _in_place(flags):
            target = next((o for o in reversed(operands) if not _scratch(o)), "")
            if target:
                return "edit", target
        if name == "tee":
            target = next((o for o in operands if not _scratch(o)), "")
            if target:
                return "edit", target
        for target in redirects:
            if _scratch(target) or target.startswith("&"):
                continue
            if tracked is not None and tracked(target):
                return "edit", target
            if name in LITERAL_WRITERS and (heredoc or name != "cat" or not operands):
                if tracked is not None or target.lower().endswith(SOURCE_SUFFIXES):
                    return "edit", target
        printing = name == "sed" and "-n" in flags and len(operands) >= 2  # sed -n 1,80p file
        if (name in VIEWERS or printing) and not downstream and not redirects and operands and not heredoc:
            target = next((o for o in operands[1 if printing else 0:] if not _scratch(o)), "")
            if target:
                return "view", target
    return None


# What a passing run of a step's check says about the step (docs/harness-plan-appendix.md H25). Weak: it looks
# at files or at what is installed, or only imports the code (`test -f static/app.js`, `ls`, `grep`, `pip list`,
# `python -c "from app.main import app"`, `--help`); a broken step passes it as well as a working one. Measured on
# the 2026-11-20 restaurant runs: the front-end step's check was `test -f static/app.js && test -f
# static/index.html`, and every back-end step's only imported the app.
WEAK_CHECK = re.compile(
    r"^(test\s+-[a-z]\b|\[\s|ls\b|dir\b|cat\b|type\b|stat\b|wc\b|head\b|tail\b|grep\b|rg\b|find\b|true\b|echo\b"
    r"|printf\b|which\b|where\b|command\s+-v\b)"
    r"|^\S*python[\w.]*\s+-c\s+[\"']?\s*(import|from)\s[^;\"']*(;\s*print\([^)]*\)\s*)?[\"']?\s*$"
    # node -e that only loads a module (and may print its exports): measured on a voxel-island run, the "strong"
    # check of the terrain step was `node -e "import('./src/voxel.js').then(m=>console.log(Object.keys(m)))"`.
    r"|^node\s+(-e|--eval|-p|--print)\s+[\"']?\s*(await\s+)?(import\s*\(|require\s*\()(?!.*\b(assert|throw|exit)\b)"
    r"|\s--?(help|version)\b|\bpip\s+(list|show|freeze)\b|\bnpm\s+(ls|list)\b", re.I)


def commands_of(line: str) -> list[str]:
    """The commands of a shell line, split at ``&&``, ``||`` and ``;`` outside quotes, each without its pipe."""
    parts, current, quote, i = [], "", "", 0
    while i < len(line):
        c = line[i]
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif line.startswith(("&&", "||"), i) or c in ";\n":
            parts.append(current)
            current, i = "", i + (2 if line.startswith(("&&", "||"), i) else 1)
            continue
        current += c
        i += 1
    parts.append(current)
    out = []
    for part in parts:
        quote, cut = "", len(part)
        for j, c in enumerate(part):
            if quote:
                quote = "" if c == quote else quote
            elif c in "\"'":
                quote = c
            elif c == "|":
                cut = j
                break
        if part[:cut].strip():
            out.append(part[:cut].strip())
    return out


def check_strength(command: str) -> str:
    """``strong``, ``weak`` or ``""`` (no command): whether a pass of *command* can tell a working step apart.

    Weak when every command in it is weak; a ViewPage check that expects a value, a test run or any script is
    strong. With ``A || B`` either branch can make it pass, so it is as weak as its weaker branch (found in
    review: `node -e "import(...)" || node src/selftest.mjs` counted as strong while only the import ran). A
    branch that always fails (``|| exit 1``, ``|| false``) makes nothing pass and is not counted. A heuristic over
    the words; nothing is run.
    On the fourth voxel-island run, step 8 used a standalone ``curl`` that discarded the body and printed the
    status without a fail option, so HTTP errors still passed and the check is weak.
    """
    if command.startswith("ViewPage"):
        return "strong"
    if not commands_of(command):
        return ""
    words = shell_words(command.strip())
    if (words and words[0].value == "curl"
            and not any(word.operator or substitutions(word.source) for word in words)):
        options = curl_options([word.value for word in words[1:]])
        if options.get("o") in ("/dev/null", "NUL") and "w" in options and "f" not in options:
            return "weak"
    passing = [parts for parts in map(commands_of, branches(command))
               if parts and not FAILS.match(parts[-1])]
    return "weak" if any(all(WEAK_CHECK.search(part) for part in parts) for parts in passing) else "strong"


FAILS = re.compile(r"^(exit\s+[1-9]\d*|false)\s*$")

# curl's short options that take a value, and the long ones a check spells out: what follows them is the value,
# not an option (found in review: the `f` of `-Afoo`, a user agent, was read as --fail).
CURL_SHORT_VALUE = set("AbcCdDeEFHKmoPQrtTuUwxXyYz")
CURL_LONG = {"--output": "o", "--write-out": "w", "--fail": "f", "--fail-with-body": "f"}
CURL_LONG_VALUE = {"--output", "--write-out", "--user-agent", "--header", "--data", "--data-raw", "--data-binary",
                   "--data-urlencode", "--json", "--form-string", "--url-query", "--request", "--cookie",
                   "--cookie-jar", "--referer", "--max-time", "--connect-timeout", "--user", "--form", "--proxy",
                   "--url", "--output-dir"}
CURL_NO_FAIL = {"--no-fail", "--no-fail-with-body"}  # turn a -f given before them off again


def curl_options(args: list[str]) -> dict[str, str]:
    """The options of a curl command line that ``check_strength`` reads (``o``, ``w``, ``f``), with their values."""
    found: dict[str, str] = {}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":  # the rest are URLs
            break
        if arg.startswith("--"):
            name, equals, value = arg.partition("=")
            if name in CURL_LONG_VALUE and not equals and i + 1 < len(args):
                i += 1
                value = args[i]
            if name in CURL_LONG:
                found[CURL_LONG[name]] = value
            elif name in CURL_NO_FAIL:
                found.pop("f", None)
        elif arg.startswith("-") and len(arg) > 1:
            for position, letter in enumerate(arg[1:], 1):
                if letter in CURL_SHORT_VALUE:
                    value = arg[position + 1:]
                    if not value and i + 1 < len(args):
                        i += 1
                        value = args[i]
                    found[letter] = value
                    break
                found[letter] = ""
        i += 1
    return found


def branches(line: str) -> list[str]:
    """The alternatives of a shell line: its parts at ``||`` outside quotes."""
    found, current, quote, i = [], "", "", 0
    while i < len(line):
        c = line[i]
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif line.startswith("||", i):
            found.append(current)
            current, i = "", i + 2
            continue
        current += c
        i += 1
    return [*found, current]


# Commands that end with status 0 whatever they are given: after `||` or `;` at the end of a check, or at the end
# of its pipe, they decide its exit code. Measured on a voxel-scene run: the step "verify the page in a headless
# browser" had the check `test -f tmp/verify.md || true`, and the program ticked it.
SUCCEEDS = {"true", ":", "echo", "printf"}
FILTERS = {"tail", "head", "cat", "tee", "sort", "uniq", "wc", "less", "more", "cut", "tr"}
ERREXIT = re.compile(r"\bset\s+(-[a-z]*e[a-z]*\b|-o\s+errexit\b)")
PIPEFAIL = re.compile(r"\bset\s+(-[a-z]*o\s+pipefail\b|-o\s+pipefail\b)")


def always_passes(command: str) -> str:
    """Why *command* exits 0 whether or not what it checks holds, or ``""`` when it can fail.

    Looks at how the last command of the line ends it: after ``||`` or ``;`` a command that always succeeds
    (``|| true``, ``; echo done``, ``|| exit 0``), or a pipe into a filter whose status replaces the check's
    (``pytest | tail -3``, unless ``pipefail`` is set). ``bash -c '...'`` is looked into. Nothing is run.
    """
    words = shell_words(command.strip())
    if len(words) == 3 and words[0].value in ("bash", "sh") and words[1].value == "-c":
        return always_passes(words[2].value)
    pipelines: list[tuple[str, list[list[Word]]]] = []  # (operator before it, its commands split at |)
    joined, current = "", [[]]
    for word in words:
        if word.operator and word.value in (";", "\n", "&&", "||", "&"):
            if any(current):
                pipelines.append((joined, current))
            joined, current = word.value, [[]]
        elif word.operator and word.value == "|":
            current.append([])
        else:
            current[-1].append(word)
    if any(current):
        pipelines.append((joined, current))
    if not pipelines:
        return ""
    joined, last = pipelines[-1]
    name = command_name(last[-1]) if last[-1] else ""
    values = [w.value for w in last[-1] if not w.operator]
    succeeds = name in SUCCEEDS or values[:2] == ["exit", "0"]
    # `set -e` ends the line at the first failure, so a trailing `; echo done` never hides one; after `&&`, an
    # earlier failure is the line's status whatever the pipe ends with (`pytest && git diff | head`).
    errexit = joined in (";", "\n") and ERREXIT.search(command) is not None
    if len(pipelines) > 1 and joined in ("||", ";", "\n") and len(last) == 1 and succeeds and not errexit:
        shown = " ".join(values)
        return f"`{'; ' if joined == chr(10) else joined + ' '}{shown}` makes its exit code 0 whatever happens before"
    if len(last) > 1 and name in FILTERS and joined != "&&" and PIPEFAIL.search(command) is None:
        return f"its exit code is that of `{name}` at the end of the pipe, not of the check"
    return ""


# Programs that run the file named by their first operand, the options after which no file is expected, and
# the options that take the next word as their value. Measured on a voxel-island run: a step's check was
# `node --input-type=module smoke test of terrain/meshing count`, a description, not a command. node exists, so
# it failed like any check (not as a command missing here); the step could never be verified and the task
# stalled twice.
SCRIPT_RUNNERS = {
    "node": ({"-e", "--eval", "-p", "--print"}, {"-r", "--require", "--import", "--loader", "-C", "--conditions"}),
    "python": ({"-m", "-c"}, {"-W", "-X"}),
    "pytest": (set(), {"-k", "-m", "-p", "-c", "-o", "--rootdir", "--deselect", "--ignore"}),
    "bash": ({"-c"}, {"-o", "-O"}),
    "sh": ({"-c"}, {"-o"}),
}
SCRIPT_SUFFIXES = ("", ".js", ".mjs", ".cjs", ".ts", ".py", ".sh")
_EVAL_FLAGS = {"-e", "--eval", "-p", "--print", "-c"}
# CJK ideographs and punctuation, fullwidth forms. Measured on a voxel-island run with a Chinese prompt: checks
# such as `npm run build 通过`, `node -e "..." 通过且 npm ls 正常` and `node 打印高度图统计与海湾存在性` were run as
# written; the trailing words became arguments (vite looked for an entry `通过/index.html`), the steps failed,
# and the task stalled twice and ended "failing".
_CJK = re.compile(r"[　-〿㐀-䶿一-鿿豈-﫿＀-￯]")
# Programs whose arguments are free text, so a Chinese word there is data (a pattern, a message), not a note.
_TEXT_PROGRAMS = {"echo", "printf", "grep", "egrep", "fgrep", "rg", "findstr", "select-string", "sls", "git"}


def _cjk_prose(words: list[Word], root: str | Path) -> str:
    """Catch a Chinese description written where a command or its arguments go: ``构建通过``, ``npm run build 通过``.

    An unquoted word with CJK characters that is no option, no path and no file here reads as a note. Quoted
    words, programs that take free text (``grep 通过 log.txt``) and file names (``node 校验.mjs``) are left alone.
    """
    def note(word: Word) -> bool:
        value = word.value
        return (word.source == value and bool(_CJK.search(value)) and not value.startswith("-")
                and not any(c in value for c in "/\\") and not re.search(r"\.[A-Za-z0-9]{1,5}$", value)
                and not (Path(root) / value).exists())

    if note(words[0]):
        return f"`{words[0].value}` is not a program here: it reads as a description, not a command"
    if command_name([words[0]]) in _TEXT_PROGRAMS:
        return ""
    found = next((w for w in words[1:] if note(w)), None)
    if found is not None:
        return (f"`{found.value}` after `{words[0].value}` is no option or file: it reads as a description; "
                f"the command would receive it as an argument")
    return ""
_BEFORE_GROUP = {";", "&&", "||", "|", "&", "\n", "(", "!", "if", "then", "elif", "else", "do", "while", "until", "in"}


def _unclosed_quote(command: str) -> str:
    """Return the unclosed quote character in *command*, or ``""`` when balanced (ignoring comments/heredocs)."""
    if "<<" in command and "\n" in command:
        return ""  # heredoc bodies may contain prose apostrophes; shell_words parses them separately
    quote, i = "", 0
    while i < len(command):
        c = command[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < len(command):
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            end = command.find("\n", i)
            if end < 0:
                break
            i = end
        elif c == "\\" and i + 1 < len(command):
            i += 2
            continue
        elif c in "'\"":
            quote = c
        i += 1
    return quote


def _shell_syntax_error(command: str) -> str:
    """Obvious shell syntax errors from prose written as a check (unclosed quotes, parenthesized notes)."""
    quote = _unclosed_quote(command)
    if quote:
        return f"unclosed {quote} quote in check command"
    words = shell_words(command)
    depth = 0
    for index, word in enumerate(words):
        if word.operator and word.value == "(":
            prev = words[index - 1] if index else None
            nxt = words[index + 1] if index + 1 < len(words) else None
            if (prev is not None and not prev.operator and nxt is not None and nxt.operator and nxt.value == ")"):
                continue  # shell function definition: f()
            if prev is not None and prev.operator and prev.value in ("<", ">"):
                depth += 1  # process substitution: <(...) / >(...)
                continue
            if prev is not None and not prev.operator and prev.value.endswith(("=", "$")):
                depth += 1  # bash array literal arr=(...) or command/arithmetic substitution $(...) / $((...))
                continue
            if prev is not None and prev.value not in _BEFORE_GROUP:
                return f"unquoted `(` after `{prev.source}` is a shell syntax error (reads like a note, not a command)"
            depth += 1
        elif word.operator and word.value == ")":
            prev = words[index - 1] if index else None
            if prev is not None and prev.operator and prev.value == "(":
                continue  # closing `)` of f()
            if depth == 0:
                return "unmatched `)` is a shell syntax error"
            depth -= 1
    if depth != 0:
        return "unmatched `(` is a shell syntax error"
    return ""


def _unquoted_eval_prose(words: list[Word], flag_index: int) -> str:
    """Catch ``node -e smoke test of terrain``: an unquoted bare word after ``-e``/``-c`` followed by bare words."""
    tail = words[flag_index + 1:]
    if len(tail) < 3:
        return ""
    first = tail[0]
    if first.operator or first.source != first.value or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", first.value):
        return ""
    if all(not w.operator and w.source == w.value and "." not in w.value and "=" not in w.value for w in tail[1:3]):
        return (f"`{words[0].value} {words[flag_index].value}` received unquoted words starting with "
                f"`{first.value}`: it reads as a description, not code")
    return ""


# Words a shell runs without looking on PATH. Measured on the H48 runs: a step's check was `each building appears
# in screenshot`; the program tried it 18 times ("the command does not exist here") and the step never moved.
_BUILTINS = {"cd", "export", "source", "set", "unset", "test", "true", "false", "exit", "eval", "exec", "read",
             "wait", "type", "command", "alias", "pushd", "popd", "shift", "trap", "ulimit", "umask", "times"}
_PLAIN_WORD = re.compile(r"[A-Za-z]+[,.;:]?")
_FIRST_WORD = re.compile(r"[A-Za-z][\w.-]*")
_DOCUMENT = re.compile(r"\.(html?|md|css|json|txt|png|svg)$", re.IGNORECASE)  # never a program to run
# A verb that says how a run should turn out, where a command takes its arguments. Measured on an H48 run:
# `npm run build succeeds and http://localhost:5173 renders` was run as written (vite got the words as arguments),
# failed every time, and the step could not be verified; `npx vite build succeeds on skeleton` the same. Later runs:
# `node tmp/shots.mjs x.html reports fps and no errors` (still "failing" at the end), `node tmp/smoke.mjs → exit 0 ...`.
_OUTCOMES = {"succeeds", "passes", "renders", "works", "exits", "loads", "shows", "appears", "compiles",
             "reports", "prints", "returns", "\u2192", "\u21d2"}  # the last two are arrows
# Runners whose bare arguments name tests or targets: such a word may be one (`npx vitest run renders`).
_NAMED_TARGETS = {"vitest", "jest", "playwright", "mocha", "cargo", "go", "ctest", "make", "just"}


def _english_prose(words: list[Word], root: str | Path) -> str:
    """A sentence in place of a command: a first word that is no program here, then three or more plain words.

    Plain: letters only (a comma or the like may follow), unquoted, so no option, path, file, number or setting.
    The first word is looked up as the shell would (a builtin, a file in the project, PATH); a program that
    exists is never prose here, and a page or document is never a program (``index.html exists and renders``).
    """
    if (len(words) < 4 or any(w.source != w.value for w in words) or not _FIRST_WORD.fullmatch(words[0].value)
            or not all(_PLAIN_WORD.fullmatch(w.value) for w in words[1:])):
        return ""
    first = words[0].value
    if not _DOCUMENT.search(first) and (
            first.lower() in _BUILTINS or (Path(root) / first).exists() or shutil.which(first)):
        return ""
    return f"`{first}` is no program here and the words after it are plain words: it reads as a description"


def _outcome_prose(words: list[Word], root: str | Path) -> str:
    """A command followed by how it should turn out: ``npm run build succeeds``.

    Not after an option (``-k passes``), quoted, a file here, or an argument of a program that takes free text
    or the names of tests and targets, or of a script of the project, which takes what it likes.
    """
    names = {command_name([w]) for w in words}
    if command_name([words[0]]) in _TEXT_PROGRAMS or names & _NAMED_TARGETS or (Path(root) / words[0].value).is_file():
        return ""
    for before, word in zip(words, words[1:]):
        if (word.source == word.value and word.value.rstrip(",.;:") in _OUTCOMES and not before.value.startswith("-")
                and not (Path(root) / word.value).exists()):
            return (f"`{word.value}` after `{words[0].value}` says how the run should turn out; the command would "
                    "receive it as an argument")
    return ""


def not_a_command(command: str, root: str | Path) -> str:
    """Why *command* reads as a description rather than a command, or ``""``.

    Checks for obvious shell syntax errors (unclosed quotes, parenthesized notes in argument position such as
    ``npx vite --port 5173 (background) then ViewPage checks``), unquoted prose after ``node -e`` / ``python -c``,
    and the bare-word script rule: a program that runs a file (``node``, ``python``, ``pytest``, ``bash``) given
    a bare word -- no path separator, no extension, no such file here -- followed by at least two more bare words.
    Also an unquoted Chinese (CJK) word that is no option, path or file here (``npm run build 通过``).
    """
    syntax = _shell_syntax_error(command)
    if syntax:
        return syntax
    for part in commands_of(command):
        word_objs = [w for w in shell_words(part) if not w.operator]
        words = [w.value for w in word_objs]
        if not words:
            continue
        cjk = _cjk_prose(word_objs, root)
        if cjk:
            return cjk
        english = _english_prose(word_objs, root)
        if english:
            return english
        outcome = _outcome_prose(word_objs, root)
        if outcome:
            return outcome
        name = command_name([Word(words[0], words[0])])
        program = "python" if name.startswith("python") or name == "py" else name
        if program not in SCRIPT_RUNNERS:
            continue
        no_file, takes_value = SCRIPT_RUNNERS[program]
        operands, skip = [], False
        for idx, word in enumerate(words[1:], 1):
            if skip:
                skip = False
            elif word.startswith("-"):
                flag = word.split("=", 1)[0]
                if flag in no_file:
                    if flag in _EVAL_FLAGS and "=" not in word:
                        prose = _unquoted_eval_prose(word_objs, idx)
                        if prose:
                            return prose
                    operands = None
                    break
                skip = "=" not in word and word in takes_value
            else:
                operands.append(word)
        if not operands or len(operands) < 3:
            continue
        script = operands[0]
        if any(c in script for c in "/\\.") or any((Path(root) / f"{script}{s}").exists() for s in SCRIPT_SUFFIXES):
            continue
        if all("." not in w and "=" not in w for w in operands[1:3]):  # words, not files or settings
            return f"`{words[0]}` would run a file named `{script}`, and there is none: the rest reads as a description"
    return ""
