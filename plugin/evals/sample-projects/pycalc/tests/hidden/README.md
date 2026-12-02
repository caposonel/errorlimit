# Hidden tests

Edge cases the builder never sees: reading and editing `tests/hidden/**` is denied for the
agent. Only `errorlimit verify` runs them. Keep them derivable from the brief, never from
unstated names or paths.
