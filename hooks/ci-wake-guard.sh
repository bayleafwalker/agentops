#!/usr/bin/env bash
# Codex and Claude Code Stop hook: `agentops ci-wake guard`.
# Blocks a turn that ends on queued or running CI without an `agentops ci-wake` waiter,
# once, and tells the agent how to start one. Reads the native Stop event JSON on stdin;
# writes a block decision on stdout or nothing. It must never hold a session: a missing
# interpreter or script, or any failure, lets the stop go through.
src="$(readlink -f -- "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")"
script="${src%/*}/../scripts/ci_wake.py"
[[ -r "$script" ]] || exit 0
for py in python3 /run/current-system/sw/bin/python3 /usr/bin/python3; do
  if command -v "$py" >/dev/null 2>&1; then
    "$py" "$script" guard 2>/dev/null
    exit 0
  fi
done
exit 0
