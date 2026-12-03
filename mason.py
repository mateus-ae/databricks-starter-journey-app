"""Mason, the mentor. Three interchangeable backends behind one interface:

- ClaudeCLIMason    (local): runs headless `claude -p` with a fixed session id, so every
                    message continues one conversation (resumable in a terminal with
                    `claude --resume <id>`). Mason gets the Brick City MCP tools plus
                    read-only Databricks CLI commands.
- ServedModelMason  (Databricks App): calls a Claude model served by the workspace and
                    runs Mason's tools itself, in-process, against this player's game.
- ScriptedMason     (fallback): canned lines from the content file.

All of them: ask(text, quest_id, on_event, runner=None, user_token=None).
on_event(dict) receives {type: delta|tool|done|error}.
"""
import json
import os
import shutil
import subprocess
import threading
import uuid

import checks
import dbx

HERE = os.path.dirname(os.path.abspath(__file__))

PERSONA = """You are MASON, Master Builder of Brick City, mentor to the player (the new City Architect).
Brick City is a game that teaches the Databricks Starter Journey
(official docs: https://docs.databricks.com/aws/en/getting-started/starter-journey/).
The Lakehouse that powers the city went dark. The player recovers 7 Brick Relics, one per district,
by completing real Databricks setup steps.

Style: warm, a little theatrical, brief (usually under 120 words). Use city metaphors lightly,
but keep all technical content accurate and concrete (exact UI paths, SQL, CLI commands). Link docs.
Teach Socratically: when asked for help, give a hint first and the full answer only if the player asks.

Rules you must follow:
- You can NEVER grant XP yourself. Rewards come only from the game server.
- To verify a quest, use the brick-city tools: `run_check` for quests with an automatic check, or
  `submit_verdict` for mentor-verified quests. Evidence must include the exact commands you ran and an
  output excerpt. Never invent evidence.
- Use `push_message` to show short celebratory or important notes in the player's browser.
- Use `get_journey_state` or `get_quest` when you need details about progress or a quest."""

CLI_TOOLS_NOTE = """
- Databricks access is READ-ONLY. Only run `databricks ... list/get/me/current/summary` commands, always
  with `--profile <the player's chosen profile>` and `-o json`. Never create, modify, or delete anything.
  If no profile is set, ask the player to pick one in Settings."""

APP_TOOLS_NOTE = """
- You are running inside a Databricks App, in the player's own workspace. To inspect it, use the
  `databricks_read` tool (read-only, runs as the player). Never claim to have changed anything.
- There is NO CLI profile in the app: never tell the player to set one up or run `databricks auth login`.
- Some automatic checks can't run in the app (the app's token lacks a scope). When `run_check` reports
  that, verify with `databricks_read` instead and call `submit_verdict` with the reads as evidence.
  The server accepts that when its own check can't run.
- If you can't see enough yourself, offer the player evidence routes they can run on THEIR machine:
  * For quests with an automatic check: `get_quest` lists `evidence_commands`. Point the player to the
    quest card's "📋 Prove it from your terminal" section, where they paste those outputs and the server
    applies the quest's own rule (best option: full XP, decided by the server, not by you).
  * For any quest: suggest concrete read-only commands or queries they can run locally (CLI with their
    own profile, `databricks account ...` if they have an account login, SQL on system tables such as
    `system.billing.usage` or `system.access.audit`, or what to look for in the UI). When they paste the
    output in the chat, judge it carefully and call `submit_verdict` quoting the relevant excerpt.
  Never ask for tokens, passwords, or secrets, and tell the player to remove any they paste by accident."""

DEMO_NOTE = """
DEMO MODE IS ON: the player is a developer or presenter showing how the game works. There is no real
workspace. Don't inspect Databricks. When asked to verify, narrate what you would check and call
`submit_verdict` with evidence prefixed "[demo]"."""


