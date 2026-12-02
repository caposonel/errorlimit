# tests/hidden/

Hidden tests for the owner and the verifier only. The agent cannot read or edit this folder:
`.claude/settings.json` denies `Read(./tests/hidden/**)` (which also blocks `cat`, `sed`, `tee` and
shell redirections on these paths) and the `pre-bash` hook denies any command mentioning
`tests/hidden`. They run only through `errorlimit verify` (`hidden_test_command`), whose output is
summarised as counts and failing test names.

Keep at least one test per acceptance example here, written from the brief, not from the code.
