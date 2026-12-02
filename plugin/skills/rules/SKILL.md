---
name: rules
description: Read-only audit of the rules every session loads. Runs `errorlimit rules audit`, which counts the items in ~/.claude/CLAUDE.md, ~/.claude/rules, the project's CLAUDE.md and errorlimit's own session card against a budget of about ten, and lists rules written twice and rules a deny rule already enforces. Explains each numbered candidate in plain words, adds the rules the owner stated in this conversation that are in no file, and changes no rule file until the owner approves items by number. When the owner corrects the same mistake twice, turns it into a check (structure, type, lint, test) and writes a prose rule last. Use when the owner says Claude ignores the rules, asks how many rules are loaded, says rules audit, context audit, context engineering or correct, or repeats a correction.
argument-hint: "[--claude-home PATH]"
allowed-tools:
  - Read
  - AskUserQuestion
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" rules audit*)
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" rules add*)
---

# /errorlimit:rules: count, explain, propose; change nothing unasked

A model follows about five to ten prose rules reliably; past that, rules get skipped, and which
ones is not predictable. A hook can add text to a session but never remove any, so the count only
falls when text is cut, merged or moved in the files. This skill measures the files and hands the
owner a numbered list. Targets FM-4 and FM-16.

## Step 1: run the audit

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" rules audit $ARGUMENTS
```

It is read-only and exits 0. It prints the always-loaded total against the budget, one line per
file (items, characters, whether it loads always or on demand), and the numbered candidates. For
the full lists run it again with `--json`. Report the counts it printed, never your own estimate.

## Step 2: explain in plain words

Say what the total means: how many items load in every session here, how far over the budget
that is, and which files carry most of it. Then one line per kind of candidate:

- **merge**: the same rule is written in two places. Two copies drift apart, and each copy takes
  room a different rule could use.
- **cut**: a deny rule in `settings.json` already blocks the command the item names, so that part
  holds without the sentence. Often only part of the item is covered: say which part, and propose
  shortening rather than removing when the rest still matters.
- **split**: a file is over 200 lines, the size past which Claude Code's own documentation says
  adherence drops.

## Step 3: add what the command cannot see (your judgment; say so)

Mark every item of this step as your reading, not a measurement.

- **Move.** A section that only matters for some work (one language, one tool, one kind of task)
  can live in a rules file with `paths:` or in a skill, which load only when needed. Name the
  section and where it would go.
- **Rules only in chat.** List the standing rules the owner stated in this conversation that are in
  no file, each in the owner's own words. A rule that stays in chat is lost at the next compaction
  or session; a rule in a file is re-read from disk.
- **Conflicts and outdated text** are the job of Claude Code's own `/doctor prompt-audit`. Tell the
  owner to run it; do not redo it here.

## Step 4: one numbered list, then ask

Continue the command's numbering for the items you added. Each line: the action, the file, the
rule quoted, and what the total would be afterwards. Mark the recommended choice where there are
two. Then ask the owner through `AskUserQuestion` which numbers to approve: up to four questions
per call, one group per question, with options such as "all of this group", "none", or "only the
ones I will name". Never ask "is this what you meant?".

## Step 5: apply only what was approved

- A file under `~/.claude` is outside the project: change one approved item at a time and show the
  lines before and after. That folder has no restore point, so never rewrite a whole file.
- The project's `CLAUDE.md` is edited like any project file: one approved item at a time, checked at
  stop.
- An approved rule from chat is saved with `errorlimit rules add "<the rule in the fewest words>"`, which
  works in every phase: it goes under "Owner's rules for this project" in the project's
  `CLAUDE.md` (from a copy under `<main>/.claude/worktrees/`, the main folder's), or with
  `--everywhere` into `~/.claude/rules/owner.md`. It adds one line and never
  the same rule twice. Saving a rule raises the count: say so, and offer a cut beside it.
- Run the audit again and give the new total beside the old one.

## A correction given twice: make the mistake impossible

From pstack's `correct` skill (MIT, Copyright (c) 2026 Lauren Tan; `assets/pstack-LICENSE.txt`).

A mistake class counts once it has happened twice: in this conversation, the commits, reverts,
review findings or the ledger. Fix each class at the highest level that works:

1. Structure: one owner for each piece of state, one supported way for each task; delete the old
   ways and dead code an agent would copy.
2. Types, so the bad state cannot be written. If bad code still runs, a lint or check whose error
   names what to use instead; if the pattern is already common, fail only when a change adds more.
3. A test of the behaviour. Fix or delete a test that still passes when that behaviour breaks.
4. A prose rule last, only for a judgment call: nothing fails when an agent skips it.

One commit per class; prove each new check fails on a real past mistake. Keep a table in the
project's `CLAUDE.md` pairing each rule with what enforces it. A rule already there that nothing
enforces is a repeat: fix it at the highest level in the same change. A rule whose mistake can no
longer happen goes on the Step 4 list as a cut. Reply: each class with its evidence, the level
picked, and why a higher level did not work.

## What this skill never does

- Edit, cut or move a rule the owner did not approve by number.
- Report a count the command did not print.
- Reword a rule the owner wrote; a kept rule keeps the owner's words.
- Call the result "within budget" when the command says it is over.