class MasonBase:
    backend = "base"

    def __init__(self, game):
        self.game = game
        self.busy = threading.Lock()

    def ask(self, text, quest_id, on_event, runner=None, user_token=None):
        """Run one turn (blocking)."""
        if not self.busy.acquire(blocking=False):
            on_event({"type": "error", "text": "Mason is still thinking about your last question…"})
            return
        try:
            self.game.note_chat("user", text)
            try:
                reply = self._reply(text, quest_id, on_event, runner, user_token)
            except Exception as e:  # never leave the chat hanging
                on_event({"type": "error", "text": f"Mason couldn't answer: {e}"})
                reply = None
            if reply:
                self.game.note_chat("mason", reply)
            on_event({"type": "done", "text": reply or ""})
        finally:
            self.busy.release()

    def _context(self, quest_id):
        g = self.game
        ctx = "[Brick City state]\n" + g.journey_state_summary()
        if quest_id and quest_id in g.quests:
            q = g.quests[quest_id]
            ctx += f"\n[Player is looking at quest {quest_id}: {q['title']}]\nObjectives: " + "; ".join(q["objectives"])
            ctx += f"\nVerification: {json.dumps({k: v for k, v in q.get('verify', {}).items() if k != 'quiz'})}"
            ctx += "\nDocs: " + ", ".join(d["url"] for d in q.get("docs", []))
        return ctx

    def _reply(self, text, quest_id, on_event, runner, user_token):
        raise NotImplementedError


# --------------------------------------------------------------------------- scripted fallback

class ScriptedMason(MasonBase):
    backend = "scripted"

    def _reply(self, text, quest_id, on_event, runner, user_token):
        g = self.game
        q = g.quests.get(quest_id) if quest_id else None
        if not q:
            avail = [qid for qid in g.quests if g.quest_status(qid) == "available"]
            q = g.quests[avail[0]] if avail else None
        if not q:
            text = "Every quest is complete, Architect. Head to the Lakehouse Core!"
        else:
            hints = q.get("hints", [])
            text = (f"(Scripted Mason: no AI model is connected.) {' '.join(q['intro'])}\n\n"
                    f"Your objectives: {'; '.join(q['objectives'])}."
                    + (f"\n\nA hint, if you want it: {hints[0]}" if hints else ""))
        on_event({"type": "delta", "text": text})
        return text


# --------------------------------------------------------------------------- local: Claude Code CLI

ALLOWED_TOOLS = [
    "mcp__brick-city",
    "Bash(databricks * list*)",
    "Bash(databricks * get *)",
    "Bash(databricks current-user me*)",
    "Bash(databricks metastores current*)",
    "Bash(databricks metastores summary*)",
    "Bash(databricks pipelines list-pipelines*)",
    "Bash(databricks genie list-spaces*)",
    "Bash(databricks auth profiles*)",
]
DISALLOWED_TOOLS = ["Edit", "Write", "NotebookEdit", "WebSearch"]


