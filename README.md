# errorlimit

Claude Code plugin for people who direct a coding agent but cannot review its code. It refuses
destructive commands, protects tests, and counts work as done only when the tests pass.

## Install

Needs Claude Code and Python 3.

```
claude plugin marketplace add caposonel/errorlimit
claude plugin install errorlimit@errorlimit
```

Then type `/errorlimit:setup-project` in a project. If `python3` does not start Python (common on
Windows), set `ERRORLIMIT_PYTHON` to your Python's full path.

The second reader at each stop uses extra Claude calls. To turn it off in a project, write
`{"second_reader": ""}` to `.claude/draft_rules.json`.

MIT licence.
