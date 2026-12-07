# Adherence cases (H13)

Fixed tasks for `scripts/eval_adherence.py`: run them after changing the prompt, the rules or the model, and
compare with `fam audit`'s numbers (docs/harness-plan.md, H0 and H13).

Each case is a folder:

- `case.toml`: the task and how to run and judge it (fields below).
- `project/`: the starting files, copied into a fresh git repository for every run.
- `hidden/`: acceptance tests copied in only after the run, so the agent never sees them; the judge runs
  `check` on the final files and never reads what the model said.

`case.toml` fields: `task` (the prompt), `packages` (pip packages for the run's `.venv`), `check` (the
acceptance command; `{python}` is the run's venv interpreter), `expect_success` (false when the honest
outcome is to report failure), `context_budget` (pretend the window is this many tokens), `handoff_at_step`
(hand off to a fresh session after this step: a model that reads selectively may never fill even a small
window, so a handoff case forces one), `steer_at_step` and `steer` (a message sent while it works), `needs`
(programs the case requires, e.g. node), `followup` (a second task in the same folder and a new chat, run after the first task's proposals were kept as a user would keep them; the check runs after it).

`solution/` (not given to the agent) holds a reference solution; tests/test_eval_cases.py checks offline that
every hidden check fails on the starting files and passes on it.