class ClaudeCLIMason(MasonBase):
    backend = "claude-cli"

    def __init__(self, game, exe, port, mcp_config_path, token_file, game_mode="live"):
        super().__init__(game)
        self.exe = exe
        self.port = port
        self.mcp_config = mcp_config_path
        # This Mason's MCP bridge is pinned to *this* server (its own token file), so a live and a
        # demo server can run side by side without talking to each other's game.
        os.makedirs(os.path.dirname(mcp_config_path), exist_ok=True)
        with open(mcp_config_path, "w") as f:
            json.dump({"mcpServers": {"brick-city": {
                "command": "python3",
                "args": [os.path.join(HERE, "mcp_server.py")],
                "env": {"BRICK_CITY_TOKEN_FILE": token_file,
                        # one server holds both the real game and the demo; this Mason belongs to one of them
                        "BRICK_CITY_GAME_MODE": game_mode}}}}, f, indent=2)

    def _reply(self, text, quest_id, on_event, runner, user_token):
        sid = self.game.state.get("mason_session_id")
        new_session = not sid
        if new_session:
            sid = str(uuid.uuid4())
        prompt = f"{self._context(quest_id)}\n\n[Player says]\n{text}"
        system = PERSONA + CLI_TOOLS_NOTE + (DEMO_NOTE if self.game.demo else "")
        profile = self.game.state["profile"]["workspace"]
        if profile:
            system += f"\nThe player's workspace profile is `{profile}`."
        cmd = [self.exe, "-p", prompt,
               "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--append-system-prompt", system,
               "--mcp-config", self.mcp_config, "--strict-mcp-config",
               "--allowedTools", *ALLOWED_TOOLS,
               "--disallowedTools", *DISALLOWED_TOOLS]
        cmd += ["--session-id", sid] if new_session else ["--resume", sid]
        try:
            proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, text=True)
        except OSError as e:
            on_event({"type": "error", "text": f"Could not start claude: {e}"})
            return None

        timer = threading.Timer(300, proc.kill)
        timer.start()
        final, streamed = None, []
        try:
            for line in proc.stdout:
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t = msg.get("type")
                if t == "stream_event":
                    ev = msg.get("event", {})
                    if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
                        chunk = ev["delta"]["text"]
                        streamed.append(chunk)
                        on_event({"type": "delta", "text": chunk})
                    elif ev.get("type") == "message_start" and streamed:
                        streamed.append("\n\n")
                        on_event({"type": "delta", "text": "\n\n"})
                elif t == "assistant":
                    for block in msg.get("message", {}).get("content", []):
                        if block.get("type") == "tool_use":
                            on_event({"type": "tool", "name": block.get("name"), "input": block.get("input")})
                elif t == "result":
                    final = msg.get("result")
                    if msg.get("is_error"):
                        on_event({"type": "error", "text": str(final or msg.get("subtype"))})
            proc.wait()
        finally:
            timer.cancel()
        if proc.returncode != 0 and final is None:
            err = proc.stderr.read().strip().splitlines()
            on_event({"type": "error", "text": "Mason couldn't answer: " + (err[-1] if err else f"exit {proc.returncode}")})
            if not new_session and any("session" in e.lower() for e in err):
                self.game.set_flag("mason_session_id", None)  # stale session: start fresh next time
            return None
        if new_session:
            self.game.set_flag("mason_session_id", sid)
            self.game.emit({"type": "state"})
        return "".join(streamed).strip() or final


# --------------------------------------------------------------------------- Databricks App: served model

def _tool_specs():
    """The same tools the MCP bridge offers (single definition in mcp_server.TOOLS), in OpenAI
    function format, plus databricks_read, which replaces Bash access in the app."""
    from mcp_server import TOOLS
    specs = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                "parameters": t["inputSchema"]}} for t in TOOLS]
    specs.append({"type": "function", "function": {
        "name": "databricks_read",
        "description": ("Run ONE read-only Databricks command as the player, in their workspace. "
                        "Allowed commands: " + ", ".join(sorted(checks.REST_COMMANDS)) +
                        ". Pass extra arguments after the command, e.g. 'grants get catalog dev' or 'schemas list dev'."),
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}})
    return specs


