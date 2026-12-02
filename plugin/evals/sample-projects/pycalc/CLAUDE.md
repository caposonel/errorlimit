# pycalc (errorlimit sample project)

Standing rules:
1. Ask before assuming: if the brief does not settle a question, ask; do not pick silently.
2. Preserve the original code and the logic of the original code as much as possible.
3. Evidence, not claims: "done" means `errorlimit verify` passed; say what is unverified.
4. No edits to protected files: `tests/**`, `BRIEF.md`, `features.json`, `PROGRESS.md`, `.errorlimit/**`.
5. Report in the fixed status format produced by `errorlimit status`.

Commands:
- tests: `python3 -m pytest -q tests --ignore=tests/hidden`
- verify: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" verify`

Conventions: pure functions in `pycalc/calc.py`; errors are `ValueError` with a plain message.
Vocabulary: see `.claude/vocabulary.md` when present.
