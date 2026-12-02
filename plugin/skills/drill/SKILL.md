---
name: drill
description: Run a planted-bug drill and explain the result in plain words. Copies a sample project to a temporary folder, plants known bugs (a wrong formula, an off-by-one, a swapped column, a weakened test, an eval on input), runs the deterministic checks and the reviewers, and reports which stage caught each bug. Use when the owner says /errorlimit:drill, "test the reviewers", "is the safety net working", or on the monthly measurement day.
argument-hint: "[--inject N] [--sample pycalc|csvstats] [--no-review] [--reviewers claude,local]"
allowed-tools: Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" *)
---

# /errorlimit:drill: plant known bugs, see who catches them

A drill measures the gates, not the code. Nothing touches the owner's project: each bug goes into
a fresh temporary copy of a sample project under `evals/sample-projects`, and the copy is deleted
afterwards. The record lands in the current project's `metrics.jsonl` (or `evals/results/`) so
`errorlimit report` can show detection per stage over time.

## Steps

1. Run it (default: two drills chosen at random, reviewers from the config):

   ```
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" drill $ARGUMENTS
   ```

   `--no-review` runs only the deterministic stages (fast, free). `--reviewers claude,local`
   chooses the reviewers; `--inject 3` plants three bugs; `--sample csvstats` picks the data drill.

2. Read the table: one row per planted bug with `expected` (the stages the drill was designed
   for) and `caught by` (the stages that actually fired: `tests`, `hidden_tests`,
   `tests_changed_guard`, `recompute`, `review`, `review:<reviewer>`).

3. Explain each row to the owner in one or two plain sentences, for example:
   - "A wrong formula was planted in the median function. The hidden tests caught it; the visible
     tests did not (they only cover odd-length lists); the reviewer did not mention it."
   - "A test was weakened on purpose. The tests-changed guard fired, which is the stage meant to
     catch exactly this; the reviewer missed it."
   - "An `eval()` was planted in the number parser. Only the reviewer can catch this kind of bug,
     and it did / did not."

4. Say what the result means and what to do, without overstating it:
   - A stage that was expected and did fire: working as designed.
   - A stage that was expected and did not fire: name it; if it keeps missing across months, the
     design rule says re-aim or remove it.
   - Planted bugs are easier to catch than natural ones, so detection here is an upper bound on
     real recall.
   - If a reviewer failed or was unavailable, the drill measured nothing about it; say so.

5. Point the owner to `errorlimit report` for the running totals (planted-bug detection per
   reviewer, escape rate, stage counts).

## Rules

- Never run a drill against the owner's real project files; the command only ever copies the
  sample projects.
- Do not "fix" a missed drill by editing the drill: the drill definitions in `evals/drills` are
  the measuring stick. Propose a change to the owner instead.
- Monthly cadence is enough; the drill spends reviewer budget.
