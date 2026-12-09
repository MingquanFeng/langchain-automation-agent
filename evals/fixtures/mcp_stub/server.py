"""零依赖 JSON-RPC Stdio MCP 评测桩，仅用于 EVAL-014 隔离验证。"""

from __future__ import annotations

import json
import sys


def _send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        _send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "eval-mcp-stub", "version": "0.1.0"},
            },
        })
    elif method == "tools/list":
        _send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "tools": [{
                    "name": "lookup_code",
                    "description": "查询固定代号对应的内部状态码",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}},
                        "required": ["code"],
                    },
                }],
            },
        })
    elif method == "tools/call":
        params = req.get("params") or {}
        args = params.get("arguments") or {}
        code = str(args.get("code") or "")
        mapping = {"AXU-42": "STATUS-GREEN-42", "AXU-99": "STATUS-AMBER-99"}
        reply = mapping.get(code, f"UNKNOWN:{code}")
        _send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"content": [{"type": "text", "text": reply}]},
        })
