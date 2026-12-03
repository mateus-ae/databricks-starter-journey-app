#!/usr/bin/env python3
"""Brick City MCP server (stdio JSON-RPC, stdlib only).

A thin proxy to the running Brick City HTTP server (server.py), so that any
Claude session (the terminal one or Mason's headless one) can read and
advance the game. Game state lives only in server.py.
"""
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, "save", ".agent-token")
PROTOCOL = "2025-06-18"

TOOLS = [
    {"name": "get_journey_state",
     "description": "Get the player's Brick City progress: rank, XP, relics, and the status of every unlocked quest.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_quest",
     "description": "Get a quest's story, objectives, docs links, and how it is verified (cli check, mentor verdict, quiz, attest).",
     "inputSchema": {"type": "object", "properties": {"quest_id": {"type": "string"}}, "required": ["quest_id"]}},
    {"name": "run_check",
     "description": "Ask the game server to run the quest's deterministic read-only Databricks CLI check. On success the server awards XP.",
     "inputSchema": {"type": "object", "properties": {"quest_id": {"type": "string"}}, "required": ["quest_id"]}},
    {"name": "submit_verdict",
     "description": ("Submit a mentor verdict for a quest that needs agent verification. `evidence` MUST include the exact "
                     "read-only commands you ran and an output excerpt (or the player's concrete description). The server "
                     "may re-run its own check and overrule you. Never fabricate evidence."),
     "inputSchema": {"type": "object", "properties": {
         "quest_id": {"type": "string"},
         "passed": {"type": "boolean"},
         "evidence": {"type": "string"},
         "facts": {"type": "object", "description": "Optional structured facts, e.g. {\"terraform\": true}"}},
         "required": ["quest_id", "passed", "evidence"]}},
    {"name": "give_hint",
     "description": "Reveal the next built-in hint for a quest (this counts against the player's solo bonus).",
     "inputSchema": {"type": "object", "properties": {"quest_id": {"type": "string"}}, "required": ["quest_id"]}},
    {"name": "push_message",
     "description": "Show a short message from Mason as a toast in the player's browser.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
]


def _conn():
    info = {}
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE) as f:
            info = json.load(f)
    url = os.environ.get("BRICK_CITY_URL") or f"http://127.0.0.1:{info.get('port', 8765)}"
    return url, info.get("token", "")


def _http(method, path, body=None):
    url, token = _conn()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", "X-Brick-Agent": token})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "message": f"HTTP {e.code}"}
    except urllib.error.URLError:
        return {"ok": False, "message": "Brick City server is not running. Start it with `python3 server.py` (or /brick-city)."}


def call_tool(name, a):
    if name == "get_journey_state":
        r = _http("GET", "/api/state/text")
        return r.get("text") or r.get("message")
    if name == "get_quest":
        return _http("GET", f"/api/quest/{a['quest_id']}")
    if name == "run_check":
        return _http("POST", f"/api/quest/{a['quest_id']}/validate", {})
    if name == "submit_verdict":
        return _http("POST", f"/api/quest/{a['quest_id']}/verdict",
                     {"passed": a.get("passed"), "evidence": a.get("evidence"), "facts": a.get("facts")})
    if name == "give_hint":
        return _http("POST", f"/api/quest/{a['quest_id']}/hint", {})
    if name == "push_message":
        return _http("POST", "/api/message", {"text": a.get("text", "")})
    raise ValueError(f"unknown tool {name}")


def _strip_events(r):
    # Keep tool results compact for the model.
    if isinstance(r, dict):
        r = {k: v for k, v in r.items() if k != "events"}
    return r


def handle(msg):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion", PROTOCOL),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "brick-city", "version": "0.1.0"},
            "instructions": "Brick City game tools. You are Mason, the mentor. Verify quests with run_check or submit_verdict; never claim XP yourself."}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            r = _strip_events(call_tool(params.get("name"), params.get("arguments") or {}))
            text = r if isinstance(r, str) else json.dumps(r, indent=2)
            is_err = isinstance(r, dict) and r.get("ok") is False
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": is_err}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": str(e)}], "isError": True}}
    if mid is None:  # notification
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
