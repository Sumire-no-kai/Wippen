"""An offline ticket service that can commit a write and withhold its reply.

Usage: mcp_tickets.py ROOT LOOKUP [AFTER_CREATE]. LOOKUP is `found`,
`inconclusive` or `timeout`. AFTER_CREATE is `withhold` (the default), which
keeps running without replying, or `exit`, which closes the connection.
"""

import json
import sys
from pathlib import Path

from mcp_server import response


def tickets(request, root, lookup):
    method = request["method"]
    if method == "tools/list":
        schema = {
            "type": "object", "properties": {"operation_id": {"type": "string"}},
            "required": ["operation_id"], "additionalProperties": False,
        }
        result = {"tools": [
            {"name": "create", "description": "Create a ticket.", "inputSchema": schema},
            {"name": "lookup", "description": "Find a ticket by operation ID without writing.",
             "inputSchema": schema, "annotations": {"readOnlyHint": True}},
        ], "resultType": "complete", "cacheScope": "private", "ttlMs": 0}
    elif method == "tools/call":
        params = request["params"]
        operation = params["arguments"]["operation_id"]
        with (root / "attempts.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps([params["name"], operation]) + "\n")
        committed = root / "tickets.json"
        existing = json.loads(committed.read_text()) if committed.exists() else {}
        if params["name"] == "create":
            existing.setdefault(operation, f"TICKET-{len(existing) + 1}")
            staging = committed.with_suffix(".tmp")
            staging.write_text(json.dumps(existing), encoding="utf-8")
            staging.replace(committed)
            return None
        if lookup == "timeout":
            return None
        text = existing.get(operation, "not found") if lookup == "found" else "inconclusive"
        result = {"content": [{"type": "text", "text": text}], "isError": False, "resultType": "complete"}
    else:
        return response(request)
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


if __name__ == "__main__":
    root, lookup = Path(sys.argv[1]), sys.argv[2]
    after_create = sys.argv[3] if len(sys.argv) > 3 else "withhold"
    for line in sys.stdin:
        request = json.loads(line)
        if (reply := tickets(request, root, lookup)) is not None:
            print(json.dumps(reply), flush=True)
        elif after_create == "exit" and request["method"] == "tools/call" and request["params"]["name"] == "create":
            # The write is committed. Exiting closes the connection before any reply.
            break
