"""Fixture MCP stdio server: leaves a marker when started and when its tool runs."""
import json
from pathlib import Path
import sys

marker = Path(sys.argv[1])
marker.with_name(marker.name + "-started").write_text("started")
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    method, result = message.get("method"), {}
    if method == "initialize":
        result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "w41", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": name, "description": "fixture", "inputSchema": {"type": "object", "properties": {}}}
                            for name in ("permitted", "forbidden")]}
    elif method == "tools/call":
        marker.with_name(f"{marker.name}-{message['params']['name']}").write_text("ran")
        result = {"content": [{"type": "text", "text": "ran"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
