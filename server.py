#!/usr/bin/env python3
"""Brick City local server (Python stdlib only).

    python3 server.py            # live mode (real read-only Databricks checks)
    python3 server.py --demo     # demo mode (fixtures + dev controls, separate save)
    python3 server.py --port 8765 --no-browser
"""
import argparse
import configparser
import json
import os
import queue
import re
import secrets
import threading
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from game import Game
from mason import Mason

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")


class Hub:
    """Fan-out of game events to SSE subscribers."""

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


def make_handler(game, mason, hub, agent_token):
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
            self.send_header("Connection", "keep-alive" if keep_alive else "close")
            self.end_headers()

        def _sse_send(self, obj):
            self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())
            self.wfile.flush()

        def _local_only(self):
            # Mutating API is only for this machine; reject cross-site browser requests.
            origin = self.headers.get("Origin")
            if origin and not re.match(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$", origin):
                self._json({"ok": False, "message": "Forbidden origin"}, 403)
                return False
            return True

        # ---------------------------------------------------------- GET
        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/api/journey":
                return self._json(game.public_journey())
            if p == "/api/state":
                return self._json(game.view())
            if p == "/api/state/text":
                return self._json({"text": game.journey_state_summary()})
            if p.startswith("/api/quest/"):
                qid = p.rsplit("/", 1)[-1]
                q = next((x for x in game.public_journey()["districts"] for x in x["quests"] if x["id"] == qid), None)
                return self._json(q or {"ok": False, "message": "unknown quest"}, 200 if q else 404)
            if p == "/api/profiles":
                return self._json({"profiles": list_profiles(), "mason": mason.available})
            if p == "/api/blueprint":
                done = game.state["completed"]
                cards = [dict(q["blueprint"], quest=q["id"]) for q in game.quests.values()
                         if q.get("blueprint") and q["id"] in done]
                return self._json({"cards": cards})
            if p == "/api/events":
                return self._events()
            if p == "/":
                self.path = "/index.html"
            return super().do_GET()

        def _events(self):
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
            if not self._local_only():
                return
            p = self.path.split("?")[0]
            b = self._body()
            m = re.match(r"^/api/quest/([\w-]+)/(quiz|validate|attest|hint|verdict)$", p)
            if m:
                qid, action = m.groups()
                if action == "quiz":
                    return self._json(game.submit_quiz(qid, b.get("answers", [])))
                if action == "validate":
                    return self._json(game.validate_cli(qid))
                if action == "attest":
                    return self._json(game.attest(qid))
                if action == "hint":
                    return self._json(game.hint(qid))
                if action == "verdict":
                    if self.headers.get("X-Brick-Agent") != agent_token:
                        return self._json({"ok": False, "message": "Verdicts can only come from Mason (MCP)."}, 403)
                    return self._json(game.submit_verdict(qid, bool(b.get("passed")), b.get("evidence"), b.get("facts")))
            if p == "/api/profile":
                names = {x["name"] for x in list_profiles()}
                for k in ("workspace", "account"):
                    if b.get(k) and b[k] not in names:
                        return self._json({"ok": False, "message": f"Unknown profile '{b[k]}'"}, 400)
                return self._json(game.set_profile(b.get("workspace"), b.get("account")))
            if p == "/api/intro_seen":
                game.set_flag("seen_intro", True)
                return self._json({"ok": True})
            if p == "/api/ignite":
                return self._json(game.ignite())
            if p == "/api/message":  # Mason (terminal or headless) pushes a note to the browser
                text = str(b.get("text", ""))[:1000]
                hub.publish({"type": "mason", "text": text})
                return self._json({"ok": True})
            if p == "/api/chat":
                return self._chat(b)
            if p == "/api/chat/reset":
                game.set_flag("mason_session_id", None)
                game.set_flag("chat", [])
                hub.publish({"type": "state"})
                return self._json({"ok": True})
            if p.startswith("/api/dev/"):
                return self._json(game.dev(p.rsplit("/", 1)[-1], **b))
            self._json({"ok": False, "message": "not found"}, 404)

        def _chat(self, b):
            text = str(b.get("text", "")).strip()
            if not text:
                return self._json({"ok": False, "message": "empty"}, 400)
            self._sse_start(keep_alive=False)

            def on_event(ev):
                try:
                    self._sse_send(ev)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            mason.ask(text, b.get("quest"), on_event)

    return H


def main():
    ap = argparse.ArgumentParser(description="Brick City: gamified Databricks Starter Journey")
    ap.add_argument("--demo", action="store_true", help="demo/dev mode: fixtures + dev controls + separate save")
    ap.add_argument("--port", type=int, default=int(os.environ.get("BRICK_CITY_PORT", 8765)))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    save = os.path.join(HERE, "save", "demo.json" if args.demo else "progress.json")
    game = Game(os.path.join(HERE, "content", "journey.json"), save, demo=args.demo)
    hub = Hub()
    game.listeners.append(hub.publish)
    mason = Mason(game, args.port)
    # Shared secret so only the MCP bridge (Mason) can submit verdicts, not the browser.
    agent_token = secrets.token_hex(16)
    token_path = os.path.join(HERE, "save", ".agent-token")
    with open(token_path, "w") as f:
        f.write(json.dumps({"port": args.port, "token": agent_token, "demo": args.demo}))
    os.chmod(token_path, 0o600)

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(game, mason, hub, agent_token))
    srv.daemon_threads = True
    url = f"http://localhost:{args.port}"
    print(f"🧱 Brick City {'[DEMO] ' if args.demo else ''}running at {url}")
    print(f"   save: {save}   mason: {'claude CLI' if mason.available else 'scripted fallback'}")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBrick City sleeps. Progress saved.")


if __name__ == "__main__":
    main()
