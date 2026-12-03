"""Game engine: progression, unlocking, XP, relics, achievements.

The engine is the single source of truth for rewards. Nothing else (the UI or
Mason the agent) can grant XP directly. They can only submit proofs, and the
engine checks them.
"""
import copy
import json
import threading
import time

import checks


def load_journey(path):
    with open(path) as f:
        return json.load(f)

SOLO_BONUS = 0.2
PERFECT_QUIZ_BONUS = 0.1
ATTEST_MULT = 0.5
POLISHED_TIERS = {"verified", "evidence", "mentor", "quiz", "dev"}  # "evidence" = pasted terminal output


def default_state(demo):
    return {
        "version": 1,
        "demo": demo,
        "profile": {"workspace": None, "account": None},
        "xp": 0,
        "completed": {},        # qid -> {tier, xp, at, evidence, facts}
        "hints_used": {},       # qid -> int
        "fails": {},            # qid -> int
        "solo_streak": 0,
        "perfect_quizzes": 0,
        "chats": 0,
        "flags": {},
        "achievements": [],     # ids in unlock order
        "finale": False,
        "mason_session_id": None,
        "chat": [],             # [{role, text, at}]
        "dev": {"unlock_all": False, "gating": True},
        "seen_intro": False,
    }


class Game:
    """One player's game. `journey` is the shared content dict; `store` is where this
    player's state is saved (a FileStore locally, a VolumeStore in a Databricks App)."""

    def __init__(self, journey, store, demo=False, platform="local", player=None):
        self.journey = journey  # read-only, shared between players
        self.store = store
        self.demo = demo
        self.platform = platform  # "local" or "app"; only changes what Mason is told
        self.player = player      # the signed-in email in an app (used to bind pasted evidence)
        self.lock = threading.RLock()
        self.listeners = []
        self.quests = {}
        self.quest_district = {}
        for d in self.journey["districts"]:
            for q in d["quests"]:
                self.quests[q["id"]] = q
                self.quest_district[q["id"]] = d
        self.state = self._load()

    # ------------------------------------------------------------------ persistence
    def _load(self):
        s = self.store.load()
        base = default_state(self.demo)
        if s:
            base.update(s)
            base["demo"] = self.demo
        return base

    def save(self):
        self.store.save(self.state)

    def emit(self, event):
        event.setdefault("at", time.time())
        for fn in list(self.listeners):
            fn(event)

    # ------------------------------------------------------------------ structure
    def steps(self, district):
        """Group quests into steps. Consecutive quests that share a `branch` form one crossroads step."""
        out = []
        for q in district["quests"]:
            b = q.get("branch")
            if b and out and out[-1][0].get("branch") == b:
                out[-1].append(q)
            else:
                out.append([q])
        return out

    def _done(self, qid):
        return qid in self.state["completed"]

    def _step_done(self, step):
        return any(self._done(q["id"]) for q in step)

    def district_index(self, did):
        return next(i for i, d in enumerate(self.journey["districts"]) if d["id"] == did)

    def district_unlocked(self, district):
        if self.state["dev"]["unlock_all"]:
            return True
        i = self.district_index(district["id"])
        if i == 0:
            return True
        prev = self.journey["districts"][i - 1]
        return self._done(prev["quests"][-1]["id"])  # previous trial

    def quest_status(self, qid):
        if self._done(qid):
            return "complete"
        d = self.quest_district[qid]
        if not self.district_unlocked(d):
            return "locked"
        if not self.state["dev"]["gating"]:
            return "available"
        for step in self.steps(d):
            if any(q["id"] == qid for q in step):
                return "available"
            if not self._step_done(step):
                return "locked"
        return "locked"

    def relic_state(self, district):
        trial = district["quests"][-1]["id"]
        if not self._done(trial):
            return "missing"
        tiers = [self.state["completed"][q["id"]]["tier"] for q in district["quests"] if self._done(q["id"])]
        return "polished" if all(t in POLISHED_TIERS for t in tiers) else "cracked"

    def rank(self):
        ranks = self.journey["ranks"]
        if self.state["finale"]:
            return ranks[-1]
        cur = ranks[0]
        for r in ranks:
            if r.get("xp") is not None and self.state["xp"] >= r["xp"]:
                cur = r
        return cur

    def next_rank(self):
        ranks = self.journey["ranks"]
        cur = self.rank()
        i = ranks.index(cur)
        return ranks[i + 1] if i + 1 < len(ranks) else None

    # ------------------------------------------------------------------ views
    def public_journey(self):
        """Journey content without quiz answers (the browser must not see them)."""
        j = copy.deepcopy(self.journey)
        for d in j["districts"]:
            for q in d["quests"]:
                for item in q.get("verify", {}).get("quiz", []):
                    item.pop("answer", None)
                    item.pop("explain", None)
                q["hint_count"] = len(q.pop("hints", []))
                cli = q.get("verify", {}).get("cli")
                if cli:
                    q["evidence_commands"] = checks.evidence_commands(cli)
        return j

    def view(self):
        with self.lock:
            s = self.state
            districts = []
            for d in self.journey["districts"]:
                quests = {q["id"]: {"status": self.quest_status(q["id"]),
                                    "completion": {k: v for k, v in s["completed"].get(q["id"], {}).items() if k != "evidence"} or None,
                                    "evidence": (s["completed"].get(q["id"]) or {}).get("evidence"),
                                    "hints_used": s["hints_used"].get(q["id"], 0)}
                          for q in d["quests"]}
                done = sum(1 for q in d["quests"] if self._done(q["id"]))
                unlocked = self.district_unlocked(d)
                relic = self.relic_state(d)
                status = "complete" if relic != "missing" else ("active" if unlocked else "locked")
                districts.append({"id": d["id"], "status": status, "relic": relic, "quests": quests,
                                  "progress": [done, len(d["quests"])]})
            relics = [x["relic"] for x in districts]
            nr = self.next_rank()
            return {
                "demo": self.demo,
                "profile": s["profile"],
                "xp": s["xp"],
                "rank": self.rank()["name"],
                "next_rank": nr and {"name": nr["name"], "xp": nr.get("xp")},
                "districts": districts,
                "relics_found": sum(1 for r in relics if r != "missing"),
                "finale_ready": all(r != "missing" for r in relics),
                "finale": s["finale"],
                "achievements": s["achievements"],
                "chat": s["chat"][-60:],
                "mason_session_id": s["mason_session_id"],
                "dev": s["dev"],
                "seen_intro": s["seen_intro"],
                "stats": {"solo_streak": s["solo_streak"], "perfect_quizzes": s["perfect_quizzes"], "chats": s["chats"]},
            }

    def journey_state_summary(self):
        """Compact text summary, used as context for Mason."""
        v = self.view()
        lines = [f"Mode: {'DEMO' if self.demo else 'LIVE'}. Rank: {v['rank']} ({v['xp']} XP). Relics: {v['relics_found']}/7.",
                 (f"Platform: Databricks App. Checks run as the signed-in player in this workspace; there is no CLI profile."
                  if self.platform == "app" else f"Workspace profile: {v['profile']['workspace'] or 'not set'}.")]
        for d, dv in zip(self.journey["districts"], v["districts"]):
            if dv["status"] == "locked":
                continue
            lines.append(f"- {d['name']} ({d['section']}): {dv['status']}, relic {dv['relic']}")
            for q in d["quests"]:
                qv = dv["quests"][q["id"]]
                if qv["status"] != "locked":
                    tier = (qv["completion"] or {}).get("tier", "")
                    lines.append(f"    [{qv['status']}{(' ' + tier) if tier else ''}] {q['id']}: {q['title']}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ rewards
    def _award(self, qid, tier, evidence=None, facts=None, perfect=False):
        q = self.quests[qid]
        s = self.state
        prev = s["completed"].get(qid)
        hints = s["hints_used"].get(qid, 0)
        fails = s["fails"].get(qid, 0)
        solo = tier != "attested" and hints == 0 and fails == 0
        mult = ATTEST_MULT if tier == "attested" else 1.0
        if solo:
            mult += SOLO_BONUS
        if perfect:
            mult += PERFECT_QUIZ_BONUS
        xp = int(round(q["xp"] * mult))
        events = []

        if prev:
            if prev["tier"] != "attested" or tier == "attested":
                return {"ok": True, "message": "Already complete.", "xp": 0}
            gained = max(0, xp - prev["xp"])
            s["flags"]["honest_builder"] = True
            events.append({"type": "toast", "text": f"Relic polished! '{q['title']}' upgraded to {tier}."})
        else:
            gained = xp

        old_rank = self.rank()["name"]
        d = self.quest_district[qid]
        old_relic = self.relic_state(d)
        s["completed"][qid] = {"tier": tier, "xp": xp, "at": time.time(), "solo": solo,
                               "evidence": evidence, "facts": facts or {}}
        s["xp"] += gained
        s["solo_streak"] = s["solo_streak"] + 1 if solo else 0
        if perfect:
            s["perfect_quizzes"] += 1

        events.append({"type": "xp", "quest": qid, "amount": gained, "tier": tier, "solo": solo,
                       "text": f"+{gained} XP: {q['title']}" + (" (solo bonus!)" if solo else "")})
        if q.get("blueprint") and not prev:
            events.append({"type": "blueprint", "quest": qid, "title": q["blueprint"]["title"]})
        new_relic = self.relic_state(d)
        if new_relic != old_relic:
            events.append({"type": "relic", "district": d["id"], "state": new_relic,
                           "text": f"{d['relic']['icon']} {d['relic']['name']} {'recovered' if old_relic == 'missing' else 'polished'}!",
                           "outro": d.get("outro")})
        new_rank = self.rank()["name"]
        if new_rank != old_rank:
            events.append({"type": "rank_up", "rank": new_rank, "text": f"Rank up: {new_rank}!"})
        events += self._check_achievements()
        self.save()
        for e in events:
            self.emit(e)
        self.emit({"type": "state"})
        return {"ok": True, "xp": gained, "tier": tier, "events": events}

    def _check_achievements(self):
        s = self.state
        c = s["completed"]

        def verified(qid):
            return qid in c and c[qid]["tier"] in POLISHED_TIERS

        relics = [self.relic_state(d) for d in self.journey["districts"]]
        conds = {
            "first_brick": len(c) >= 1,
            "no_spof": verified("d2-admin-group"),
            "guild_master": (c.get("d2-add-groups", {}).get("facts") or {}).get("persona_groups", 0) >= 3,
            "iac": "terraform" in json.dumps(c.get("d2-create-workspaces", {}).get("evidence") or "").lower(),
            "two_roads_aqueducts": "d3-storage" in c and "d3-connectors" in c,
            "two_roads_vault": "d4-small-org" in c and "d4-medium-large" in c,
            "night_shift": verified("d3-orchestration"),
            "oracle_speaks": verified("d5-genie"),
            "first_try": s["solo_streak"] >= 5,
            "scholar": s["perfect_quizzes"] >= 5,
            "mentor_bond": s["chats"] >= 10,
            "honest_builder": s["flags"].get("honest_builder", False),
            "self_starter": any(self._done(d["quests"][-1]["id"]) and
                                all(s["hints_used"].get(q["id"], 0) == 0 for q in d["quests"])
                                for d in self.journey["districts"]),
            "polished_lakehouse": all(r == "polished" for r in relics),
            "lakehouse_ignited": s["finale"],
        }
        return [self._unlock_achievement(aid) for aid, ok in conds.items()
                if ok and aid not in s["achievements"]]

    def _unlock_achievement(self, aid):
        a = next(x for x in self.journey["achievements"] if x["id"] == aid)
        self.state["achievements"].append(aid)
        return {"type": "achievement", "id": aid, "text": f"{a['icon']} Achievement: {a['name']}", "desc": a["desc"]}

    def _require_available(self, qid):
        if qid not in self.quests:
            return {"ok": False, "message": f"Unknown quest '{qid}'."}
        st = self.quest_status(qid)
        if st == "locked":
            return {"ok": False, "message": "That quest is still locked. Finish the previous steps first."}
        return None

    def _fail(self, qid, message, evidence=None):
        self.state["fails"][qid] = self.state["fails"].get(qid, 0) + 1
        self.state["solo_streak"] = 0
        self.save()
        self.emit({"type": "fail", "quest": qid, "text": message})
        return {"ok": False, "message": message, "evidence": evidence}

    # ------------------------------------------------------------------ actions
    def submit_quiz(self, qid, answers):
        with self.lock:
            err = self._require_available(qid)
            if err:
                return err
            quiz = self.quests[qid].get("verify", {}).get("quiz")
            if not quiz:
                return {"ok": False, "message": "This quest has no quiz."}
            results = []
            for i, item in enumerate(quiz):
                a = answers[i] if i < len(answers) else None
                ok = a == item["answer"]
                results.append({"correct": ok, "explain": item["explain"] if ok else None})
            score = sum(r["correct"] for r in results)
            need = self.quests[qid]["verify"].get("pass_score", len(quiz))
            if score < need:
                r = self._fail(qid, f"{score}/{len(quiz)} correct. You need {need}. Review the docs or ask Mason for a hint.")
                r["results"] = results
                return r
            r = self._award(qid, "quiz", evidence={"score": f"{score}/{len(quiz)}"}, perfect=score == len(quiz))
            r["results"] = results
            r["score"] = score
            return r

    def validate_cli(self, qid, runner=None, fail=False):
        """Run the quest's automatic check. `runner` (from the server) decides how Databricks is
        reached: the CLI with the player's profile locally, or REST with the user's token in an app.
        Demo mode ignores it and uses fixtures."""
        with self.lock:
            err = self._require_available(qid)
            if err:
                return err
            name = self.quests[qid].get("verify", {}).get("cli")
            if not name:
                return {"ok": False, "message": "This quest has no automatic check. Ask Mason to verify it."}
        res = checks.run_check(name, runner=runner, demo=self.demo, fail=fail)  # outside lock: may be slow
        with self.lock:
            if not res.ok and res.unavailable:
                # The check couldn't run here (e.g. a scope the Databricks App can't get). That's not
                # the player's fault, so it isn't counted as a failed attempt.
                return {"ok": False, "unavailable": True, "message": res.message, "evidence": res.evidence}
            if not res.ok:
                return self._fail(qid, res.message, res.evidence)
            r = self._award(qid, "verified", evidence={"check": name, "commands": res.evidence, "result": res.message},
                            facts=res.facts)
            r["message"] = res.message
            return r

    def submit_pasted(self, qid, outputs):
        """The player ran the quest's commands on their own machine and pasted the outputs
        ({command key: text}). The quest's own rule decides, exactly as with a live check."""
        with self.lock:
            err = self._require_available(qid)
            if err:
                return err
            name = self.quests[qid].get("verify", {}).get("cli")
            if not name:
                return {"ok": False, "message": "This quest has no automatic rule. Paste the output to Mason in the chat instead."}
        parsed = {}
        try:
            for key, text in (outputs or {}).items():
                if str(text).strip():
                    parsed[key] = checks.parse_pasted(text)
        except checks.CheckError as e:
            return {"ok": False, "message": f"{key}: {e}"}
        # Tie the evidence to the signed-in player: the pasted identity must be theirs.
        me = parsed.get(checks.IDENTITY_KEY)
        if not isinstance(me, dict) or not me.get("userName"):
            return {"ok": False, "message": "Also paste the output of `databricks current-user me -o json`."}
        if self.player and me["userName"].lower() != self.player.lower():
            return {"ok": False, "message": f"That output is for {me['userName']}, but you're signed in as {self.player}."}
        res = checks.run_check(name, runner=lambda log: checks.pasted_runner(parsed, log))
        with self.lock:
            if not res.ok:
                if "Missing output" in res.message:
                    return {"ok": False, "message": res.message}  # incomplete paste, not a failed attempt
                return self._fail(qid, res.message, res.evidence)
            r = self._award(qid, "evidence", evidence={"check": name, "commands": res.evidence, "result": res.message,
                                                       "source": f"pasted from {me['userName']}'s terminal"},
                            facts=res.facts)
            r["message"] = res.message
            return r

    def submit_verdict(self, qid, passed, evidence, facts=None, runner=None):
        """Called by Mason (MCP locally, in-process in an app). Requires evidence; re-runs the
        deterministic check if one exists."""
        with self.lock:
            err = self._require_available(qid)
            if err:
                return err
            v = self.quests[qid].get("verify", {})
            if "agent" not in v and "cli" not in v:
                return {"ok": False, "message": "This quest can't be mentor-verified (it's a quiz)."}
            if not passed:
                return self._fail(qid, f"Mason: not yet. {evidence or ''}".strip())
            if not evidence or len(str(evidence).strip()) < 20:
                return {"ok": False, "message": "Rejected: a verdict needs concrete evidence (the commands run and an output excerpt)."}
            cli = v.get("cli")
        recheck = None
        if cli and not self.demo:
            res = checks.run_check(cli, runner=runner)
            if not res.ok and not res.unavailable:
                # The server's own check ran and says the requirement isn't met: overrule Mason.
                with self.lock:
                    return self._fail(qid, f"Mason's verdict was overruled by the server check: {res.message}", res.evidence)
            # If the check couldn't run here, Mason's evidence stands on its own (recorded as such).
            recheck = "passed" if res.ok else f"unavailable: {res.message}"
        with self.lock:
            ev = {"mentor": evidence}
            if recheck:
                ev["server_recheck"] = recheck
            return self._award(qid, "mentor", evidence=ev, facts=facts)

    def attest(self, qid):
        with self.lock:
            err = self._require_available(qid)
            if err:
                return err
            if not self.quests[qid].get("verify", {}).get("attest"):
                return {"ok": False, "message": "This quest can't be self-attested."}
            return self._award(qid, "attested", evidence={"attested": True})

    def hint(self, qid):
        with self.lock:
            hints = self.quests.get(qid, {}).get("hints", [])
            n = self.state["hints_used"].get(qid, 0)
            if not hints:
                return {"ok": True, "hint": "No scroll for this one. Ask Mason in the chat."}
            self.state["hints_used"][qid] = n + 1
            self.save()
            return {"ok": True, "hint": hints[min(n, len(hints) - 1)], "used": n + 1}

    def note_chat(self, role, text):
        with self.lock:
            self.state["chat"].append({"role": role, "text": text, "at": time.time()})
            self.state["chat"] = self.state["chat"][-200:]
            if role == "user":
                self.state["chats"] += 1
                for e in self._check_achievements():
                    self.emit(e)
            self.save()

    def ignite(self):
        with self.lock:
            if not self.view()["finale_ready"]:
                return {"ok": False, "message": "The Core needs all 7 relics."}
            if self.state["finale"]:
                return {"ok": True}
            self.state["finale"] = True
            events = [{"type": "finale", "text": "The Lakehouse is ignited!"},
                      {"type": "rank_up", "rank": self.rank()["name"], "text": f"Rank up: {self.rank()['name']}!"}]
            events += self._check_achievements()
            self.save()
            for e in events:
                self.emit(e)
            self.emit({"type": "state"})
            return {"ok": True, "events": events}

    def set_profile(self, workspace=None, account=None):
        with self.lock:
            self.state["profile"] = {"workspace": workspace or None, "account": account or None}
            self.save()
            self.emit({"type": "state"})
            return {"ok": True}

    def restart(self):
        """Start the game over: wipes progress, achievements, hints, and Mason's conversation.
        Keeps settings (the chosen profile). Available in every mode, not just demo."""
        with self.lock:
            profile = self.state.get("profile") or default_state(self.demo)["profile"]
            self.state = default_state(self.demo)
            self.state["profile"] = profile
            self.save()
            self.emit({"type": "restart"})  # other open tabs reload
            return {"ok": True}

    def set_flag(self, key, value):
        with self.lock:
            self.state[key] = value
            self.save()

    # ------------------------------------------------------------------ dev / demo controls
    def dev(self, action, **kw):
        if not self.demo:
            return {"ok": False, "message": "Dev controls are only available in demo mode (--demo)."}
        qid = kw.get("quest")
        with self.lock:
            if action == "pass":
                if qid not in self.quests:
                    return {"ok": False, "message": "Unknown quest"}
                if kw.get("evidence"):
                    v = self.quests[qid].get("verify", {})
                    if v.get("cli"):
                        return self.validate_cli(qid)
                    if v.get("quiz"):
                        return self.submit_quiz(qid, [x["answer"] for x in v["quiz"]])
                    return self.submit_verdict(qid, True, "[demo] Mason inspected the workspace and found everything in place.")
                return self._award(qid, "dev", evidence={"dev": "passed without evidence"})
            if action == "attest":
                return self._award(qid, "attested", evidence={"attested": True})
            if action == "fail":
                v = self.quests[qid].get("verify", {})
                if v.get("cli"):
                    return self.validate_cli(qid, fail=True)
                return self._fail(qid, "[demo] Simulated failure. Try a hint or ask Mason.")
            if action == "reset_quest":
                self.state["completed"].pop(qid, None)
                self.state["hints_used"].pop(qid, None)
                self.state["fails"].pop(qid, None)
            elif action == "unlock_all":
                self.state["dev"]["unlock_all"] = bool(kw.get("value"))
            elif action == "gating":
                self.state["dev"]["gating"] = bool(kw.get("value"))
            elif action == "xp":
                old = self.rank()["name"]
                self.state["xp"] = max(0, self.state["xp"] + int(kw.get("amount", 0)))
                if self.rank()["name"] != old:
                    self.emit({"type": "rank_up", "rank": self.rank()["name"], "text": f"Rank up: {self.rank()['name']}!"})
            elif action == "achievement":
                aid = kw.get("id")
                if aid in self.state["achievements"]:
                    self.state["achievements"].remove(aid)
                self.emit(self._unlock_achievement(aid))
            elif action == "complete_district":
                d = next(x for x in self.journey["districts"] if x["id"] == kw.get("district"))
                for q in d["quests"]:
                    if not self._done(q["id"]):
                        self._award(q["id"], "dev", evidence={"dev": "district auto-complete"})
            elif action == "finale":
                self.emit({"type": "finale", "text": "The Lakehouse is ignited! (preview)"})
            elif action == "reset":
                self.state = default_state(self.demo)
            else:
                return {"ok": False, "message": f"Unknown dev action '{action}'"}
            self.save()
            self.emit({"type": "state"})
            return {"ok": True}
