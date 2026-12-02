---
status: draft
brief_id:
size: feature
created:
approved_at:
hash:
---
# Brief

## User said
<!-- The owner's words, verbatim. Filled by `errorlimit brief begin`; never edited. Free-text answers to a fact question are appended as lines starting "Owner added:". -->

## Vocabulary applied
<!-- Quote each vocabulary entry whose term appears in the owner's words: "term: means ... | operations ... | excludes ...". Write "none" if none applies. -->

## Goal
<!-- One concrete story in the owner's words: who does what and sees what when this is done. One short paragraph. -->

## Appetite
<!-- A limit, not an estimate: "one session", "an afternoon", "two days". -->

## Interpretation chosen
<!-- One sentence: the reading the owner selected at the Reading gate. -->

## Interpretations rejected
<!-- One line each: the other story, then its falsifier ("wrong if ..."). -->

## Acceptance examples
<!-- Two or three, in outcome language the owner can recognise. At least one negative (what must NOT happen or must be refused). approved stays "pending" until the list is shown to the owner, then "shown"; "yes" or "no" only for the owner's own words about that example. The ids become features.json entries. -->
### A1
- given:
- when:
- then:
- negative: no
- approved: pending

### A2
- given:
- when:
- then:
- negative: yes
- approved: pending

## Replaces
<!-- Optional. Earlier examples, from features.json, that the owner's words take back: one line each, "- F4-A1: approved: pending". Each is shown to the owner in its stored words and marked "shown"; the owner's own yes or no replaces that. "- none" when the request contradicts no example in force. -->
- none

## Will NOT do
<!-- Non-goals the owner might otherwise expect. One line each. -->

## Must not change
<!-- Behaviour, files or data that must stay exactly as they are. -->

## Boundaries
- Always:
- Ask first:
- Never:  -> hook
<!-- Every Never item is flagged "-> hook" because prose is not enforcement; the integrator turns it into a hook or deny rule. -->

## Assumptions
<!-- Numbered. Translator defaults first. Each tagged [user-said] | [vault:<path>] | [explored:<file>] | [translator default]. -->
Known failures of previous attempts: none
<!-- Optional, from PROGRESS.md, the ledger or the owner: one line per attempt that already failed and why, so the same diagnosis is not tried twice (FM-15). -->
1.  [translator default]

## Open questions
<!-- Deferred to the planner. Each with the default that will be used if unanswered. -->
- Q:  Default:

## Risk flags
<!-- Blast radius (files, systems, people touched); irreversibility; external data or secrets touched; Conflict: lines when vault notes disagree. -->

## Verification plan
<!-- How the owner will see it is done: a command and the output it should print, a screenshot, the running page. -->

## Provenance
<!-- Files and vault notes read. Then: "questions asked: n; answered with default: m; translator defaults: k". The hash line is written by `errorlimit brief finalize`. -->
