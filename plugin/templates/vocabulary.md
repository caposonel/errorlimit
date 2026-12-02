# Vocabulary

One page, in my own words. One block per term; a heading may list a few spellings of one term
separated by `/`. The translator (`/errorlimit:brief`) quotes the entry it applies and never
paraphrases the term away; the prompt hook shows the entry the first time one of these words
appears in a session. Replace the examples with phrases from your own past prompts, and add your
own terms at the bottom in the same shape.

## check
- means: look at the thing I named (a log, a file, a module, another codebase) and tell me what is wrong or usable, measured against what I expect it to do. If I did not say what I expect, state the expectation you assumed.
- operations: read-only inspection of the named artefact; an expectation I did not give is assumed and stated, never asked for; a written finding with `file:line` or the log line, the expectation beside what was observed, and a verdict: matches / does not match / cannot tell.
- verify: the finding names the artefact, the expectation and the evidence side by side; `git status` shows nothing edited.
- excludes: editing or "fixing while checking"; running tests as the answer; re-explaining the design; checking something other than what I named.

## fix
- means: make the symptom I described go away, and only that; when I give a value, that value is the acceptance example. Fixes are done one at a time, each checked before moving on to the next.
- operations: reproduce first (a command or a test that shows the symptom, recorded in the ledger); then the smallest change that makes the acceptance example pass; one fix per pass, verified before the next.
- verify: the reproduction fails before and passes after; every other test still passes; the diff touches only what the fix needs.
- excludes: changing other behaviour on the way; changing values I did not name; guessing the cause without a reproduction; saying "fixed" before `errorlimit verify` says so.

## research / look into
- means: find out and tell me; change nothing yet. "Research" also looks outside this codebase (other projects, the web) and compares more than one source; "look into" reads what we have and explains it. Both end in a written verdict with sources: worth adding or not, and why.
- operations: read-only investigation (`/errorlimit:research` for prior art; read-only subagents for comparisons); two or three sources compared when it is research; a written note with the sources, the comparison and a verdict (use existing / adapt / build new / leave be) and the reason.
- verify: the note cites its sources by path or link; `git status` shows no code change; the verdict says what I decide next.
- excludes: edits of any kind; a single-source answer; building a thing I only asked about.

## continue / go ahead
- means: do the next step that is already written down, the one you proposed and I just approved. It approves the recorded next step; it never gives permission to invent new scope.
- operations: read the ledger's `next` entry (the session card shows it) and do exactly that step; when no next step is recorded, take the step you last proposed (else the recommended default in the brief or the rules), state which step you assumed and do it, never asking which one first.
- verify: the step done matches the ledger's `next` line, or the step you stated you assumed; the ledger gains the step and the following `next`.
- excludes: new features, files or scope that no brief names; re-asking a question the rules already answer; continuing past a failing verification.

## done
- means: I did the manual step you asked for (a restart, a test by hand, clearing a log) and I am telling you what I saw, in my words. It is my observation with no evidence attached; it is not a completion signal and it makes no feature pass.
- operations: record it as an owner acceptance: `errorlimit accept --observation "<what I saw>"`; if I did not say what I saw, leave `--observation` out, state that you assumed the step you asked for was done with nothing observed, and go on, never asking what I saw; the verifier still runs; the next step comes from the ledger.
- verify: the ledger and `.errorlimit/last_verification.md` show an `Owner observation` line separate from the machine results; `features.json` changed only through `errorlimit verify`.
- excludes: marking anything as passing because I said "done"; treating "done" as "continue" without recording the observation; asking me to test again before you have looked at the result.

## still / again / same
- means: the symptom you said you fixed is still there: a regression or a fix that never worked. It counts as a correction.
- operations: open a correction entry first (`errorlimit ledger append --phase correction --note "<the symptom in my words>"`); reproduce the symptom with a command or a test before touching code; then fix. The repeated-edit counter is watching: the sixth edit to one file in a task asks for a diagnosis (root cause and the proving test) before you go on.
- verify: the ledger has the correction entry and the reproduction; the fix makes the reproduction pass; the same symptom is not reported a third time.
- excludes: re-explaining why it should have worked; the same edit again; a restart-and-retest instruction offered as the fix ("If it still fails, send me the log" is not a fix).

## de-slop / un-slop / clean up
- means: review the codebase to find over-engineering and things that could be improved, especially common AI-generated-code problems, as a deletion-first pass. "Un-slop" is the same idea for a process: fewer records, no borrowed scratch tools, no copies of one note.
- operations: `/errorlimit:deslop`: a fresh read-only reviewer lists candidate deletions and simplifications (dead code, parallel copies, history-narrating comments, names that lie, defensive branches on validated data, helpers added by bug fixes, leftovers, features no brief asked for), each with the evidence that flagged it; every item that survives the check is applied without asking me, as a separate small change under the normal gates, and I am shown what was removed. For a process, the same list names the records, tools and steps to drop.
- verify: the tests still pass; the change removes more lines than it adds; every applied item has its evidence and was checked by reading the code; behaviour is identical.
- excludes: rewriting working code into another style; adding abstractions, features or "improvements" not on the checked list; touching tests; deleting a validation at a trust boundary or a security check.

## refactor
- means: the same as de-slop: a review for over-engineering and a behaviour-preserving cleanup, deletion first, not a mechanical move of code from one place to another.
- operations: see de-slop; a restructure is listed like any deletion and applied the same way, without asking me.
- verify: see de-slop; behaviour is unchanged, which the existing tests and the acceptance examples show.
- excludes: behaviour changes, API changes, new dependencies, renames for taste, moving code around without removing anything.

## <your term>
- means:
- operations:
- verify:
- excludes:
