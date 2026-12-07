# Familiar

A coding agent in the spirit of Claude Code and Codex, built for **local LLMs**: LM Studio, Ollama, llama.cpp, vLLM or anything else that speaks the OpenAI chat API, with cloud models as an option. It reads and edits code, runs commands and tests, and keeps each project session on its own git branch. Its layers follow [KISS Sorcar](https://github.com/ksenxx/kiss_ai).

Familiar is designed around what local serving makes expensive. The system prompt and tool definitions stay fixed within a task and the conversation is append-only, so the server can keep reusing its cached prefix; rules act only at the tail of the conversation. A check log records the tests and other checks the agent runs, a later write through the file tools marks a passing check stale, finish gates can refuse a success claim while a check fails, and when the run ends Familiar stores its own verdict (`verified`, `unverified`, `failing` or `n/a`) beside the agent's claim.

## This release: `eval-freeze-3`

This repository's tag `eval-freeze-3` is the frozen release evaluated in the paper *Familiar: Measuring the Reliability and Cost of Completion Claims in Local Coding Agents* (link to follow). Of the 390 runs reported there, the 300 Familiar runs (configurations A1, A2, A3 and A1-L1) used this code; the other 90 used mini-SWE-agent 2.4.6.

- **Same code as the runs.** `SHA256SUMS` lists the SHA-256 of every file in this tag that comes unchanged from the release the runs used: all of `src/`, `frontend/` and `pyproject.toml`, and `tests/` and `scripts/` apart from the writing experiment below. Check it with `sha256sum -c SHA256SUMS`. The sums are of the files as committed, with LF line endings, as a Linux or macOS clone and GitHub's archives give them; on Windows, clone with `git clone -c core.autocrlf=false -c core.eol=lf` before checking. Only this README and `NOTICE` were rewritten for the public repository.
- **Left out of this repository:** the development notes (`docs/`, in Chinese, with the internal plan numbers such as `H27` that some code comments still mention), notes for coding agents, the desktop-pet sprite sheets (the pet feature runs without them), and the writing experiment (`scripts/writing-bench/`, `scripts/eval_writing.py` and its test). None of these take part in a coding run.
- **Known defects, kept as evaluated.** The paper reports them: the shell guard can fail a Bash call on a very long quoted argument, and the check log's key for a command drops a numeric argument before a spaced redirection. This tag keeps them, so that it matches the runs.

**The four Familiar configurations of the paper.** Each run was a headless task in the instance's SWE-bench container:

```bash
FAMILIAR_RULES=<see below> FAMILIAR_TEST_COMMAND=swebench-tests \
  fam run -w /testbed --no-worktree -y --no-subtasks -m <model> --max-steps 100 -- "<problem statement>"
```

| Configuration | `FAMILIAR_RULES` |
| --- | --- |
| A1, optional mechanisms off | `off` |
| A2, check-driven mid-run feedback off | `all,check-only-at-finish` |
| A3, full | `all` |
| A1-L1, A1 plus a published after-edit reminder delivered by a user hook | `off,user-hooks` |

`FAMILIAR_TEST_COMMAND` names the test command that the `RunTests` tool runs; `swebench-tests` was a wrapper the evaluation runner placed in each container. The runner, the reminder hook, the analysis scripts and the run records are to be released separately.

## Requirements

- Python 3.12 or newer, and git.
- Windows 10 or 11 (the window uses WebView2), macOS or Linux. On Windows, Git for Windows: the Bash tool runs in Git Bash.
- A model: an OpenAI-compatible server such as LM Studio or llama.cpp's `llama-server`, or an API key for a cloud model.
- Node.js is **not** needed: the built UI is part of the repository.

## Install

**Windows:** run `setup.cmd`. It finds Python 3.12+, creates `.venv`, installs the dependencies and puts a **Familiar** shortcut in the project folder.

```powershell
setup.cmd                                        # or double-click it
setup.cmd -BaseUrl http://<model-server>:1234    # also register your model server
setup.cmd -Dev                                   # include the test dependencies
```

**macOS / Linux:**

```bash
./scripts/setup.sh      # options: --base-url http://host:1234, --dev, --headless (a server without a desktop)
.venv/bin/fam ui
```

**By hand:**

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev,desktop]"   # Windows: .venv\Scripts\python
```

## Quick start

`fam` is `.venv\Scripts\fam` on Windows and `.venv/bin/fam` elsewhere, unless the venv is activated.

```bash
# 1. Register your model server.
fam init --base-url http://<host>:1234

# 2. List the models and probe one: tool calls, prefill speed, prefix cache, generation speed, thinking on/off.
fam models list
fam models test

# 3. Open the app on a project (add --browser to use your browser instead of a window)...
fam ui -w path/to/project

# ...or run a task from the terminal.
fam run -w path/to/project "The tests fail. Find the bug and fix it without changing the tests."
```

Everything the app writes goes into `data/` in the checkout (model registry, API keys, chat database, settings); `data/` is ignored by git. Set `FAMILIAR_HOME` to keep it somewhere else.

## Tests

```bash
.venv/bin/python -m pytest            # offline: a scripted local HTTP server stands in for the model
.venv/bin/python -m pytest -m live    # end to end, against a real model from your registry
```

The UI source is in `frontend/` (React, TypeScript, Vite); the built bundle in `src/familiar/server/static` is what runs.

## Acknowledgements

Koushik Sen's paper [KISS Sorcar: A Stupidly-Simple General-Purpose and Software Engineering AI Assistant](https://arxiv.org/abs/2604.23822) and its open-source implementation [ksenxx/kiss_ai](https://github.com/ksenxx/kiss_ai). Familiar's layers, continuing a task through handoff notes, a worktree branch per session, and the starting point for its memory design all come from there.

## License

[Apache License 2.0](LICENSE). The third-party components bundled with the UI (Monaco, Codicons, React and others) are listed in [NOTICE](NOTICE), with their license texts in [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt).
