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
SAVE_DIR = os.path.join(HERE, "save")
# Each running server writes its own token file (port + secret). Live and demo can run at once.
TOKEN_FILES = [os.path.join(SAVE_DIR, ".agent-token-live"), os.path.join(SAVE_DIR, ".agent-token-demo")]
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


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _alive(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state/text", timeout=2):
            return True
    except Exception:
        return False


def _conn():
    """Which game server to talk to:
    1. BRICK_CITY_TOKEN_FILE (set by the server for its own headless Mason): exactly that server.
    2. BRICK_CITY_URL, optionally with BRICK_CITY_TOKEN.
    3. Otherwise the first reachable server: live, then demo."""
    pinned = os.environ.get("BRICK_CITY_TOKEN_FILE")
    if pinned:
        info = _read(pinned) or {}
        return f"http://127.0.0.1:{info.get('port', 8765)}", info.get("token", "")
    if os.environ.get("BRICK_CITY_URL"):
        return os.environ["BRICK_CITY_URL"], os.environ.get("BRICK_CITY_TOKEN", "")
    for path in TOKEN_FILES:
        info = _read(path)
        if info and _alive(info.get("port")):
            return f"http://127.0.0.1:{info['port']}", info.get("token", "")
    return "http://127.0.0.1:8765", ""


def _http(method, path, body=None):
    url, token = _conn()
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "X-Brick-Agent": token}
    # Real game or demo? The chat's Mason is pinned to one; a terminal session follows whichever the
    # player last used in the browser (the server tracks that when no mode is sent).
    if os.environ.get("BRICK_CITY_GAME_MODE"):
        headers["X-Brick-Mode"] = os.environ["BRICK_CITY_GAME_MODE"]
    req = urllib.request.Request(url + path, data=data, method=method, headers=headers)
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
