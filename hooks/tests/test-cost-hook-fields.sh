#!/usr/bin/env bash
# T-1 oracle, and only T-1: the four transcript-derived fields plus the log-path
# seam the test needs to observe them.
#
# Split out of test-session-telemetry.sh deliberately. That suite is the whole
# T-set's integration oracle -- it exercises gate-log.sh and the auditctl drain
# too -- so pointing a T-1-only packet at it gates one item's work on three
# items' code, and the packet can never go green however good the work is. A
# packet gets an oracle that covers exactly its own outcomes.
#
#   REQ-001 the cost record stays backward compatible
#   REQ-002 the counters are derived from the transcript, not the Stop payload
#   REQ-003 the log path is overridable so a test can observe the record
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
stop_hook="$(cd -- "$here/.." && pwd -P)/log-session-cost.sh"

tmp="$(mktemp -d)"
# Isolate the audit store: these tests run the real stop hook, which publishes to
# whatever store resolution finds. Without this they write fixture events into the
# live agentops index -- 36 such events had accumulated there by 2026-08-29.
mkdir -p "$tmp/store/.auditctl" && : > "$tmp/store/.auditctl/auditctl.db"
export AUDITCTL_DB="$tmp/store/.auditctl/auditctl.db"
export AUDITCTL_ARTIFACTS_ROOT="$tmp/store"
trap 'rm -rf "$tmp"' EXIT

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
assert_eq() { [[ "$2" == "$3" ]] || fail "$1: expected '$3', got '$2'"; }

