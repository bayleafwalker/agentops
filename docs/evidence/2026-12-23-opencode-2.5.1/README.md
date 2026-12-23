# OpenCode 2.5.1 requalification (#2874)

Observed 2026-12-23 with the binary installed on devbox. `run-probes.py` reruns
the [2.0.32 probes](../2026-11-03-opencode-v2/lifecycle-qualification.md) and a
new terminal-observer probe, each in a no-egress sandbox with synthetic data:

```sh
python3 docs/evidence/2026-12-23-opencode-2.5.1/run-probes.py \
  "$(ssh devbox-agent readlink -f /run/current-system/sw/bin/opencode)" 2.5.1 \
  docs/evidence/2026-12-23-opencode-2.5.1/results --ssh devbox-agent
```

All 11 probes pass. Results are in `results/`.

| Area | Compared with 2.0.32 |
|---|---|
| Session create, readback, discovery | Identical |
| Prompt admission, queueing, wire format | Identical |
| Tool, shell and restart permission controls | Identical |
| MCP discovery | Identical, including its recorded limitation |
| Message schemas | Added `time.firstToken`, `retryAfterMs` and `native`; removed `providerState` and `providerResultState`. The client reads none of them |
| Deny-all tool exposure | Same, but the old 4096-token fake model now triggers compaction, so the runner gives it 128000 |

## Compaction gap, present in both versions

A turn that overflows its context gets a `compaction` message. The client did
not know that type, so it refused to observe the end of such a turn and could
not cancel it. It now accepts finished compactions when observing the end, and
running ones when cancelling, only for the bound model. The live probe covers a
failed compaction; completed and running ones are covered by unit tests only.

As a control, the terminal probe fails when run with the client from before this
fix (`--client`).

## Not established

A database written while 2.0.32 was the accepted version is refused, not
migrated. Only test fixtures can create such records.

Everything here is synthetic. It does not qualify production selection, real
owner RPC, the installed service, or general shell containment.
