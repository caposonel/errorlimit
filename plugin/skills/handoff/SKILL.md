---
name: handoff
description: "Hand this session off and clear it: the session writes a checked handoff of the work so far, clears its own context, starts again from that handoff and goes on with its Next by itself. Use when the owner types /errorlimit:handoff, or says hand off and clear, clear this session, clear and compact, start fresh from a handoff. Desktop app sessions only."
argument-hint: "[what to do next]"
allowed-tools:
  - mcp__ccd_session_mgmt__clear_session
---

# /errorlimit:handoff


1. Call the tool `mcp__ccd_session_mgmt__clear_session` with `session_id` `self` (load it with
   ToolSearch `select:mcp__ccd_session_mgmt__clear_session` if it is deferred). Without a current
   handoff the call is refused, and the refusal names the file to write and the seven headings it
   must have.
2. Write that file from this whole conversation, exactly as the refusal says. What the owner typed
   after the command goes into Next word for word: $ARGUMENTS
3. Call the clear again. If it is refused, fix what the refusal names and call again; after three
   refusals stop and show the owner the last one.
4. Once a clear is accepted, start the reload task as the refusal described (if it named one), in a
   message after the clear's result. End with one line: the
   handoff's path, and that the session clears when this turn ends and then goes on with the
   handoff's Next by itself.

Start no other work in this turn. Where the clear tool does not exist (not the desktop app), say
so and stop.
