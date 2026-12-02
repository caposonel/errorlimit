---
name: deslop
description: Deletion-first review pass by a fresh read-only reviewer. Lists candidate deletions and simplifications (duplicates, dead code, defensive branches on validated data, bug-fix helpers, leftovers, speculative features) each with the metric or evidence that flagged it, each checked by reading the code; every item that survives the check is applied without asking the owner, as a separate small change under the normal gates, and the owner is shown what was removed. Use when the owner says de-slop, deslop, refactor, clean up, simplify, or remove over-engineering.
argument-hint: [paths or "whole project"]
allowed-tools:
  - Read
  - Grep
  - Glob
  - Agent
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" *)
  - Bash(git log *)
  - Bash(git diff *)
  - Bash(git status *)
  - Bash(rg *)
  - Bash(command -v *)
  - Edit(/.errorlimit/drafts/**)
---

# /errorlimit:deslop: find what to delete, check it, then delete it

The owner's words "de-slop" and "refactor" both mean this pass (see `.claude/vocabulary.md`):
review the code for over-engineering and common AI-generated-code problems, deletion first. A
reviewer that rewrites working code turns it into failing code, so this pass proposes removals and
simplifications, never redesigns. Targets FM-11 (over-engineering and slop), FM-13 (scope creep),
FM-9 (reviewer bias).

The CLI is `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py"`, written below as
`errorlimit`.

## Step 1: scope and state

- In an errorlimit project run `errorlimit status`. De-slop runs when the phase is `idle` or
  `accept`; in `build` or `verify` it waits until the current brief is accepted (say so and stop).
  Outside one, skip this.
- The Stop hook asks for a whole-project pass once 1,000 lines of code were added since the last
  one. The last one is the newest
  `candidates.json` here or the newest commit whose subject starts with `de-slop` or `deslop`, so
  start the commit of applied items that way.
- Scope otherwise: the paths in `$ARGUMENTS`; if none, the files changed since the last review
  (`git diff --stat <last_review_commit>..HEAD`, from `errorlimit status`); if there is no such
  commit, the whole project. List the files and their line counts, then split them into slices of
  at most 1,500 lines (one reviewer each in step 4). A reviewer given about 6,000 lines read 10
  files in 20 s and found 1 item; given 1,500 it read every file.
- Create `.errorlimit/drafts/deslop/<slug>/` (outside an errorlimit project, `errorlimit-deslop/<slug>/`
  in the system temp folder) where `<slug>` is today's date and the scope name.

## Step 2: mechanical evidence (read-only commands, each guarded)

For each tool, check `command -v <tool>` first and skip it with a one-line note when absent.
Save each output under `.errorlimit/drafts/deslop/<slug>/evidence/`:

- Always, nothing to install: `errorlimit unused <scope>` (top-level code nothing uses, unused
  Python imports, copied 8-line blocks).
- Clones: `jscpd --min-tokens 50 --reporters console <scope>`.
- Unused symbols: `ruff check --select F401,F811,F841 --output-format concise <scope>`, or
  `pyflakes <scope>`; `vulture <scope> --min-confidence 80`; the project's `eslint` for JS/TS.
- Complexity: `radon cc -s -n C <scope>` when installed.
- Bug-fix helpers: `git log --diff-filter=A --format="%h %s" -- <scope>` and
  `git log --oneline -i --grep="fix" -- <scope>`.
- Leftovers and swallowed errors: the `rg` patterns in
  `${CLAUDE_SKILL_DIR}/assets/deletion-checklist.md`.
- Volume: `git diff --stat` of the scope since the last review commit, when there is one.

No tool output is a finding by itself; it is evidence the reviewer must confirm by reading.

## Step 3: the packet

Write `.errorlimit/drafts/deslop/<slug>/packet.md` containing: the scope file list; the `Goal`,
`Acceptance examples`, `Will NOT do` and `Must not change` sections of `BRIEF.md` when it exists
(for the "speculative feature" and "never propose" rules); the list of evidence files; and the
path of the deletion checklist. The packet never contains this session's conversation.

## Step 4: fresh, read-only reviewers, one per slice

Write one packet per slice (step 3, with that slice's files as the scope). Start one `Agent` of
type `reviewer` (it has Read, Grep and Glob only) per slice, all in one message, with this prompt
and nothing from this conversation:

"De-slop mode. Read `<packet path>` and `<checklist path>` first. Then read every file in your
scope in full, every line; a skim is a failed review. Grep the whole code tree for callers before
proposing. Propose deletions and simplifications only, from the categories in the checklist, each
confirmed by reading the code, each with the evidence line and the exact lines removed. Never
propose a rewrite, a rename, a new abstraction or a style change. Never propose anything under the
checklist's Never propose list. Output one JSON object only: `{"files_read": [{"path": ...,
"last_line_read": N}], "findings": [...]}`; for each finding `severity` is `delete` or `simplify`,
`claim` starts with the category number and name, `location` is `path:start-end`, `reproduction`
is `{"type": "command", "content": "<the evidence command or git commit>"}`, `lines_removed` and
`lines_added` are integers, and `confidence` is your confidence that removing it changes no
behaviour, from 0 to 1."

A slice whose `files_read` misses a scope file or stops before its last line is run once more; if
it fails again, name the files not reviewed. Save all slices to
`.errorlimit/drafts/deslop/<slug>/candidates.json` as one `{"files_read", "findings"}` object.
Check each finding yourself (open the lines, rerun its grep) and drop any item without evidence,
any item whose location you cannot open, and any item under Never propose; say how many were
dropped and why.

## Step 5: apply every checked item, without asking

Every item left after the check in step 4 is applied. Never ask the
owner which items to apply.

- Delete exactly each item's lines, item by item, touching nothing else.
- Never touch `tests/`; a duplicate test goes in the report as a note for the test-writer.
- Run the project's test command once. If a test fails, undo items one at a time, last applied
  first, rerunning the tests, until they pass; each undone item is reported with the failing test.
  The Stop hook verifies as usual.
- Then `git diff --stat`: lines removed must exceed lines added. If they do not, undo the items
  that add more lines than they remove and report them.
- Save what was applied and what was undone, with the reason, to
  `.errorlimit/drafts/deslop/<slug>/decisions.json`. Start the commit subject with `de-slop`.

## Step 6: tell the owner what was removed

A numbered list in plain words, ordered by lines removed, one line each:

`#3 Deleted the helper `_safe_get` in utils.py lines 40-58 (19 lines). Added by the fix "null
crash" in commit 3f2a1c, called from one place, reported unused by vulture at 90%.`

Then the totals (items, lines removed, lines added, clone share when known), the items dropped in
step 4 and the items undone in step 5, each with its reason.

## What this skill never does

- Rewrite, rename or restyle working code; it deletes or simplifies checked items only.
- Treat a tool's output as a finding without the reviewer reading the code.
- Let the reviewer see this conversation, or write files.
- Delete validation at a trust boundary, a security or permission check, or a test.
- Apply an item the check in step 4 dropped.
- Ask the owner which items to apply.
