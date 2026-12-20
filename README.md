# Familiar

**English** | [中文](README.zh.md)

A coding agent in the spirit of Claude Code and Codex, built for **local LLMs**: LM Studio, Ollama, llama.cpp, vLLM or anything else that speaks the OpenAI chat API, with cloud models as an option. It reads and edits code, runs commands and tests, and keeps each project session on its own git branch. Its layers follow [KISS Sorcar](https://github.com/ksenxx/kiss_ai).

Familiar is designed around what local serving makes expensive. The system prompt and tool definitions stay fixed within a task and the conversation is append-only, so the server can keep reusing its cached prefix; rules act only at the tail of the conversation. A check log records the tests and other checks the agent runs, a later write through the file tools marks a passing check stale, finish gates can refuse a success claim while a check fails, and when the run ends Familiar stores its own verdict (`verified`, `unverified`, `failing` or `n/a`) beside the agent's claim.

## The paper and this branch

The paper *Familiar: Measuring the Reliability and Cost of Completion Claims in Local Coding Agents* (link to follow) evaluates the frozen release at the tag **`eval-freeze-3`**. To reproduce or inspect what the paper measured, check out that tag: its README lists the configurations, and its `SHA256SUMS` shows that its code is the code of the paper's runs.

`main` goes on from that tag. None of the following was evaluated in the paper:

- **The two defects the paper reports are fixed.** A very long quoted argument no longer fails the Bash call, and the check log keys a command by what it runs (`-v 2 > log` keeps its `2`).
- **The check log follows the changes the paper suggests.** A run that tested nothing (an unknown test label, a missing script, a usage error) is not logged as a failure, and the model is told so. Checks are matched by what they test, so a corrected spelling replaces a misspelled failure. At a success claim, a failing test run is run once more on the code as it was before the task's changes; if every failing test fails there for the same reason, and that reason is the machine's (no network, a missing module, a warning raised as an error) or the test is about other code, the failure is not held against the change: finish is not refused and the verdict is at most `unverified`.
- **Stuck detection tells progress from going round in circles.** A check that fails again counts as progress when something that failed before now passes and nothing new fails, or when the run gets past an error that stopped it before its checks; only failing the same way again and again counts as stuck, and a rerun with no file changed in between is not counted. A task that is really stuck first starts over once in a fresh session, from notes on what to do instead of what it was repeating.
- **A page check that guessed wrong is not held against the task.** When a later check of the same page passes on the same files, the earlier failure no longer refuses finish, and the verdict is at most `unverified`. A program rerun at finish never stands in for another check.
- **Follow-ups and Ask mode.** In a chat with earlier tasks, a question, idea or doubt is answered rather than built, a report that something is broken is fixed, and a fault that does not show is reported back instead of searched for without end. A new **Ask** mode (`fam run --mode ask`, or Ask in the status bar) answers with read-only tools and changes no file; switch to Code to have the change made.
- **Web search falls back in order, and WebFetch blocks local/private networks.** WebSearch tries the services you list (DuckDuckGo, SearXNG, Brave, Tavily, Exa, DeepSeek; Exa is new) one after another, and WebFetch can fall back to Exa, Tavily or DeepSeek when a page cannot be read directly; each result says which service answered. After DuckDuckGo refuses a search as automated traffic it is skipped for 1 minute, doubling up to 10, and the same words are answered from a 30-minute cache. WebFetch refuses loopback, private, metadata, multicast, obfuscated numeric IP and DNS-rebinding targets by default (add intranet hosts to `allow_hosts` in `web.yaml`, which are never forwarded to cloud fetch APIs or reachable via redirects from public sites), fixes SVG `<title>` polluting page titles, and preserves filtered `<img alt>` text without downloading remote images.
- **Stronger workspace and environment isolation.** Bash refuses system `/tmp` (and `mktemp` without an in-workspace directory, guiding back to `./tmp/`), detects and pins custom `venv` or in-project `conda` environments (excluding them from search, git and snapshots), refuses global package/config writes that have local alternatives (`npm -g`, `pip --user/--system`, `git config --global`, `setx`, etc.), and requires a fresh, non-cached approval on every system-wide install (`winget`, `brew`, `apt`, `pipx`, `conda`, etc.; `--yes` does not auto-approve those).
- Smaller changes: a new default architectural-sketch home background (keeping the animated paper-cut garden as an option), ComfyUI workflows with newer widgets, more desktop-pet behaviour, a much faster "most similar text" hint when an edit does not match, fewer git processes behind the status bar, and no polling while the page is hidden.

**About the comparison with the original code.** For the length of one test command, the program puts the files back as they were (in a git work tree only; it refuses when it cannot rebuild them safely) and then restores the agent's version. The agent's version is copied to a temporary `familiar-baseline-*` folder first, and that folder is kept if restoring fails. If the process is killed during that command, the work tree is left on the original code and the agent's version is in that folder. `FAMILIAR_RULES=all,-original-checks` turns the comparison off.

**Left out of this repository:** the development notes (`docs/`, in Chinese, with the internal plan numbers such as `H27` that some code comments still mention), notes for coding agents, and a writing experiment.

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

`FAMILIAR_RULES` chooses the rules for controlled comparisons: unset enables everything, a comma-separated list is an enable list, `off` keeps only the built-in rules, and `all,-name` turns one rule or feature off.

## Tests

```bash
.venv/bin/python -m pytest            # offline: a scripted local HTTP server stands in for the model
.venv/bin/python -m pytest -m live    # end to end, against a real model from your registry
```

The UI source is in `frontend/` (React, TypeScript, Vite); the built bundle in `src/familiar/server/static` is what runs.

## Acknowledgements

- **KISS Sorcar:** Koushik Sen's paper [KISS Sorcar: A Stupidly-Simple General-Purpose and Software Engineering AI Assistant](https://arxiv.org/abs/2604.23822) and its open-source implementation [ksenxx/kiss_ai](https://github.com/ksenxx/kiss_ai). Familiar's layers, continuing a task through handoff notes, a worktree branch per session, and the starting point for its memory design all come from there.
- **Usage Monitor:** Familiar's Monitor view (context breakdown, token usage and speed charts) takes inspiration from [yuhuan-dev/antigravity-usage-monitor](https://github.com/yuhuan-dev/antigravity-usage-monitor/tree/main).
- **The desktop pets:** all five are drawn after the AI character design sheets that [上善无形](https://space.bilibili.com/4456176) posted on Bilibili. The DeepSeek whale girl also draws on the chibi design sheet in [YunYueSama/codex-deepseek-pet](https://github.com/YunYueSama/codex-deepseek-pet), the six-view sheets in [xiaoweigen/deepseek-dafeiyu-assets](https://github.com/xiaoweigen/deepseek-dafeiyu-assets) and the maid redesign by [ZipZipPipe](https://space.bilibili.com/4168597); the full attribution is in [its NOTICE](assets/pets/deepseek/NOTICE.md). These are unofficial fan adaptations and imply no endorsement by the creators.

## License

[Apache License 2.0](LICENSE). The third-party components bundled with the UI (Monaco, Codicons, React and others) are listed in [NOTICE](NOTICE), with their license texts in [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt). Exception: the desktop pet artwork in `assets/pets/` is not covered by Apache 2.0 — `assets/pets/deepseek` adapts community art under CC BY-NC-SA 4.0 (non-commercial; see [its NOTICE](assets/pets/deepseek/NOTICE.md)), and the other four pets are unofficial fan adaptations of community character design sheets for non-commercial personal use only (see [assets/pets/README.md](assets/pets/README.md)). Leave `assets/pets/` out for commercial use or redistribution; Familiar runs without it.
