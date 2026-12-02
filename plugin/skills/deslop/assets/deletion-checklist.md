# Deletion checklist for /errorlimit:deslop

Every candidate names a category from this list, the lines it covers, how many lines go away,
and the evidence that flagged it. A candidate without evidence is not a candidate. The pass is
deletion-first: "replace with something nicer" is not on this list.

| # | Category | How it is detected | Evidence line |
|---|---|---|---|
| 1 | Duplicated block | Clone scan: `jscpd --min-tokens 50 --reporters console <scope>` when installed; otherwise the reviewer greps a distinctive line from each function and reports blocks with ten or more identical lines | `clone: a.py:40-72 == b.py:10-42 (33 lines)` |
| 2 | Dead code: unused import, variable, function, class, parameter | `ruff check --select F401,F811,F841 --output-format concise <scope>` or `pyflakes <scope>`; `vulture <scope> --min-confidence 80`; for JS/TS the project's `eslint` with `no-unused-vars`; otherwise `rg -n "def name|name\(" ` showing one definition and zero calls | `vulture: utils.py:88 unused function '_safe_get' (90% confidence)` |
| 3 | Defensive branch on already-validated data | Reviewer reading: a check (`if x is None`, `isinstance`, `try/except` around a call) whose input was validated at the trust boundary in the same call path; cite both lines | `guard: svc.py:120 re-checks `payload` validated at api.py:33` |
| 4 | Helper or parameter added by a bug fix | `git log --diff-filter=A --format="%h %s" -- <file>` and `git log -S"<name>" --oneline`; a function or flag introduced by a commit whose message says fix, patch, hotfix or workaround, with one caller | `bugfix-helper: added in 3f2a1c "fix null crash", 1 caller` |
| 5 | Leftover from an abandoned attempt | `rg -n "TODO|FIXME|XXX|HACK|old_|_v2|_backup|legacy|deprecated"`; files or functions never referenced; commented-out code blocks of three or more lines | `leftover: parser_v2.py never imported (rg: 0 references)` |
| 6 | Speculative feature not in the brief | Compare public functions, flags, config keys and CLI options against `BRIEF.md` `Goal`, `Acceptance examples` and `Will NOT do`; anything with no acceptance example and no caller outside tests | `speculative: --export-xml flag; no acceptance example; 0 callers` |
| 7 | Wrapper that only forwards | Reviewer reading: a function whose body is a single call to another function with the same arguments | `wrapper: io.py:12 `read_all` -> `read` (same args)` |
| 8 | Abstraction with one implementation | Base class, interface, protocol or factory with exactly one concrete user | `single-impl: base.py:5 `Store` has one subclass` |
| 9 | Re-implementation of a standard library or already-imported function | Reviewer reading plus `rg`: hand-rolled `chunk`, `flatten`, `retry`, `slugify`, `deep_get` next to `itertools`, `functools`, `pathlib`, `textwrap` equivalents | `reimpl: util.py:30 `flatten` == itertools.chain.from_iterable` |
| 10 | Comment that restates the code, or docstring that repeats the signature | Reviewer reading; count lines | `comment: cli.py:14-16 restates the next line` |
| 11 | Error handling that swallows | `rg -n "except[^:]*:\s*(pass|return None|continue)"`; a broad `except` with no log and no re-raise | `swallow: job.py:77 `except Exception: pass`` |
| 12 | Configuration never read | Config keys, environment variables, feature flags with a definition and zero reads (`rg` the key) | `unread-config: settings.py:9 `MAX_RETRY_V1` (0 reads)` |
| 13 | Duplicate test | Tests whose bodies differ only in names, or that assert the same thing on the same input | `dup-test: test_x.py:40 == test_x.py:58` (proposed to the owner; tests are changed only through the test-writer and promote-tests) |

## Never propose

- Deleting validation at a trust boundary: user input, network, files, environment, database
  rows. Only inner re-checks of data already validated on the same path qualify (row 3).
- Deleting a security check, a permission check, an audit log line, or a test, even when it
  looks redundant. Tests go to the owner as a note, not as a deletion the builder applies.
- Deleting anything named in `BRIEF.md` `Must not change`.
- Anything that needs a rewrite to delete. If removing a block requires redesigning its callers,
  it is a brief for later, not a de-slop item.

## Metrics attached to the proposal list

- Lines removed and lines added for the whole proposal (removed must exceed added).
- Clone share before (from the clone scan) when available.
- Per item: the lines, the category number, the evidence line, and the tool or commit that
  produced it.
