#!/usr/bin/env python3
"""Brick City server (Python stdlib only). Runs on your machine or as a Databricks App.

Local:
    python3 server.py            # live mode (real read-only Databricks checks via the CLI)
    python3 server.py --demo     # demo mode (fixtures + dev controls, separate save)
    python3 server.py --port 8765 --no-browser

Databricks App (set by app.yaml):
    BRICK_CITY_MODE=app          # per-player saves in a UC volume, checks run as the signed-in user,
                                 # Mason on a served model

Demo: `--demo` (local) or BRICK_CITY_DEMO=1 (either platform) makes the demo *available* next to the
real game: a toggle switches each player between their real game and their demo game (separate saves).
Without it, only the real game exists.

The platform only changes four things: who the player is, where saves go, how checks reach
Databricks, and which backend powers Mason. Game rules, content and UI are shared.
"""
import argparse
import configparser
import http.cookies
import json
import os
import queue
import re
import secrets
import sys
import threading
import urllib.parse
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import checks
from game import Game, load_journey
from mason import make_mason
from stores import FileStore, VolumeStore, player_file_name

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
SAVE_DIR = os.path.join(HERE, "save")
LOCAL_PLAYER = "local"
MODE_COOKIE = "brick_city_mode"  # "demo" or "live"; set by the demo toggle in the browser
DEFAULT_MODE_WITH_DEMO = "demo"  # when the demo is enabled, first-time visitors start in it


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """Browsers routinely drop connections (page reloads, the demo switch, idle spare connections).
        That's normal, so don't print a traceback for it. Anything else is still reported."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Hub:
    """Fan-out of one player's game events to their open browser tabs (SSE)."""

    def __init__(self):
        self.subs = set()
        self.lock = threading.Lock()

    def publish(self, event):
        with self.lock:
            for q in list(self.subs):
                q.put(event)

    def subscribe(self):
        q = queue.Queue()
        with self.lock:
            self.subs.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)


class Player:
    def __init__(self, game, hub, mason):
        self.game, self.hub, self.mason = game, hub, mason


class Players:
    """(player id, mode) -> (Game, Hub, Mason), created on first request. Each player has a real game
    ("live") and, if the demo is enabled, a separate demo game. Locally there's one player."""

    def __init__(self, cfg, journey):
        self.cfg = cfg
        self.journey = journey
        self.items = {}
        self.last_mode = {}  # player -> mode they last used in the browser (for MCP calls, which carry no cookie)
        self.lock = threading.Lock()

    def _store(self, pid, mode):
        cfg = self.cfg
        if cfg.platform == "local":
            return FileStore(os.path.join(SAVE_DIR, "demo.json" if mode == "demo" else "progress.json"))
        if cfg.store_dir:  # testing override: app mode without a real volume
            return FileStore(os.path.join(cfg.store_dir, mode, player_file_name(pid)))
        return VolumeStore(cfg.volume, pid, mode == "demo")

    def get(self, pid, mode="live"):
        if mode == "demo" and not self.cfg.demo_enabled:
            mode = "live"
        with self.lock:
            p = self.items.get((pid, mode))
            if p is None:
                game = Game(self.journey, self._store(pid, mode), demo=mode == "demo", platform=self.cfg.platform,
                            player=pid if self.cfg.platform == "app" else None)
                hub = Hub()
                game.listeners.append(hub.publish)
                mason = make_mason(game, self.cfg.platform, port=self.cfg.port, save_dir=SAVE_DIR, mode_tag=mode)
                p = self.items[(pid, mode)] = Player(game, hub, mason)
            return p


def list_profiles():
    """Profile names (and whether they're account-level) from ~/.databrickscfg. Never reads tokens."""
    path = os.environ.get("DATABRICKS_CONFIG_FILE", os.path.expanduser("~/.databrickscfg"))
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(path)
    except configparser.Error:
        return []
    out = []
    for name in cp.sections():
        if name == "__settings__":
            continue
        host = cp.get(name, "host", fallback="")
        out.append({"name": name, "account": "accounts." in host or cp.has_option(name, "account_id")})
    if cp.defaults():
        out.insert(0, {"name": "DEFAULT", "account": False})
    return out


