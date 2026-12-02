---
name: setup-project
description: Initialize errorlimit in the current project. Runs errorlimit init, detects the test command from pyproject.toml / package.json / go.mod / Cargo.toml, takes the configuration from what it finds (test command) without asking, writes .errorlimit/config.json, and explains in five plain lines what is now enforced. The owner runs it as /errorlimit:setup-project from the project folder; pass --force to rewrite template files that already exist.
argument-hint: "[--force]"
disable-model-invocation: true
allowed-tools:
  - Read
  - Glob
  - Grep
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" *)
  - Bash(python3 -m json.tool *)
---

# Set up errorlimit in this project

You are configuring the error-limiting pipeline for the folder you are in. The owner cannot
read code; speak plainly, ask only the questions below, and never guess a value the owner has
to live with. Arguments passed: `$ARGUMENTS`

Facts gathered before you started (do not re-run this command):

!`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" facts`

Claude Code may add a line such as "Shell cwd was reset to ..." after these facts. That line
comes from Claude Code, not from errorlimit; it is not a fact about the project.

## Step 1: preconditions

1. If the folder is not a git repository, run `git init` there and say so in one line; the
   pipeline keys everything to the repository root.
2. Refuse to continue in the home folder, in `/`, in `/mnt/c` or any folder directly under it, or
   on Windows in a drive root such as `C:\` (Git Bash writes it `/c`) or the user folder itself:
   those are protected roots. Tell the owner to create a project folder instead: under
   `~/projects` in WSL or Linux, or under `Documents\<name>` on Windows.
3. If `.errorlimit/config.json` exists and `$ARGUMENTS` does not contain `--force`, say that
   the project is already initialized, skip `init`, and continue with Step 3 so the owner can
   change answers.
4. If the facts show a phase other than `idle`, stop here, before any question: settings can
   change only in phase idle. Tell the owner the current phase (and its brief, if the facts name
   one), and that they close that task themselves: recording their verdict with
   `errorlimit accept --verdict accept|reject --reason "..."` returns the
   project to idle, and `/errorlimit:status` shows the next step. Then they run
   `/errorlimit:setup-project` again. Never run `accept` or change the phase yourself during setup.

## Step 2: run init

Run exactly:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" init --detect
```

Add `--force` only if the owner passed `--force`. `init` writes `CLAUDE.md`,
`.claude/settings.json` (permission rules), `.claude/vocabulary.md`, `features.json`,
`PROGRESS.md`, `tests/README.md`, `tests/hidden/README.md`, the `.errorlimit/` folder,
`.gitignore` and `.gitattributes` lines; it never overwrites existing files without `--force`.
`--detect` reads the project (Node rigs, `package.json`, pytest, unittest, `go.mod`, `Cargo.toml`)
and prints the detection table of Step 3 with its proposed `test_command`, which it also writes
into a fresh `.errorlimit/config.json`. Read its output. If it fails, show the error verbatim and
stop.

## Step 3: detect the test command (read-only)

Use the facts above plus `Read`/`Glob`. Propose, in this order of evidence:

| Signal | test_command | hidden_test_command |
|---|---|---|
| `pyproject.toml` / `pytest.ini` / `tests/*.py` | `python3 -m pytest -q tests --ignore=tests/hidden` | `python3 -m pytest -q tests/hidden` |
| `package.json` with `vitest` in devDependencies | `npx vitest run tests --exclude tests/hidden` | `npx vitest run tests/hidden` |
| `package.json` with `jest` | `npx jest tests --testPathIgnorePatterns tests/hidden` | `npx jest tests/hidden` |
| `package.json` with another `scripts.test` | that script (`npm test`) | leave empty, say why |
| `go.mod` | `go test ./...` | `go test ./tests/hidden/...` |
| `Cargo.toml` | `cargo test` | leave empty, say why |
| `test/rig.js` or `test/run.js` (a hand-written Node rig: exit 1 on failure, prints `N/M passed`) | `node test/rig.js` (runner `generic-exit-code`: accepted only with a `N/M passed`, `N ok` or `N checks` line and exit 0) | leave empty: the rig has no hidden half; say so |
| `tools/*.js --check` or `--self-test` (project self-checks) | keep the test command above; the first `init --detect` already wrote these checks (and sibling `test/*rig*.js` files), joined with `&&`, as `lint_command` and approved them: confirm them, do not set them again (a changed value with `&&` is refused) | - |
| `test/run.cmd` (a Windows batch file that runs the tests) | Windows-only: show the owner the `node test/<file>.js` equivalent of each file it calls, but do not set it as a command: those files may need a Windows-only runtime, and errorlimit refuses a changed command joined with `&&`. Behaviour seen only in the running program is an owner acceptance event (`errorlimit accept --observation`) | - |
| test files that import `unittest` and no pytest configuration | `python3 -m unittest discover -s tests -p 'test*.py'` | `python3 -m unittest discover -s tests/hidden -p 'test*.py'` |
| nothing | `python3 -m pytest -q tests --ignore=tests/hidden` (the template creates `tests/`); say that the features stay UNVERIFIED until `errorlimit gen-tests` writes the first tests from the brief | `python3 -m pytest -q tests/hidden` |

