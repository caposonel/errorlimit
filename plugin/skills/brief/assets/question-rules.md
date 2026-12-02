# Question rules for /errorlimit:brief

## What is asked and what is not

- A choice you can recommend is not asked. Take the recommended option, show it, go on; the owner
  objects afterwards. This covers the reading of the request, scope, format and every default. The
  question hook refuses a question that carries an option marked `(recommended)`.
- A question is for a fact only the owner has and no file answers: who counts, which folder, which
  date, which amount. If you would mark one option as recommended, it is not such a fact.
- One call of the question tool, at most four questions, after exploration and before the brief
  body is drafted. Never a second call. If an answer opens a new question, it goes under
  `Open questions` with a default; the planner may later send one batch of implementation
  questions to the translator, never to the owner.
- Two to four options per question (the tool allows 2 to 4): the candidates exploration found.
  No option is marked recommended.
- Labels under 60 characters, concrete, using no technical term the owner did not use. The
  `header` field is at most 12 characters (`Senders`, `Folder`, `Period`, `Amount`).
- Never ask what a file can answer. Never ask "is this what you meant?". Never ask the owner to
  judge technical wording. Never repeat a question already answered for this brief: check
  `.errorlimit/drafts/` and the last `PROGRESS.md` entries first.
- Zero questions is the usual round. Say in one line that exploration answered everything.
- A free-text answer typed through `Other` is the owner's words: append it verbatim to
  `User said` as a line starting `Owner added:`.

## What is shown instead of asked

Nothing here is a question; each stands unless the owner objects.

1. Reading: the first line of the reply states the reading taken in one sentence; the other
   readings are numbered under it, each ending with its falsifier ("wrong if ..."). The owner
   switches by saying a number, or stops the work by saying "do not build this".
2. Acceptance examples: one numbered list. Each is recorded `approved: shown`. After an objection,
   take the owner's correction, rewrite that example, re-validate, and show that example once more.
3. Assumptions: one numbered list, translator defaults first and counted.
4. Replaced examples: one numbered list, the earlier example next to what takes its place, each
   recorded `approved: shown`.
5. Finalize: done without asking.

## Language

Plain words. No "leverage", "robust", "ensure", "utilize". The owner cannot read code and should not
need to. When a sentence in the brief is not something the owner said, it is marked `[added]` in
the diff view and tagged in `Assumptions`.