def make_handler(cfg, players, agent_token):
    is_app = cfg.platform == "app"

    class H(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=WEB, **kw)

        def end_headers(self):
            if not self.path.startswith("/api/"):
                self.send_header("Cache-Control", "no-cache")  # always pick up edited web files
            super().end_headers()

        def log_message(self, fmt, *args):
            if "/api/" in (args[0] if args else "") and "/api/events" not in args[0]:
                super().log_message(fmt, *args)

        # ---------------------------------------------------------- helpers
        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n))
            except json.JSONDecodeError:
                return {}

        def _sse_start(self, keep_alive=True):
            # The response has no Content-Length, so the only way the browser knows a
            # finite stream (like a chat reply) has ended is the connection closing.
            # Only the endless /api/events stream should be kept alive.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")  # ask proxies not to buffer the stream
            self.send_header("Connection", "keep-alive" if keep_alive else "close")
            self.end_headers()

        def _sse_send(self, obj):
            self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())
            self.wfile.flush()

        def _origin_ok(self):
            """Reject cross-site browser requests to the mutating API."""
            origin = self.headers.get("Origin")
            if not origin:
                return True
            if not is_app:
                return bool(re.match(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$", origin))
            hosts = {self.headers.get("X-Forwarded-Host"), self.headers.get("Host")}
            return urllib.parse.urlsplit(origin).netloc in hosts

        def _mode(self, pid):
            """Which of the player's games this request is for. The browser sends a cookie (set by the
            demo toggle; it also reaches the live-events stream). The local MCP bridge sends a header,
            or follows the mode the player last used in the browser. With the demo enabled, a browser
            that hasn't chosen yet starts in the demo (Demo mode On)."""
            if not cfg.demo_enabled:
                return "live"
            explicit = self.headers.get("X-Brick-Mode")
            if not explicit:
                cookies = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
                if MODE_COOKIE in cookies:
                    explicit = cookies[MODE_COOKIE].value
                    players.last_mode[pid] = "demo" if explicit == "demo" else "live"
            if explicit:
                return "demo" if explicit == "demo" else "live"
            # The MCP bridge (it always sends X-Brick-Agent) follows the browser's last mode.
            if self.headers.get("X-Brick-Agent"):
                return players.last_mode.get(pid, DEFAULT_MODE_WITH_DEMO)
            # A browser with no saved choice yet starts in the demo. (Not recorded as "last mode":
            # cookie-less requests, like the MCP bridge's is-the-server-up probe, mustn't reset it.)
            return DEFAULT_MODE_WITH_DEMO

        def _player(self):
            """The signed-in player's game for this request, or None (after sending 401) if unknown."""
            if not is_app:
                pid = LOCAL_PLAYER
            else:
                pid = (self.headers.get("X-Forwarded-Email") or "").strip().lower()
                if not pid:
                    self._json({"ok": False, "message": "Not signed in (no X-Forwarded-Email from Databricks Apps)."}, 401)
                    return None, None
            return players.get(pid, self._mode(pid)), pid

        def _runner(self, game):
            """How checks reach Databricks for this request."""
            if is_app:
                token = self.headers.get("X-Forwarded-Access-Token")
                return lambda log: checks.rest_runner(token, log)
            profile = game.state["profile"]["workspace"]
            return lambda log: checks.cli_runner(profile, log)

        # ---------------------------------------------------------- GET
        def do_GET(self):
            p = self.path.split("?")[0]
            if not p.startswith("/api/"):
                if p == "/":
                    self.path = "/index.html"
                return super().do_GET()
            pl, pid = self._player()
            if pl is None:
                return
            game = pl.game
            if p == "/api/journey":
                return self._json(game.public_journey())
            if p == "/api/state":
                v = game.view()
                v.update(platform=cfg.platform, player=pid if is_app else None, mason_backend=pl.mason.backend,
                         demo_available=cfg.demo_enabled)
                return self._json(v)
            if p == "/api/state/text":
                return self._json({"text": game.journey_state_summary()})
            if p.startswith("/api/quest/"):
                qid = p.rsplit("/", 1)[-1]
                q = next((x for d in game.public_journey()["districts"] for x in d["quests"] if x["id"] == qid), None)
                return self._json(q or {"ok": False, "message": "unknown quest"}, 200 if q else 404)
            if p == "/api/profiles":
                profiles = [] if is_app else list_profiles()
                return self._json({"profiles": profiles, "platform": cfg.platform, "mason": pl.mason.backend})
            if p == "/api/blueprint":
                done = game.state["completed"]
                cards = [dict(q["blueprint"], quest=q["id"]) for q in game.quests.values()
                         if q.get("blueprint") and q["id"] in done]
                return self._json({"cards": cards})
            if p == "/api/events":
                return self._events(pl.hub)
            self._json({"ok": False, "message": "not found"}, 404)

        def _events(self, hub):
            self._sse_start()
            q = hub.subscribe()
            try:
                self._sse_send({"type": "hello"})
                while True:
                    try:
                        ev = q.get(timeout=20)
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    self._sse_send(ev)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                hub.unsubscribe(q)

        # ---------------------------------------------------------- POST
        def do_POST(self):
            if not self._origin_ok():
                return self._json({"ok": False, "message": "Forbidden origin"}, 403)
            pl, pid = self._player()
            if pl is None:
                return
            game = pl.game
            p = self.path.split("?")[0]
            b = self._body()
            m = re.match(r"^/api/quest/([\w-]+)/(quiz|validate|attest|hint|verdict|evidence)$", p)
            if m:
                qid, action = m.groups()
                if action == "quiz":
                    return self._json(game.submit_quiz(qid, b.get("answers", [])))
                if action == "validate":
                    return self._json(game.validate_cli(qid, runner=self._runner(game)))
                if action == "attest":
                    return self._json(game.attest(qid))
                if action == "evidence":
                    return self._json(game.submit_pasted(qid, b.get("outputs") or {}))
                if action == "hint":
                    return self._json(game.hint(qid))
                if action == "verdict":
                    # Local only: the MCP bridge proves it's Mason with the server's secret. In an app,
                    # Mason's tools run in-process, so this endpoint isn't needed (or exposed).
                    if is_app or self.headers.get("X-Brick-Agent") != agent_token:
                        return self._json({"ok": False, "message": "Verdicts can only come from Mason."}, 403)
                    return self._json(game.submit_verdict(qid, bool(b.get("passed")), b.get("evidence"),
                                                          b.get("facts"), runner=self._runner(game)))
            if p == "/api/profile":
                if is_app:
                    return self._json({"ok": False, "message": "In the Databricks App, checks run as you; no profile needed."}, 400)
                names = {x["name"] for x in list_profiles()}
                for k in ("workspace", "account"):
                    if b.get(k) and b[k] not in names:
                        return self._json({"ok": False, "message": f"Unknown profile '{b[k]}'"}, 400)
                return self._json(game.set_profile(b.get("workspace"), b.get("account")))
            if p == "/api/intro_seen":
                game.set_flag("seen_intro", True)
                return self._json({"ok": True})
            if p == "/api/restart":
                if not b.get("confirm"):
                    return self._json({"ok": False, "message": "Restarting erases progress; send {\"confirm\": true}."}, 400)
                return self._json(game.restart())
            if p == "/api/ignite":
                return self._json(game.ignite())
            if p == "/api/message":  # local Mason (terminal or headless, via MCP) pushes a note to the browser
                if is_app:
                    return self._json({"ok": False, "message": "not available in the app"}, 404)
                pl.hub.publish({"type": "mason", "text": str(b.get("text", ""))[:1000]})
                return self._json({"ok": True})
            if p == "/api/chat":
                return self._chat(pl, game, b)
            if p == "/api/chat/reset":
                game.set_flag("mason_session_id", None)
                game.set_flag("chat", [])
                pl.hub.publish({"type": "state"})
                return self._json({"ok": True})
            if p.startswith("/api/dev/"):
                return self._json(game.dev(p.rsplit("/", 1)[-1], **b))
            self._json({"ok": False, "message": "not found"}, 404)

        def _chat(self, pl, game, b):
            text = str(b.get("text", "")).strip()
            if not text:
                return self._json({"ok": False, "message": "empty"}, 400)
            self._sse_start(keep_alive=False)

            def on_event(ev):
                try:
                    self._sse_send(ev)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            pl.mason.ask(text, b.get("quest"), on_event, runner=self._runner(game),
                         user_token=self.headers.get("X-Forwarded-Access-Token") if is_app else None)

    return H


class Config:
    def __init__(self, args):
        self.platform = "app" if os.environ.get("BRICK_CITY_MODE", "").lower() == "app" else "local"
        # The demo is offered next to the real game (never instead of it).
        self.demo_enabled = args.demo or os.environ.get("BRICK_CITY_DEMO", "").lower() in ("1", "true", "yes")
        if self.platform == "app":
            self.bind = "0.0.0.0"
            self.port = int(os.environ.get("DATABRICKS_APP_PORT", 8000))
            self.volume = os.environ.get("BRICK_CITY_VOLUME", "").strip()
            if self.volume and not self.volume.startswith("/"):
                # An app resource gives the volume's full name (catalog.schema.volume).
                self.volume = "/Volumes/" + "/".join(self.volume.split("."))
            self.store_dir = os.environ.get("BRICK_CITY_STORE_DIR", "").strip()
            if not self.volume and not self.store_dir:
                raise SystemExit("App mode needs BRICK_CITY_VOLUME (a /Volumes/<catalog>/<schema>/<volume> path).")
        else:
            self.bind = "127.0.0.1"
            self.port = args.port
            self.volume = self.store_dir = None


def main():
    ap = argparse.ArgumentParser(description="Brick City: gamified Databricks Starter Journey")
    ap.add_argument("--demo", action="store_true",
                    help="also offer the demo (fixtures + dev controls, separate save), switchable in Settings")
    ap.add_argument("--port", type=int, default=int(os.environ.get("BRICK_CITY_PORT", 8765)))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    cfg = Config(args)

    players = Players(cfg, load_journey(os.path.join(HERE, "content", "journey.json")))
    agent_token = None
    if cfg.platform == "local":
        # Shared secret so only the MCP bridge (Mason) can submit verdicts, not the browser.
        # One server now serves both the real game and the demo, so there's one token file.
        os.makedirs(SAVE_DIR, exist_ok=True)
        agent_token = secrets.token_hex(16)
        token_path = os.path.join(SAVE_DIR, ".agent-token-live")
        with open(token_path, "w") as f:
            f.write(json.dumps({"port": cfg.port, "token": agent_token, "demo_enabled": cfg.demo_enabled}))
        os.chmod(token_path, 0o600)
        stale = os.path.join(SAVE_DIR, ".agent-token-demo")  # from older versions that ran demo as a separate server
        if os.path.exists(stale):
            os.remove(stale)
        mason = players.get(LOCAL_PLAYER).mason.backend  # create the local player up front
    else:
        mason = "served model" if os.environ.get("SERVING_ENDPOINT_NAME") else "scripted fallback"

    srv = Server((cfg.bind, cfg.port), make_handler(cfg, players, agent_token))
    url = f"http://localhost:{cfg.port}"
    where = f"saves: {cfg.store_dir or cfg.volume}" if cfg.platform == "app" else \
        f"saves: {SAVE_DIR}/progress.json" + (" + demo.json" if cfg.demo_enabled else "")
    print(f"🧱 Brick City [{cfg.platform}] running on {cfg.bind}:{cfg.port}"
          f"   demo: {'available (toggle in Settings)' if cfg.demo_enabled else 'off'}")
    print(f"   {where}   mason: {mason}", flush=True)
    if cfg.platform == "local" and not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBrick City sleeps. Progress saved.")


if __name__ == "__main__":
    main()