The visible command must exclude `tests/hidden`; otherwise the visible run executes the hidden
tests and prints their names to Claude (FM-2). The `init --detect` output of Step 2 applies this
table already; confirm it against the files rather than re-deriving it.

Also note optional commands only when the tool is configured in the project: `typecheck_command`
(`mypy .` if `[tool.mypy]` exists, `npx tsc --noEmit` if `tsconfig.json` exists, `go vet ./...`),
`lint_command` (`cargo clippy`). Lint is on by default: the first `init --detect` writes
`npm run lint` when `package.json` has a `lint` script and, for Python when ruff is installed,
`ruff check --isolated --select E9,F --extend-exclude tests/hidden .` (syntax errors and pyflakes
only), or `ruff check --extend-exclude tests/hidden .` when the project has its own ruff rules.
Do not invent tools that are not in the project.

## Step 4: take the defaults and show them (no questions)

Do not ask. Take each value below, then show the two in one numbered list under the five
lines of Step 6 and say the owner changes one by naming its number.

1. **Test command.** The detected command; with no tests yet, the default, and the pipeline
   writes tests from the brief.
2. **Project invariants.** None, unless the project's `CLAUDE.md` already states something that
   must never change whatever the task; copy those lines. Each line becomes one entry of
   `invariants` in the config, and `/errorlimit:brief` pre-fills `Must not change` from them on
   every brief, so the owner states an invariant once.

## Step 5: write the configuration

Map the values to `.errorlimit/config.json` keys:

- `test_command`, `hidden_test_command`, optional `typecheck_command` / `lint_command`
- `invariants`: the lines from item 2 as a JSON list (none leaves `[]`)
- the Claude critics (`review.failing_input` on Sonnet, `review.test_adequacy` on Haiku, advisory)
  stay as `init` wrote them; if the project's config still has the old single reviewer on
  (`review.claude.enabled true`), set it to `false`, since the panel replaces it. Their models are
  fixed and are not settings.
- leave every other key as `init` wrote it

How to write: one `errorlimit config set <key> <value>` per key. It is the only sanctioned write
path: `.errorlimit/config.json` is a protected file for the Edit tool and for shell redirection,
and `config set` itself is allowed only while the phase is `idle` (it is, during setup). Text
values are taken as typed; `true`/`false` and numbers are parsed; unknown keys are refused.
Run each command as written, with errorlimit's full path; do not put that path in a shell variable.
errorlimit's guards and this skill's allowed tools recognise errorlimit only by its full path, so a
command through `"$E"` that mentions `tests/hidden` is refused. Nothing here asks the owner for
permission. errorlimit runs a changed command of its own (`test_command`, `hidden_test_command`,
`typecheck_command`, `lint_command`) only if it is a plain test runner, type checker or linter with no
shell operators and no reach into `tests/hidden`; record exactly the command the owner chose in question 1.

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" config set test_command "python3 -m pytest -q tests --ignore=tests/hidden"
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" config set invariants '["no change may slow the script", "no new dependencies"]'
```

Then:

1. Validate: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" config get` shows the values;
   `python3 -m json.tool .errorlimit/config.json > /dev/null` parses; then
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" status` prints the card.
2. Commit without asking: `git add` the files `init` listed plus `.errorlimit/config.json`, and
   commit with the message `errorlimit: initialize project`. Never use `git add -A`.

## Step 6: say what is now enforced (five lines, the values taken, then stop)

Fill in the real values and print only these five lines, the numbered list of Step 4 and one
closing sentence:

1. Tests are locked: Claude can read and run them but cannot edit anything under `tests/`,
   and "done" is set only by the verifier after `<test_command>` passes.
2. Every stop runs `<test_command>` on changed work. `/errorlimit:brief` adds approved examples and
   hidden tests when the owner asks for one.
3. Destructive commands and protected files are refused by hooks, not by promises: recursive
   deletes on the home or repository root, `git reset --hard`, force pushes, `DROP`/`TRUNCATE`,
   and edits to `BRIEF.md`, `PLAN.approved.md`, `features.json`, `PROGRESS.md`.
4. Every time Claude tries to stop, the tests (and `<typecheck/lint if set>`) run again and the
   change is reviewed blind by a panel that each sees different parts: a Sonnet critic hunting
   failing inputs, a Haiku critic checking the tests (advice only); nothing leaves this PC except
   to Claude itself; a finding counts only once it reproduces, and the summary you read comes from the verifier.
5. Every session starts with the progress card and the rules of its phase; the log is
   `.errorlimit/log.jsonl`; change any of this in `.errorlimit/config.json`.

Closing sentence: "Next: describe your first task with `/errorlimit:brief`."
