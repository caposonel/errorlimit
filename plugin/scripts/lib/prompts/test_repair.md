{{TASK}}

# Repair round {{ROUND}} of {{ROUNDS}} (this replaces the output section above)

You already wrote the tests for the task above. Before any of them is accepted they were run against
the code in a scratch copy of the project, and the ones listed below failed or were refused. You
still do not see the implementation and must not read application source files. Accepted tests can
never be edited again, so a wrong test has to be put right now; a helper can be changed.

For each failing test decide one of two things:

- The test is wrong: it assumed something neither the acceptance examples nor the public signatures
  state, it used data it did not create itself, or it has a mistake of its own. Return the whole
  file, corrected.
- The test is right, and the message shows that the code does not do what the example says. Leave
  the test exactly as it is and list it under "stand_by" with one plain-language sentence for the
  owner: which example the code breaks and what the code did instead.

Rules:
- Never change what a test expects only so that it passes. A test that states what the example says
  stays, also when it fails.
- Every example a file covered keeps at least one test; a file that drops one is not taken.
- A refused file was not kept. Write it again without what the reason names.
- Return only files you changed. Files not listed below passed and are kept as they are.
- A test marked "accepted earlier" passes without your files and fails with them, so a helper you
  changed or added broke it. Put the helper right; that test cannot be changed or stood by.

## Your files that have a failing test
{{FILES}}

## Helpers you changed or added (the helpers as they were are in the task above)
{{HELPERS}}

## What failed (the test, then the test runner's message)
{{FAILURES}}

## Output (exactly this JSON, in one ```json block, nothing after it)
```json
{"files": [
  {"path": "<the same path>", "hidden": false, "content": "<complete corrected file>",
   "checks": "plain language: what this file checks, one line per test"}
 ],
 "stand_by": [
  {"path": "<the file>", "test": "<the test's name>", "why": "plain language, no code"}
 ]}
```
