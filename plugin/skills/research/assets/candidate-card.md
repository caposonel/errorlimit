# Candidate card format for /errorlimit:research

Three to five candidates, one card each, then the comparison table. Every cell holds a fact you
found, with where you found it, or the word `unknown`. Nothing is estimated. Package names are
looked up in the registry before anything else: a name that does not resolve is reported as such
and is not a candidate.

## Card

```
### <name>
- source: <repository or package URL>
- registry: <ecosystem>/<package name>, exists: yes|no, first release: <date>, last release: <date>, releases: <n>
- last push: <date of the last commit on the default branch>
- licence: <SPDX id>; copyleft: yes|no|unknown
- tests present: yes|no (<path or CI badge seen>)
- advisories: <count and ids from osv.dev, or none, or unknown>
- downloads: <weekly or monthly count and the source, or unknown>
- summary: <one line, quoted or closely paraphrased from DeepWiki (https://deepwiki.com/<owner>/<repo>) or the README; say which>
- sample output: <what a user sees when it runs on an input like the owner's; quote from docs when available>
- fit with the acceptance examples: <which examples it would satisfy as is, which not>
- risks: <maintenance, size, dependencies, platform (Windows, WSL2), language mismatch>
```

## Comparison table (copied into RESEARCH.md)

| # | Name | Source | Last push | Licence | Tests present | Advisories | Downloads | One-line summary |
|---|------|--------|-----------|---------|---------------|------------|-----------|------------------|

## Verdict block

```
Recommended: USE_EXISTING <name> | ADAPT <name> | BUILD_NEW
Reasons:
1. <fact-based reason citing a card field>
2. ...
What would change the recommendation: <one line>
```

## Where facts come from (search and lookup commands only; never install)

- Registry: `curl -s https://pypi.org/pypi/<name>/json`, `curl -s https://registry.npmjs.org/<name>`,
  `curl -s https://crates.io/api/v1/crates/<name>`, `curl -s "https://proxy.golang.org/<module>/@v/list"`.
- Repository: `gh repo view <owner>/<repo> --json pushedAt,licenseInfo,stargazerCount,description`,
  `gh api repos/<owner>/<repo>/contents/tests` (tests present), `gh search repos <terms> --limit 10`.
- Advisories: `curl -s -X POST https://api.osv.dev/v1/query -d '{"package":{"name":"<name>","ecosystem":"<PyPI|npm|crates.io|Go>"}}'`.
- Downloads: `curl -s https://pypistats.org/api/packages/<name>/recent`,
  `curl -s https://api.npmjs.org/downloads/point/last-week/<name>`.
- Summary: WebFetch of `https://deepwiki.com/<owner>/<repo>` or the README.
- Licence: the registry metadata and the `LICENSE` file; copyleft means GPL, AGPL, LGPL, SSPL,
  EUPL or similar.
