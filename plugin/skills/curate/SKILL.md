---
name: curate
description: Clean what agents read. Runs `errorlimit curate scan`, which lists dead paths in the files every session loads (CLAUDE.md, rules, memory, skills) and clutter in this folder (duplicate copies, copy-like names, credential-like files, installers, tool folders), writes them to a y/n sheet, and after the owner's answers sends the "y" items to the Recycle Bin or fixes the line. Never archives, never deletes without a "y". Use when the session card shows a "curation:" line, or the owner says curate, clean up, tidy, duplicates, dead paths, stale memory.
argument-hint: "[--seconds N]"
allowed-tools:
  - Read
  - Edit
  - AskUserQuestion
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" curate scan*)
  - Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" curate keep*)
  - Bash(powershell.exe -NoProfile -Command "Add-Type -AssemblyName Microsoft.VisualBasic*)
---

# /errorlimit:curate

Nothing is archived: each item is deleted or kept. Decisions go on a y/n sheet.

## 1. Scan

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" curate scan --sheet curation-decisions.csv $ARGUMENTS
```

Read only what it prints. Rules written twice: `/errorlimit:rules`.

## 2. Hand over

Tell the owner, one line per group, what it costs: a dead path sends every session to a file that is gone; a
duplicate or old copy gets read and copied as if current; a credential file in a read folder is read with
everything else. Give the sheet's path. Wait for the y/n column.

## 3. Apply the answers

"n" rows are remembered for every folder, so no later scan lists them:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/errorlimit.py" curate keep --sheet curation-decisions.csv
```

Blank rows stay listed. To list a kept item again, delete its line in `~/.claude/curation-keep.txt` (Edit
tool). "y" rows:

- File or folder to the Recycle Bin (folders: `DeleteDirectory`):
  `powershell.exe -NoProfile -Command "Add-Type -AssemblyName Microsoft.VisualBasic; [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile('<full path>','OnlyErrorDialogs','SendToRecycleBin')"`
- Dead path: edit or remove that line in the file named; if it held knowledge, save it to the project's notes first.
- Credential-like file: never open it. Say where it is; move it only where the owner names.
- Tool folder: add it to `.gitignore`.

Then remove the sheet, scan again and report the counts before and after.

