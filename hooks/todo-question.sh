#!/usr/bin/env bash
# Claude Code PostToolUse hook: tell a running session that the user asked about an entry it raised.
#
# `agentops todo listen` leaves one line for the session, without the user's text. This passes it on once.
# Without such a line it ends after one look at a file, so it can run after every tool. Subagents share the id
# of their session and are left out: the line is for the session itself. It never fails the tool.
set -uo pipefail

told="${XDG_STATE_HOME:-$HOME/.local/state}/agentops/todo/told"
[[ -d "$told" ]] || exit 0
id="${CLAUDE_CODE_SESSION_ID:-}"
[[ "$id" =~ ^[0-9A-Za-z][0-9A-Za-z-]{7,63}$ && -f "$told/$id" ]] || exit 0
command -v jq >/dev/null 2>&1 || exit 0
[[ -z "$(jq -r '.agent_id // ""' 2>/dev/null)" ]] || exit 0

mine="$told/$id.$$"
mv -- "$told/$id" "$mine" 2>/dev/null || exit 0  # of two hooks at once only one gets it
jq -Rsc '{hookSpecificOutput: {hookEventName: "PostToolUse", additionalContext: .[0:600]}}' <"$mine"
rm -f -- "$mine"
exit 0
