"""Minimal local MCP server used by transport tests."""

import json
import os
import sys


TOOL_NAME = "echo"
VERSION = "2026-07-28"
IMAGE_DATA = ("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGMUMgljYGBgYgAD"
              "AAc2AKDFzusaAAAAAElFTkSuQmCC")


def response(message, mode="normal"):
    """Answer one fixture JSON-RPC request with the current protocol."""
    if "id" not in message:
        return None
    method = message["method"]
    if method == "server/discover":
        result = {"supportedVersions": [VERSION], "capabilities": {"tools": {}}, "resultType": "complete"}
    elif method == "tools/list":
        result = {"tools": [{
            "name": TOOL_NAME,
            "description": "Echo a string.",
            "inputSchema": {
                "type": "object", "properties": {"text": {"type": "string"}},
                "required": ["text"], "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True},
        }], "resultType": "complete", "cacheScope": "private", "ttlMs": 0}
    elif method == "tools/call":
        if mode == "crash":
            raise SystemExit(3)
        if mode == "timeout":
            return None
        if os.getenv("ANTHROPIC_API_KEY"):
            raise AssertionError("provider credentials must stay out of stdio")
        result = {"content": [{"type": "text", "text": message["params"]["arguments"]["text"]}],
                  "isError": False, "resultType": "complete"}
        if mode.startswith("image"):
            result["content"].extend([
                {"type": "image", "data": "%%%invalid%%%" if mode == "image-invalid" else IMAGE_DATA,
                 "mimeType": "image/jpeg" if mode == "image-mismatch" else "image/png"},
                {"type": "text", "text": "After the image."},
            ])
            result["isError"] = mode == "image-error"
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Unknown method"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


if __name__ == "__main__":
    behavior = sys.argv[1] if len(sys.argv) > 1 else "normal"
    for line in sys.stdin:
        message = json.loads(line)
        if behavior == "malformed" and message["method"] == "tools/list":
            print("private-malformed-mcp-test-marker", flush=True)
            break
        reply = response(message, behavior)
        if reply is not None:
            print(json.dumps(reply), flush=True)
            if behavior == "crash-idle" and message["method"] == "tools/list":
                raise SystemExit(3)
