# errorlimit

Claude Code plugin whose hooks check a session's work. In every project:

- a second reader checks each closing message against what the session read, and holds the turn when a
  source contradicts a statement,
- code the session wrote that nothing uses is noted for its next turn,
- a question that names a recommended option, or one left at the end of a turn, is refused, and the session
  takes that option (a step that cannot be undone can still be asked about),
- before a package install such as `pip install` or `npm install`, each name is looked up on its public
  registry. An unknown or very new package is refused. Not every way to write an install is read.

In a project that has `.errorlimit/config.json` (a file holding `{}` is enough) it also:

- refuses destructive commands typed in Bash, and every PowerShell command, which it cannot read,
- refuses edits to committed tests, to Claude's project settings and to its own files.

It is not a sandbox: a session that sets out to get around it can.

## Install

Needs Claude Code, Python 3 and git.

```
claude plugin marketplace add caposonel/errorlimit
claude plugin install errorlimit@errorlimit
```

If `python3` does not start Python (common on Windows), set `ERRORLIMIT_PYTHON` to your Python's full path.

The second reader uses extra Claude calls at the end of a turn. To turn it off in a project, write
`{"second_reader": false}` to `.claude/draft_rules.json`.

MIT licence.
