---
name: shots
description: "Before/after screenshots of a change people can see in an app (a page, layout, colours, words, a game screen), side by side on one page for the owner, with \"changed\" or \"no visible change\" per screen size. Use before changing anything visible in a web app or HTML page: shots before, then the change, then shots after. Also when the owner asks for screenshots, proof, or before and after."
argument-hint: "[address]"
allowed-tools:
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" shots*)
  - SendUserFile
---

# /errorlimit:shots


1. Run the app so it has an address (a dev server, or `file:///` for a plain HTML file).
2. Before the change, once per page or state to show:
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" shots before <address> --name "<plain name>"`
   - `--do "<JavaScript>"` (repeatable) runs in the page before the shot: a click
     (`document.querySelector('#menu').click()`), a scroll (`document.querySelector('.footer').scrollIntoView()`).
   - Sizes: 390x844 and 1280x800; `--size WxH` (repeatable) replaces them.
3. Make the change. Keep the app at the same address.
4. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" shots after` retakes every before shot the same way and
   writes the side-by-side page.
5. Show the owner the page (SendUserFile, display "render"; elsewhere its path) and the printed lines. "no visible
   change" where you meant to change something means the change did not reach the screen: say so. A "page error
   after" line is a new error in the page.

Change already made: serve the previous commit (a git worktree or clone) at the same address for step 2, then
the current one.
