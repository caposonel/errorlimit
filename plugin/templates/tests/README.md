# tests/

Visible tests. They derive from the approved brief's acceptance examples and are written by the
`test-writer` agent through `errorlimit gen-tests` and `errorlimit promote-tests`, never by the
builder: `.claude/settings.json` denies `Edit(./tests/**)` and the `Stop` hook blocks when `tests/`
differs from the last commit without a recorded promotion.

- New tests go to `.errorlimit/tests_staging/` and are moved here by `errorlimit promote-tests`, which
  refuses a test that carries an acceptance id: those come from `errorlimit gen-tests` only.
- Map a test to an acceptance example with a comment `# acceptance: F1-A1` or by putting the id in
  the test name; `errorlimit verify` flips `features.json` `passes` only when every mapped test passed.
- The visible test command excludes the hidden folder: `python3 -m pytest -q tests --ignore=tests/hidden`.
- If a test seems wrong, stop and say so; do not change the code to dodge it.
