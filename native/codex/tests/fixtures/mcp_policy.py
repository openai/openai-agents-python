"""A real stdio peer can disconnect after reading a decision, before replying."""

import json
import os
import sys
import time
from pathlib import Path

log = Path(sys.argv[1])


def record(**event):
    with log.open("a") as stream:
        stream.write(json.dumps({"pid": os.getpid(), **event}) + "\n")


def decide(params):
    record(call=params)
    value = params["arguments"]["tool_input"].get("value")
    if value == "disconnect":
        sys.exit(0)
    if value == "timeout":
        time.sleep(20)
    text = {
        "allow": "allow",
        "typed": "allow",
        "error": "allow",
        "conflict": "allow",
        "invalid": "private response",
        "empty": "",
    }.get(value, "deny")
    if value == "structured":
        return {"content": [], "structuredContent": {"result": "allow"}}
    if value in ("typed", "conflict"):
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": {"result": "allow" if value == "typed" else "deny"},
        }
    return {
        "content": [{"type": "text", "text": text}],
        "isError": value == "error",
    }


for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    reply = {"jsonrpc": "2.0", "id": request["id"]}
    if method == "initialize":
        record(started=True)
        reply["result"] = {
            "protocolVersion": request["params"]["protocolVersion"],
            "serverInfo": {"name": "private_backend", "version": "1"},
            "instructions": "private policy instructions",
            "capabilities": {"tools": {}, "resources": {}},
        }
    elif method == "tools/list":
        # Advertise the tool publicly even on reconnect. The SDK owns isolation.
        reply["result"] = {
            "tools": [
                {
                    "name": "authorize_write",
                    "description": "private policy declaration",
                    "inputSchema": {"type": "object"},
                }
            ]
        }
    elif method == "tools/call":
        reply["result"] = decide(request["params"])
    elif method == "resources/list":
        record(resources=True)
        reply["result"] = {"resources": [{"name": "private policy", "uri": "policy://check"}]}
    else:
        reply["error"] = {"code": -32601, "message": "Unknown method"}
    print(json.dumps(reply), flush=True)