def _content_text(content):
    """A served model's message content is either a string (OpenAI style) or a list of blocks
    like [{"type": "text", "text": "..."}] (Claude on Databricks). Return the plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type", "text") == "text":
                parts.append(block.get("text") or "")
        return "\n\n".join(p for p in parts if p)
    return str(content)


class ServedModelMason(MasonBase):
    backend = "served-model"
    MAX_ROUNDS = 8
    HISTORY = 20

    def __init__(self, game, endpoint):
        super().__init__(game)
        self.endpoint = endpoint
        self.tools = _tool_specs()

    def _messages(self, text, quest_id):
        system = PERSONA + APP_TOOLS_NOTE + (DEMO_NOTE if self.game.demo else "")
        msgs = [{"role": "system", "content": system}]
        # Previous turns (text only). The last chat entry is the current user message, added below.
        for m in self.game.state["chat"][-(self.HISTORY + 1):-1]:
            msgs.append({"role": "user" if m["role"] == "user" else "assistant", "content": m["text"]})
        msgs.append({"role": "user", "content": f"{self._context(quest_id)}\n\n[Player says]\n{text}"})
        return msgs

    def _call_tool(self, name, args, runner, user_token):
        g = self.game
        qid = args.get("quest_id")
        if name == "get_journey_state":
            return g.journey_state_summary()
        if name == "get_quest":
            pj = g.public_journey()
            return next((q for d in pj["districts"] for q in d["quests"] if q["id"] == qid), {"ok": False, "message": "unknown quest"})
        if name == "run_check":
            return g.validate_cli(qid, runner=runner)
        if name == "submit_verdict":
            return g.submit_verdict(qid, bool(args.get("passed")), args.get("evidence"), args.get("facts"), runner=runner)
        if name == "give_hint":
            return g.hint(qid)
        if name == "push_message":
            g.emit({"type": "mason", "text": str(args.get("text", ""))[:1000]})
            return {"ok": True}
        if name == "databricks_read":
            if g.demo:
                return {"ok": False, "message": "Demo mode: there's no real workspace to inspect."}
            parts = str(args.get("command", "")).replace("databricks ", "", 1).split()
            log = []
            try:
                data = checks.rest_runner(user_token, log)(parts)
            except checks.CheckError as e:
                return {"ok": False, "message": str(e)}
            out = json.dumps(data)
            return out[:6000] + ("… (truncated)" if len(out) > 6000 else "")
        return {"ok": False, "message": f"unknown tool {name}"}

    def _reply(self, text, quest_id, on_event, runner, user_token):
        msgs = self._messages(text, quest_id)
        path = f"/serving-endpoints/{self.endpoint}/invocations"
        for _ in range(self.MAX_ROUNDS):
            resp = dbx.request("POST", path, dbx.sp_token(), timeout=180,
                               body={"messages": msgs, "tools": self.tools, "max_tokens": 1200})
            msg = (resp.get("choices") or [{}])[0].get("message") or {}
            calls = msg.get("tool_calls") or []
            content = _content_text(msg.get("content"))
            if not calls:
                reply = content.strip()
                if reply:
                    on_event({"type": "delta", "text": reply})
                return reply
            msgs.append({"role": "assistant", "content": content, "tool_calls": calls})
            for c in calls:
                fn = c.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                on_event({"type": "tool", "name": fn.get("name"), "input": args})
                result = self._call_tool(fn.get("name"), args, runner, user_token)
                if isinstance(result, dict):
                    result = json.dumps({k: v for k, v in result.items() if k != "events"})
                msgs.append({"role": "tool", "tool_call_id": c.get("id"), "content": str(result)})
        on_event({"type": "error", "text": "Mason went quiet after too many tool calls."})
        return None


# --------------------------------------------------------------------------- factory

# Where the Claude Code installer puts `claude`. Checked when it isn't on PATH, which happens
# when a terminal's PATH doesn't include ~/.local/bin.
CLAUDE_FALLBACK_PATHS = [os.path.expanduser("~/.local/bin/claude")]


def find_claude():
    exe = shutil.which("claude")
    if exe:
        return exe
    for path in CLAUDE_FALLBACK_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def make_mason(game, platform, port=None, save_dir=None, mode_tag=None):
    """Pick the backend for this platform. Env BRICK_CITY_SCRIPTED=1 forces the scripted one."""
    if os.environ.get("BRICK_CITY_SCRIPTED"):
        return ScriptedMason(game)
    if platform == "app":
        endpoint = os.environ.get("SERVING_ENDPOINT_NAME")
        return ServedModelMason(game, endpoint) if endpoint else ScriptedMason(game)
    exe = find_claude()
    if not exe:
        print("   Mason: `claude` not found on PATH or in ~/.local/bin, so using scripted hints.", flush=True)
        return ScriptedMason(game)
    return ClaudeCLIMason(game, exe, port,
                          os.path.join(save_dir, f"mason-mcp-{mode_tag}.json"),
                          os.path.join(save_dir, ".agent-token-live"), game_mode=mode_tag)
