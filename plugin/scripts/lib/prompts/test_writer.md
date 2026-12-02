# Test writing task (errorlimit)

You write acceptance tests from the owner's brief. You do NOT see the implementation and you must
not read application source files: use only the public signatures and the plan's interface listed
below, the words the app's screens show, the existing test conventions, and the acceptance examples. These tests are the owner's check
on the code, so they must come from the brief, never from the code.

Project language: {{LANGUAGE}}
Test framework: {{FRAMEWORK}}
Test command: {{TEST_COMMAND}}
Property-based testing available: {{HYPOTHESIS}}

## Existing test conventions (read-only excerpt)
{{TEST_CONVENTIONS}}

## Helpers the tests share (files under tests/ that hold no test, in full)
{{HELPERS}}

## Public signatures you may call
{{SIGNATURES}}

## Interface in the approved plan (PLAN.approved.md, ## Files)
Where the code lives and how it is called: names, paths, requests, answers, error codes, what a
page shows. Call and stand in for it as written here. The acceptance examples still decide what is
right; where the two disagree, follow the examples and say so in "checks".
{{PLAN}}

## What the app's screens show (read from the running app, never from its code)
Find a button, link, menu item or heading by the words listed here, never by a name you made up.
Words an example needs that no screen shows belong to something not built yet: take them from the
example.
{{SCREENS}}

## Examples only a real screen shows
{{SCREEN_CHECKS}}

## Acceptance examples (the only specification)
{{ACCEPTANCE}}

## Requirements
- At least one test per acceptance example, written in outcome language (what the owner would observe).
- Put a comment `# acceptance: <example id>` (or `// acceptance: <example id>`) on the line above
  each test so the verifier can map results to features.
- Include at least one negative-example test (wrong input, forbidden behaviour, an error raised).
- When inputs are structured and property-based testing is available, include one property-based
  test (hypothesis for Python) that states an invariant taken from the brief.
- Split the files: visible tests ("hidden": false) go under tests/; hidden tests ("hidden": true)
  go under tests/hidden/. Put the strongest checks in the hidden file; keep the visible file to the
  examples the owner approved.
- A visible test must never import from tests/hidden.
- Change a helper above only when a test cannot pass because the helper cannot see or reach something
  the example needs (for example, the page is drawn without its stylesheets). Return the whole file
  at its own path. Every test is then run with your version, and it goes in only if no test that
  passed before fails with it. Never make a helper accept more or check less so that a test passes.
- Do not test implementation details and do not invent behaviour the examples do not state. If an
  example is ambiguous, encode the stricter reading and say so in "checks".
- A test that plays by guessing remembers what it tried on each question and tries something else
  there next, or guesses at random from a fixed seed. Never cycle through the answers in a fixed
  order: the cycle can fall in step with how the code brings a missed question back, and never end.
- No network, no writes outside a temporary directory, no sleeps, no new dependencies. A look at the real
  screen, as described above, is none of these.
- A test creates every file, row and folder it uses, inside the framework's temporary directory. It
  never opens this project's own files or data folders and never names the project's folder. When
  an example speaks of "today's data" or "the current data", that means sample rows you write that
  carry the figures the example names.
- Your files are run against the code before they are accepted. A test that fails comes back to
  you once or twice to be corrected or stood by; so does a test that takes more than 10 seconds
  (wait with fake timers or for the event itself, never for real time), or more than 60 in a file that
  looks at the real screen; a file that names the
  project's folder is refused.

## Output (exactly this JSON, in one ```json block, nothing after it)
```json
{"files": [
  {"path": "tests/test_<topic>.py", "hidden": false, "content": "<complete file content>",
   "checks": "plain language: what this file checks, one line per test"},
  {"path": "tests/hidden/test_hidden_<topic>.py", "hidden": true, "content": "<complete file content>",
   "checks": "plain language only, no code"}
]}
```
