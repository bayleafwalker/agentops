#!/usr/bin/env bash
# The exit record carries one valid list of at most 50 sibling transcripts however many
# there are, and a failure while gathering it never fails the hook: a nonzero exit holds up
# the agent's report. Runs against a stand-in auditctl; no real store is touched.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
hook="${AGENTOPS_TEST_HOOK:-$here/../subagent-exit.sh}"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
failed=0
fail() { echo "FAIL: $*" >&2; failed=1; }

cat > "$tmp/auditctl" <<'STUB'
#!/usr/bin/env bash
while (($#)); do
  if [[ "$1" == "--metadata" ]]; then printf '%s\n' "$2" >> "$METADATA_OUT"; fi
  shift
done
STUB
chmod +x "$tmp/auditctl"
export AUDITCTL_BIN="$tmp/auditctl" METADATA_OUT="$tmp/metadata"

for case in 0:0 50:50 51:50 600:50; do
  n="${case%%:*}" want="${case##*:}" dir="$tmp/s${case%%:*}"
  mkdir -p "$dir/parent/subagents"
  : > "$dir/parent.jsonl"
  # Long names, so the listing overflows a pipe buffer the way real session paths do.
  for ((i = 0; i < n; i++)); do
    printf -v name 'agent-%0200d.jsonl' "$i"
    : > "$dir/parent/subagents/$name"
  done
  rm -f "$METADATA_OUT"
  event="$(jq -cn --arg t "$dir/parent.jsonl" --arg c "$dir" '{session_id: "s", agent_id: "none", transcript_path: $t, cwd: $c}')"
  rc=0; bash "$hook" <<<"$event" 2>"$tmp/err" || rc=$?
  ((rc == 0)) || fail "$n siblings: exit $rc: $(cat "$tmp/err")"
  got="$(jq -s -c '[length, (.[0].sibling_transcripts | type), (.[0].sibling_transcripts | length)]' "$METADATA_OUT" 2>/dev/null || echo none)"
  [[ "$got" == "[1,\"array\",$want]" ]] || fail "$n siblings: recorded $got"
done

# A listing that fails after printing: still one record, with an empty list.
mkdir "$tmp/bin"
printf '#!/usr/bin/env bash\necho /x/agent-1.jsonl\nexit 1\n' > "$tmp/bin/find"
chmod +x "$tmp/bin/find"
rm -f "$METADATA_OUT"
rc=0; PATH="$tmp/bin:$PATH" bash "$hook" <<<"$event" 2>/dev/null || rc=$?
((rc == 0)) || fail "failing listing: exit $rc"
[[ "$(jq -c '.sibling_transcripts' "$METADATA_OUT" 2>/dev/null)" == "[]" ]] || fail "failing listing: no empty list recorded"

# A working directory with a space and a quote still names one project.
rm -f "$METADATA_OUT"
bash "$hook" <<<"$(jq -c '.cwd = "/x/my dir'"'"'s"' <<<"$event")" 2>/dev/null || fail "quoted directory: exit $?"
got="$(jq -r '.project' "$METADATA_OUT" 2>/dev/null || true)"
[[ "$got" == "my dir's" ]] || fail "quoted directory: recorded project '$got'"

# An event the hook cannot parse: no record, and it says so without failing.
rc=0; bash "$hook" <<<'not json' 2>"$tmp/err" || rc=$?
((rc == 0)) || fail "unreadable event: exit $rc"
grep -q "exit not recorded" "$tmp/err" || fail "unreadable event: the loss is not reported"

((failed == 0)) || exit 1
echo "ok: one bounded sibling list is recorded, and gathering it never fails the hook"
