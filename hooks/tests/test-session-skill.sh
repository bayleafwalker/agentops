#!/usr/bin/env bash
# The wrapper preserves event bytes, resolves CLI fallbacks and never denies a tool.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
task_tmp=$(mktemp -d)
trap 'rm -rf -- "$task_tmp"' EXIT
mkdir -p "$task_tmp/repo/hooks" "$task_tmp/repo/bin" "$task_tmp/path"
cp "$here/../session-skill.sh" "$task_tmp/repo/hooks/session-skill.sh"
chmod +x "$task_tmp/repo/hooks/session-skill.sh"
cat > "$task_tmp/path/agentops" <<'CLI'
#!/usr/bin/env bash
printf '%s\n' "$@" > "$TASK_ARGS"
cat > "$TASK_EVENT"
exit "${TASK_EXIT:-0}"
CLI
chmod +x "$task_tmp/path/agentops"
export TASK_ARGS="$task_tmp/args" TASK_EVENT="$task_tmp/event"
printf '{"tool_name":"Skill","tool_input":{"skill":"sprint-resume"}}\n' > "$task_tmp/input"
PATH="$task_tmp/path:$PATH" "$task_tmp/repo/hooks/session-skill.sh" < "$task_tmp/input"
printf 'session-binding\n--record-skill\n' > "$task_tmp/expected-args"
cmp "$task_tmp/expected-args" "$TASK_ARGS"
cmp "$task_tmp/input" "$TASK_EVENT"
# The Stop and SubagentStop hooks hand the same bytes to the transcript scan. Neither may
# fail or print when the scan fails, and a Codex event never starts one.
printf 'session-binding\n--scan-skills\n' > "$task_tmp/expected-scan"
for hook in log-session-cost.sh subagent-exit.sh; do
  cp "$here/../$hook" "$task_tmp/repo/hooks/$hook"
  rm -f "$TASK_ARGS" "$TASK_EVENT"
  printf '{"session_id":"s","transcript_path":"%s/none.jsonl"}' "$task_tmp" > "$task_tmp/stop"
  out="$(TASK_EXIT=17 PATH="$task_tmp/path:$PATH" AGENTOPS_COST_LOG="$task_tmp/cost" \
    AGENTOPS_GATE_LOG_DIR="$task_tmp" "$task_tmp/repo/hooks/$hook" < "$task_tmp/stop")"
  [[ -z "$out" ]]
  # Both hooks start the scan detached.
  for ((i = 0; i < 100; i++)); do cmp -s "$task_tmp/stop" "$TASK_EVENT" && break; sleep 0.1; done
  cmp "$task_tmp/expected-scan" "$TASK_ARGS"
  cmp "$task_tmp/stop" "$TASK_EVENT"
  rm -f "$TASK_ARGS" "$TASK_EVENT"
  printf '{"session_id":"","turn_id":"t"}' | PATH="$task_tmp/path:$PATH" \
    AGENTOPS_COST_LOG="$task_tmp/cost" "$task_tmp/repo/hooks/$hook"
  [[ ! -e "$TASK_ARGS" ]]
done
# A slow scan holds up neither the turn, its cost record nor the subagent's report.
cat > "$task_tmp/repo/hooks/session-skill.sh.slow" <<'SLOW'
#!/usr/bin/env bash
sleep 20
SLOW
chmod +x "$task_tmp/repo/hooks/session-skill.sh.slow"
mv "$task_tmp/repo/hooks/session-skill.sh" "$task_tmp/real-skill-hook"
mv "$task_tmp/repo/hooks/session-skill.sh.slow" "$task_tmp/repo/hooks/session-skill.sh"
out="$(PATH="$task_tmp/path:$PATH" timeout 10 "$task_tmp/repo/hooks/subagent-exit.sh" < "$task_tmp/stop")"
[[ -z "$out" ]]
printf '{"type":"assistant","message":{"id":"m","model":"claude-opus-4-8","usage":{"input_tokens":1,"output_tokens":1}}}\n' > "$task_tmp/s.jsonl"
for transcript in s none; do
  rm -f "$task_tmp/cost"
  out="$(printf '{"session_id":"s","transcript_path":"%s/%s.jsonl"}' "$task_tmp" "$transcript" |
    PATH="$task_tmp/path:$PATH" AGENTOPS_COST_LOG="$task_tmp/cost" AGENTOPS_GATE_LOG_DIR="$task_tmp" \
      timeout 10 "$task_tmp/repo/hooks/log-session-cost.sh")"
  [[ -z "$out" ]]
  [[ "$(wc -l < "$task_tmp/cost")" -eq 1 ]]
done
mv "$task_tmp/real-skill-hook" "$task_tmp/repo/hooks/session-skill.sh"
# A failed recorder remains observational.
TASK_EXIT=17 PATH="$task_tmp/path:$PATH" "$task_tmp/repo/hooks/session-skill.sh" < "$task_tmp/input"
# Isolate PATH while retaining the wrapper and stub's required system tools.
ln -s "$(command -v bash)" "$task_tmp/path/bash"
ln -s "$(command -v cat)" "$task_tmp/path/cat"
ln -s "$(command -v readlink)" "$task_tmp/path/readlink"
mv "$task_tmp/path/agentops" "$task_tmp/repo/bin/agentops"
PATH="$task_tmp/path" "$task_tmp/repo/hooks/session-skill.sh" < "$task_tmp/input"
cmp "$task_tmp/input" "$TASK_EVENT"
# A symlinked hook still finds its own repository CLI.
ln -s "$task_tmp/repo/hooks/session-skill.sh" "$task_tmp/path/skill-hook"
PATH="$task_tmp/path" "$task_tmp/path/skill-hook" < "$task_tmp/input"
cmp "$task_tmp/input" "$TASK_EVENT"
rm "$task_tmp/repo/bin/agentops" "$TASK_ARGS" "$TASK_EVENT"
PATH="$task_tmp/path" "$task_tmp/repo/hooks/session-skill.sh" < "$task_tmp/input"
[[ ! -e "$TASK_ARGS" && ! -e "$TASK_EVENT" ]]
printf 'session skill wrapper tests passed\n'