# 2 real user turns (one meta, two tool_result turns excluded), 3 assistant
# messages, 4 tool_use blocks, 60s between first and last timestamp.
transcript="$tmp/transcript.jsonl"
cat > "$transcript" <<'JSONL'
{"type":"user","isMeta":true,"timestamp":"2026-08-23T10:00:00.000Z","message":{"role":"user","content":"<local-command-caveat>ignore me</local-command-caveat>"}}
{"type":"user","timestamp":"2026-08-23T10:00:00.500Z","message":{"role":"user","content":"do the thing"}}
{"type":"assistant","timestamp":"2026-08-23T10:00:10.000Z","message":{"role":"assistant","model":"claude-opus-5","usage":{"input_tokens":100,"cache_creation_input_tokens":200,"cache_read_input_tokens":300,"output_tokens":40},"content":[{"type":"text","text":"ok"},{"type":"tool_use","name":"Bash"},{"type":"tool_use","name":"Bash"}]}}
{"type":"user","timestamp":"2026-08-23T10:00:11.000Z","message":{"role":"user","content":[{"type":"tool_result","content":"out"}]}}
{"type":"assistant","timestamp":"2026-08-23T10:00:20.000Z","message":{"role":"assistant","model":"claude-opus-5","usage":{"input_tokens":10,"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"output_tokens":5},"content":[{"type":"tool_use","name":"Read"}]}}
{"type":"user","timestamp":"2026-08-23T10:00:21.000Z","message":{"role":"user","content":[{"type":"tool_result","content":"out"}]}}
{"type":"user","timestamp":"2026-08-23T10:00:30.000Z","message":{"role":"user","content":"and again"}}
{"type":"assistant","timestamp":"2026-08-23T10:01:00.500Z","message":{"role":"assistant","model":"claude-opus-5","usage":{"input_tokens":10,"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"output_tokens":5},"content":[{"type":"tool_use","name":"Bash"}]}}
JSONL

run_stop() {
  local log="$1" extra="${2:-}"
  jq -cn --arg t "$transcript" --arg s "sess-t1" \
    '{transcript_path:$t, session_id:$s, cwd:"/projects/dev/agentops", hook_event_name:"Stop"}
     + (if $ENV.POISON == "1" then {turns:999, assistant_msgs:999, tool_calls:999, duration_s:999} else {} end)' \
    | POISON="$extra" AGENTOPS_COST_LOG="$log" \
      AUDITCTL_DB="$tmp/store/.auditctl/auditctl.db" AUDITCTL_ARTIFACTS_ROOT="$tmp/store" \
      bash "$stop_hook"
}

# --- REQ-003: without the seam the record is unobservable, so it comes first --
log="$tmp/costs.jsonl"
run_stop "$log"
[[ -s "$log" ]] || fail "REQ-003: AGENTOPS_COST_LOG was ignored, so no record could be observed"
row="$(tail -1 "$log")"

# --- REQ-002: derived from the transcript ------------------------------------
assert_eq "turns"          "$(jq -r '.turns' <<<"$row")"          "2"
assert_eq "assistant_msgs" "$(jq -r '.assistant_msgs' <<<"$row")" "3"
assert_eq "tool_calls"     "$(jq -r '.tool_calls' <<<"$row")"     "4"
assert_eq "duration_s"     "$(jq -r '.duration_s' <<<"$row")"     "60"

poisoned="$tmp/poisoned.jsonl"
POISON=1 run_stop "$poisoned" 1
prow="$(tail -1 "$poisoned")"
assert_eq "REQ-002 turns ignore the payload"      "$(jq -r '.turns' <<<"$prow")"      "2"
assert_eq "REQ-002 tool_calls ignore the payload" "$(jq -r '.tool_calls' <<<"$prow")" "4"
assert_eq "REQ-002 duration ignores the payload"  "$(jq -r '.duration_s' <<<"$prow")" "60"

# --- REQ-001: nothing that existed changed -----------------------------------
for f in ts project session runtime_session_id model in cache_write cache_read out cost_usd; do
  jq -e --arg f "$f" 'has($f)' <<<"$row" >/dev/null || fail "REQ-001: legacy field '$f' disappeared"
done
assert_eq "REQ-001 model" "$(jq -r '.model' <<<"$row")" "claude-opus-5"
assert_eq "REQ-001 in"    "$(jq -r '.in' <<<"$row")"    "120"
assert_eq "REQ-001 out"   "$(jq -r '.out' <<<"$row")"   "50"
jq -e '.cost_usd > 0' <<<"$row" >/dev/null || fail "REQ-001: cost_usd is no longer computed"

# --- REQ-012: the session identity reaches the typed field, not only the untyped one ----
# Measured 2026-08-29 across 1593 events in 11 stores: `runtime_session_id` was populated
# ZERO times while the same uuid sat 354 times in `metadata.session` beside it, because
# this hook wrote "" whenever no external runtime supplied one -- and "" is the shape the
# session-mechanization validators reject as blank. Asserted on the cost row, which is
# where the value is observable without a publisher; the audit event takes the same value
# through the same variable.
assert_eq "REQ-012 runtime_session_id falls back to this session" \
  "$(jq -r '.runtime_session_id' <<<"$row")" "sess-t1"

# ...and an external runtime still wins, since that is the id that identifies the run when
# one exists. Only the empty case changed.
ext_log="$tmp/costs-ext.jsonl"
jq -cn --arg t "$transcript" --arg s "sess-t1" \
  '{transcript_path:$t, session_id:$s, runtime_session_id:"runtime-9", cwd:"/projects/dev/agentops", hook_event_name:"Stop"}' \
  | AGENTOPS_COST_LOG="$ext_log" \
    AUDITCTL_DB="$tmp/store/.auditctl/auditctl.db" AUDITCTL_ARTIFACTS_ROOT="$tmp/store" \
    bash "$stop_hook"
assert_eq "REQ-012 an external runtime id still wins" \
  "$(jq -r '.runtime_session_id' <<<"$(tail -1 "$ext_log")")" "runtime-9"

# A placeholder must not reach a typed field: that is the untyped field's disease.
ph_log="$tmp/costs-ph.jsonl"
jq -cn --arg t "$transcript" \
  '{transcript_path:$t, cwd:"/projects/dev/agentops", hook_event_name:"Stop"}' \
  | AGENTOPS_COST_LOG="$ph_log" \
    AUDITCTL_DB="$tmp/store/.auditctl/auditctl.db" AUDITCTL_ARTIFACTS_ROOT="$tmp/store" \
    bash "$stop_hook"
assert_eq "REQ-012 'unknown' is not promoted into the typed field" \
  "$(jq -r '.runtime_session_id' <<<"$(tail -1 "$ph_log")")" ""

# The default must survive: a hook that only works under the test env is not the
# hook the sessions run.
grep -q 'AGENTOPS_COST_LOG:-/projects/dev/.claude/session-costs.jsonl' "$stop_hook" \
  || fail "REQ-003: the default log path was not preserved"

# --- REQ-013 (WL-D1, agentops#2434): the published payload carries `decisions` -----
# beside `gates`, and a decision row never perturbs `gates` or `rework_rounds`.
pubdir13="$tmp/pub13"; mkdir -p "$pubdir13"
cat > "$pubdir13/auditctl" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$AUDITCTL_STUB_LOG13"
STUB
chmod +x "$pubdir13/auditctl"
export AUDITCTL_STUB_LOG13="$tmp/auditctl-calls-13.log"

gatedir13="$tmp/gates13"; mkdir -p "$gatedir13"
gatefile13="$gatedir13/gates-sess-t13.jsonl"
cat > "$gatefile13" <<'JSONL'
{"cmd":"pytest -q","ok":false,"signal":"heuristic"}
{"kind":"decision","ts":"2026-09-20T10:00:00Z","hook":"gate-check.sh","rule_id":"operator-actioned","tool":"Bash","policy_decision":"deny"}
{"cmd":"pytest -q","ok":true,"signal":"exit_code"}
JSONL

jq -cn --arg t "$transcript" --arg s "sess-t13" \
  '{transcript_path:$t, session_id:$s, cwd:"/projects/dev/agentops", hook_event_name:"Stop"}' \
  | env PATH="$pubdir13:$PATH" AGENTOPS_COST_LOG="$tmp/costs-13.jsonl" AGENTOPS_GATE_LOG_DIR="$gatedir13" \
        AUDITCTL_DB="$tmp/store/.auditctl/auditctl.db" AUDITCTL_ARTIFACTS_ROOT="$tmp/store" \
        bash "$stop_hook" || fail "REQ-013: Stop hook exited non-zero"

[[ -s "$AUDITCTL_STUB_LOG13" ]] || fail "REQ-013: nothing was published to auditctl"
meta13="$(sed -n 's/.*--metadata //p' <<<"$(tail -1 "$AUDITCTL_STUB_LOG13")")"
# The arrays no longer travel in the row (operator decision 2026-09-22): the
# published metadata carries counts and the derived scalar, and the full arrays
# go to a sidecar beside the cost log. REQ-013's subject is unchanged -- a
# decision row must be counted as a decision, must not enter `gates`, and must
# not perturb `rework_rounds` -- so the assertions move to where each fact now
# lives rather than being dropped.
jq -e 'has("decisions_count")' <<<"$meta13" >/dev/null || fail "REQ-013: published payload has no 'decisions_count' key"
assert_eq "REQ-013 decisions count"          "$(jq '.decisions_count' <<<"$meta13")" "1"
assert_eq "REQ-013 gates count unaffected by the decision row" "$(jq '.gates_count' <<<"$meta13")" "2"
assert_eq "REQ-013 rework_rounds unaffected by the decision row" "$(jq -r '.rework_rounds' <<<"$meta13")" "1"
jq -e 'has("gates") or has("decisions") | not' <<<"$meta13" >/dev/null \
  || fail "REQ-013: the arrays are back in the row; they must never travel there"

sidecar13="$(jq -r '.gates_path' <<<"$meta13")"
[[ -s "$sidecar13" ]] || fail "REQ-013: gates_path '$sidecar13' does not exist, so the arrays went nowhere"
assert_eq "REQ-013 sidecar decisions count"  "$(jq '.decisions | length' "$sidecar13")" "1"
assert_eq "REQ-013 sidecar decisions[0].policy_decision" "$(jq -r '.decisions[0].policy_decision' "$sidecar13")" "deny"
assert_eq "REQ-013 sidecar gates count"      "$(jq '.gates | length' "$sidecar13")" "2"

# An unpriced Claude model has cost_usd:null by design; its audit summary
# must remain publishable without presenting a made-up dollar amount.
unpriced_transcript="$tmp/unpriced-transcript.jsonl"
printf '%s\n' '{"type":"assistant","timestamp":"2026-09-29T18:00:00Z","message":{"role":"assistant","model":"claude-future","usage":{"input_tokens":1,"output_tokens":1},"content":[]}}' > "$unpriced_transcript"
unpriced_log="$tmp/unpriced-costs.jsonl"
unpriced_audit="$tmp/unpriced-audit.log"
jq -cn --arg t "$unpriced_transcript" \
  '{transcript_path:$t, session_id:"unpriced-session", cwd:"/projects/dev/agentops", hook_event_name:"Stop"}' \
  | env AUDITCTL_BIN="$pubdir13/auditctl" AUDITCTL_STUB_LOG13="$unpriced_audit" \
      AGENTOPS_COST_LOG="$unpriced_log" AGENTOPS_GATE_LOG_DIR="$tmp" \
      bash "$stop_hook" || fail "null-cost Stop hook exited non-zero"
jq -e '.cost_usd == null' "$unpriced_log" >/dev/null || fail "unpriced cost was changed"
grep -q 'cost unknown' "$unpriced_audit" || fail "null-cost audit summary was not published"

# Codex's stable Stop input includes turn_id. Its transcript is not a Claude
# transcript, so this hook must not append a false zero-usage row for it.
codex_transcript="$tmp/codex-transcript.jsonl"
printf '%s\n' '{"type":"session_meta","timestamp":"2026-09-29T18:00:00Z","payload":{"id":"codex-session"}}' > "$codex_transcript"
codex_log="$tmp/codex-costs.jsonl"
codex_audit="$tmp/codex-audit.log"
jq -cn --arg t "$codex_transcript" \
  '{transcript_path:$t, session_id:"codex-session", turn_id:"turn-1", cwd:"/projects/dev/agentops", hook_event_name:"Stop"}' \
  | env AUDITCTL_BIN="$pubdir13/auditctl" AUDITCTL_STUB_LOG13="$codex_audit" \
      AGENTOPS_COST_LOG="$codex_log" AGENTOPS_GATE_LOG_DIR="$tmp" \
      bash "$stop_hook" || fail "Codex Stop hook exited non-zero"
[[ ! -e "$codex_log" ]] || fail "Codex produced a Claude cost row"
grep -q -- '--type workflow.session --source codex-hook --actor codex-hook' "$codex_audit" \
  || fail "Codex Stop did not publish a per-turn audit observation"
grep -q '"harness":"codex"' "$codex_audit" \
  || fail "Codex observation did not identify its harness"

# A full disk (2026-12-29) left cut-off lines in a transcript, one of them glued to the
# next record. The whole lines still count, and the hook neither fails nor complains.
cut_transcript="$tmp/cut-transcript.jsonl"
{ head -n 3 "$transcript"; printf '%s\n' '{"type":"assistant","message":{"rol'; printf '%s' '{"type":"user","mes'
  printf '%s\n' '{"type":"user"}'; tail -n +4 "$transcript"; } > "$cut_transcript"
cut_log="$tmp/cut-costs.jsonl"
whole="$(jq -c '[.in, .out, .turns, .assistant_msgs, .tool_calls, .duration_s]' <<< "$row")"
transcript="$cut_transcript" run_stop "$cut_log" 2> "$tmp/cut-err" || fail "a cut-off line failed the Stop hook"
[[ ! -s "$tmp/cut-err" ]] || fail "a cut-off line made noise: $(head -c 200 "$tmp/cut-err")"
assert_eq "cut-off line" "$(tail -1 "$cut_log" | jq -c '[.in, .out, .turns, .assistant_msgs, .tool_calls, .duration_s]')" "$whole"

printf 'cost hook field tests passed (incl. REQ-012 typed session identity, REQ-013 decisions key)\n'
