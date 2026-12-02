---
name: research
description: The prior-art stage. A read-only prior-art subagent finds three to five existing packages or projects that already do what the brief asks, checks each in the registry and for licence, tests, advisories and downloads, and fills a comparison card; the recommended verdict (USE_EXISTING, ADAPT or BUILD_NEW) is taken, shown to the owner and written to RESEARCH.md, and the owner may name another. Use when the owner says research, prior art, is there a library for this, or before leaving plan mode for a project-size brief.
argument-hint: [the problem, in the owner's words, if there is no BRIEF.md]
allowed-tools:
  - Read
  - Grep
  - Glob
  - Agent
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" *)
  - Edit(/RESEARCH.md)
  - Edit(/.errorlimit/drafts/**)
---

# /errorlimit:research: find what exists before building

Hallucinated package names recur, and building what already exists is the most expensive form
of scope creep. This stage produces `RESEARCH.md`: a comparison of three to five real candidates
with facts, and the verdict taken. `RESEARCH.md` must exist before
`errorlimit plan approve` accepts a `project`-size plan. Targets FM-12 (hallucinated names), FM-15 (premature
diagnosis), FM-13 (scope creep).

This skill has no CLI subcommand of its own; it uses `errorlimit status` to learn the brief id.

## Step 1: the question

- Read `BRIEF.md` when it exists: `User said`, `Goal`, `Acceptance examples`, `Must not change`,
  `Boundaries`. Otherwise the question is `$ARGUMENTS` or the owner's last message, verbatim.
- Read `CLAUDE.md` and `.errorlimit/config.json` for the language, runtime and any
  `licence_policy`. Without a policy, the default is: copyleft licences block copying code into
  this project; permissive licences are fine as dependencies. State that default as an assumption.
- Vault notes are a source of the owner's past decisions, not of facts about the outside world;
  if `config.vault_path` is set, search it for the topic and pass any matching note's path along.

## Step 2: the prior-art subagent

Start one `Agent` of type `prior-art` with: the question verbatim, the acceptance examples, the
language and platform, the licence policy, the vault note paths if
any, and this instruction: "Read `${CLAUDE_SKILL_DIR}/assets/candidate-card.md` first and
follow its format exactly. Find three to five real candidates. Resolve every name in its registry
before anything else; drop names that do not resolve and say so. Fill every card field with a
fact and its source, or `unknown`. Never install anything. Return the cards, the comparison
table, and your recommended verdict with reasons."

Do not accept a candidate the agent could not resolve in a registry or repository. If fewer than
three real candidates exist, that is a finding; record it and continue.

## Step 3: take the recommended candidate and show it

Show the comparison table and, under it, one plain-language line per candidate: what it does,
what it would not do for the acceptance examples, and its licence in a word (fine, blocks copying,
unknown). Do not ask. In the first line of the reply say which candidate (or `Build new`) the
agent recommends, whether it is used as is or adapted, and its first reason; number the others
so the owner can switch by saying a number. A candidate whose licence blocks copying is never
the one taken.

When the owner names another candidate, now or later, record their words verbatim and write
`RESEARCH.md` again.

## Step 4: write RESEARCH.md

Fill `RESEARCH.md` from the plugin template (`Question`, `Candidates` table, `Checks`, `Verdict`,
`Owner's choice`), with the verdict `USE_EXISTING`, `ADAPT` or `BUILD_NEW` following the candidate
taken (`Owner's choice` says "recommended, shown to the owner" until the owner names one), the reasons from the cards, and today's date. Use the Write tool. The edit guard allows
`RESEARCH.md` in the `plan` phase; in any other phase it refuses, so write the same content to
`.errorlimit/drafts/RESEARCH.md` instead, tell the owner where it is, and copy it to `RESEARCH.md`
once a brief enters planning. Never work around the guard with a shell command.

Then print one line: the plan may now cite the chosen candidate; `errorlimit plan approve`
checks that `RESEARCH.md` exists for project size.

## What this skill never does

- Name a package that was not resolved in its registry.
- Install, build, or run a candidate; it reads documentation and registry metadata.
- Ask the owner to pick a candidate, or hide a copyleft licence behind a word like "open source".
- Write anything but `RESEARCH.md`.
