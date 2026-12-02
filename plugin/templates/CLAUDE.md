# Project rules

## Standing rules

1. Evidence, not claims. "Done", "passing" and "fixed" are facts the verifier computes
   (`errorlimit verify`), never sentences you write. Show the command and its output; label
   anything unverified as unverified. If a test seems wrong, stop and say so; do not change the code
   to dodge it.

## Commands

- Tests, type check and lint: the commands in `.errorlimit/config.json` (`errorlimit config get` prints them);
  `errorlimit verify` runs them
