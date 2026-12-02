# Ambiguity taxonomy for /errorlimit:brief

Scan the owner's words against every row before drafting anything. For each row write one of:
`resolved by exploration (<file>)`, `resolved by vocabulary (<term>)`, `open: goal-level`,
`open: detail-level (defer to planner with default)`, or `n/a`. Only goal-level items earn a
question or a pair of contrasting interpretations. Rows 1 to 10 are the ten categories of GitHub
Spec Kit's clarify step; rows 11 to 13 are the domain items from the design report.

| # | Category | One-line definition | Typical open item |
|---|---|---|---|
| 1 | Functional scope and behaviour | What it must do, for whom, and what is explicitly out of scope | "make it faster": faster at what, for whom? |
| 2 | Domain and data model | The things involved, how each is identified, its lifecycle states, expected volume | which "users" table; one row per person or per account? |
| 3 | Interaction and UX flow | The critical user journeys, and the error, empty and loading states | what the owner sees when nothing matches |
| 4 | Non-functional quality attributes | Speed, scale, reliability, observability, security and privacy, compliance targets | "handle big files": how big, how fast? |
| 5 | Integration and external dependencies | Outside services and APIs, their failure modes, import/export formats, version assumptions | which API version; what happens when it is down |
| 6 | Edge cases and failure handling | Negative scenarios, rate limits, conflicts such as concurrent edits | duplicate input; failure half-way through |
| 7 | Constraints and trade-offs | Technical constraints (language, storage, hosting) and alternatives already rejected | must it stay pure Python; may a dependency be added |
| 8 | Terminology and consistency | Canonical glossary terms versus avoided synonyms; words with a vocabulary entry | "check", "refactor", "clean up" |
| 9 | Completion signals | Testable acceptance criteria; a measurable definition of done | how the owner will see it is done |
| 10 | Miscellaneous and placeholders | TODO markers, unresolved decisions, adjectives ("robust", "intuitive") without a number | "make it nicer" |
| 11 | Data target and metric | For data tasks: the prediction or report target, the unit of analysis, the metric and its direction | accuracy or recall; per row or per customer |
| 12 | Math missing variable | For calculations: the quantity asked for, the known inputs, the unknown that must be supplied or assumed | the discount rate nobody stated |
| 13 | Code target object and blast radius | For code: which object (file, function, table, page) is meant when more than one plausible match exists; how many places a change touches; what cannot be undone | three functions named `export`; a migration that drops a column |

## Rules

- Exploration first. A row settled by reading a file is not a question; cite the file in `Assumptions` as `explored:<file>`.
- Goal-level changes what gets built; detail-level changes how. Only goal-level items go to the owner now. Detail items go to `Open questions` with the default the planner will use.
- More than one plausible object in the repository for a named thing (row 13) is always goal-level.
- An adjective without a number (row 10) becomes an acceptance example with a number when exploration gives a sensible default; otherwise it becomes a question whose recommended option is that default.
- Row 8: when a word has a vocabulary entry, quote the entry under `Vocabulary applied` and use the owner's word everywhere. Never replace it with a synonym.
- Write the finished scan to `.errorlimit/drafts/ambiguities.md` (one line per row) so it survives compaction. Show the owner only the count of open goal-level items.
