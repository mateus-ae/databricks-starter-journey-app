"""Mason, the mentor: a bridge to a headless Claude Code session.

The browser chat calls `ask()`. We run `claude -p` with a fixed session id, so
every message continues the same conversation, and the player can continue it
in the terminal with `claude --resume <id>`. Mason gets the Brick City MCP tools
plus read-only Databricks CLI commands. If `claude` isn't available, a scripted
fallback answers from the content file.
"""
import json
import os
import shutil
import subprocess
import threading
import uuid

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
- To verify a quest, use the brick-city MCP tools: `run_check` for quests with an automatic check, or
  `submit_verdict` for mentor-verified quests. Evidence must include the exact commands you ran and an
  output excerpt. Never invent evidence.
- Databricks access is READ-ONLY. Only run `databricks ... list/get/me/current/summary` commands, always
  with `--profile <the player's chosen profile>` and `-o json`. Never create, modify, or delete anything.
  If no profile is set, ask the player to pick one in Settings.
- Use `push_message` to show short celebratory or important notes in the player's browser.
- Use `get_journey_state` or `get_quest` when you need details about progress or a quest."""

DEMO_NOTE = """
DEMO MODE IS ON: the player is a developer or presenter showing how the game works. There is no real
workspace. Don't run Databricks commands. When asked to verify, narrate what you would check and call
`submit_verdict` with evidence prefixed "[demo]"."""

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


class Mason:
    def __init__(self, game, port):
        self.game = game
        self.port = port
        self.busy = threading.Lock()
        self.exe = None if os.environ.get("BRICK_CITY_SCRIPTED") else shutil.which("claude")
        self.mcp_config = os.path.join(os.path.dirname(game.save_path), "mason-mcp.json")
        os.makedirs(os.path.dirname(self.mcp_config), exist_ok=True)
        with open(self.mcp_config, "w") as f:
            json.dump({"mcpServers": {"brick-city": {
                "command": "python3",
                "args": [os.path.join(HERE, "mcp_server.py")],
                "env": {"BRICK_CITY_URL": f"http://127.0.0.1:{port}"}}}}, f, indent=2)

    @property
    def available(self):
        return bool(self.exe)

    def _context(self, quest_id):
        g = self.game
        ctx = "[Brick City state]\n" + g.journey_state_summary()
        if quest_id and quest_id in g.quests:
            q = g.quests[quest_id]
            ctx += f"\n[Player is looking at quest {quest_id}: {q['title']}]\nObjectives: " + "; ".join(q["objectives"])
            ctx += f"\nVerification: {json.dumps({k: v for k, v in q.get('verify', {}).items() if k != 'quiz'})}"
            ctx += "\nDocs: " + ", ".join(d["url"] for d in q.get("docs", []))
        return ctx

    def ask(self, text, quest_id, on_event):
        """Run one turn. on_event(dict) gets {type: delta|tool|done|error}. Blocking."""
        if not self.busy.acquire(blocking=False):
            on_event({"type": "error", "text": "Mason is still thinking about your last question…"})
            return
        try:
            self.game.note_chat("user", text)
            reply = self._ask_claude(text, quest_id, on_event) if self.exe else self._scripted(quest_id, on_event)
            if reply:
                self.game.note_chat("mason", reply)
            on_event({"type": "done", "text": reply or ""})
        finally:
            self.busy.release()

    def _ask_claude(self, text, quest_id, on_event):
        sid = self.game.state.get("mason_session_id")
        new_session = not sid
        if new_session:
            sid = str(uuid.uuid4())
        prompt = f"{self._context(quest_id)}\n\n[Player says]\n{text}"
        system = PERSONA + (DEMO_NOTE if self.game.demo else "")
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
        env = dict(os.environ, BRICK_CITY_URL=f"http://127.0.0.1:{self.port}")
        try:
            proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, text=True, env=env)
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

    def _scripted(self, quest_id, on_event):
        g = self.game
        q = g.quests.get(quest_id) if quest_id else None
        if not q:
            avail = [qid for qid in g.quests if g.quest_status(qid) == "available"]
            q = g.quests[avail[0]] if avail else None
        if not q:
            text = "Every quest is complete, Architect. Head to the Lakehouse Core!"
        else:
            hints = q.get("hints", [])
            text = (f"(Scripted Mason: Claude CLI not found.) {' '.join(q['intro'])}\n\n"
                    f"Your objectives: {'; '.join(q['objectives'])}."
                    + (f"\n\nA hint, if you want it: {hints[0]}" if hints else ""))
        on_event({"type": "delta", "text": text})
        return text
