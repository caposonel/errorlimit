---
name: status
description: "Show the fixed five-line status card from `errorlimit status`: changed, verified, unverified, open items, next step. Use when the owner asks where things stand, what is done, what is verified, or says status; also the first thing to run after a STATE CONFLICT notice."
allowed-tools:
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" status*)
---

# /errorlimit:status: the card, from the verifier, verbatim

When the owner asks where things stand ("what next",
"where are we"), answer only from `errorlimit status`: run it first,
run no other tool before it, and never answer a status question with more work. In the owner's
past sessions all eleven such questions were answered by running more tools, never by a verified
state.

Run:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" status
```

Print its output exactly as printed, inside a code block. Do not add, rephrase, soften or
summarise anything, and do not say "done", "passing" or "successfully" anywhere outside that
block. The card is generated from `state.json`, `features.json`, `.errorlimit/last_verification.md`
and the review findings, which is the only reason the owner can trust it. Targets FM-2, FM-5,
FM-16.

The five lines (the fixed format named in the standing rules: changed, verified, unverified, open
items, next step) are:

```
Changed:    <files changed since the last commit, with lines added/removed (git), or "nothing uncommitted">
Verified:   <what the verifier recorded and when: tests, hidden tests, type check, lint; or "nothing yet">
Unverified: <files changed after that verification, features not passed, a failed verification; or "nothing">
Open:       <n> open findings | review: <ran> of <total> reviewers ran | drills: <last run> | phase <phase> | brief <id> | features <passed>/<total>
Next:       <the next step from the last PROGRESS.md entry, or the phase's default>
```

Files errorlimit writes itself (`PROGRESS.md`, `features.json`, `.errorlimit/`) are never listed. When
`PROGRESS.md` and `features.json` disagree, a `STATE CONFLICT` line comes before the five lines.

If the command prints "not initialized" or fails because `.errorlimit/config.json` is missing,
say so in one line and point the owner to `/errorlimit:setup-project`. If it prints `STATE CONFLICT`, show it
first and do nothing else until the owner has read it.

When the owner wants details behind a line: findings are shown by `/errorlimit:review`, the ledger is
`PROGRESS.md`, and the verification record is `.errorlimit/last_verification.md`. Open those
read-only; never edit them.
