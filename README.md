# 🧱 Brick City: Restore the Lakehouse

A gamified, agent-guided walkthrough of the
[Databricks Starter Journey](https://docs.databricks.com/aws/en/getting-started/starter-journey/).

Brick City runs on the **Lakehouse**, and it has gone dark. As the new City Architect, you recover 7
**Brick Relics**, one per district. Each district is one Starter Journey section. You earn a relic by
building the real thing in your workspace. **Mason, the Master Builder**, is a Claude agent who mentors you
and verifies your work.

| District | Starter Journey section | Relic |
|---|---|---|
| Bedrock Quarter | 1. Foundations | 🧱 Cornerstone Brick |
| Citadel of Keys | 2. Account & workspaces | 🗝️ Keystone Brick |
| The Aqueducts | 3. Data access & ETL | 💧 Flow Brick |
| Catalog Vault | 4. Governance | 🔏 Seal Brick |
| Oracle Library | 5. Genie Ontology | 🔮 Oracle Brick |
| Alchemist's Forge | 6. Data science | ⚗️ Insight Brick |
| Clockwork Tower | 7. Operations & CI/CD | ⚙️ Gear Brick |

## Run it

Requirements: Python 3.9+ (stdlib only). Optional: the Databricks CLI for real checks, and Claude Code (`claude`) for Mason.

```bash
python3 server.py            # live mode: verifies against your workspace (read-only)
python3 server.py --demo     # demo mode: fixtures + dev controls, separate save
```

Or, from Claude Code in this folder, run **`/brick-city`** (or `/brick-city demo`). This starts the server, opens the
browser, and makes the terminal session act as Mason through the `brick-city` MCP server (`.mcp.json`).

## How it works

```
browser (web/)  ──HTTP/SSE──▶  server.py  ── game.py (rules, XP, relics, achievements; the only source of rewards)
                                   │          checks.py (read-only `databricks … -o json --profile X`)
                                   │          mason.py  ──▶ claude -p --session-id/--resume  (chat panel)
                                   ▲
Claude Code (terminal or Mason) ─ mcp_server.py (stdio MCP proxy: get_journey_state, get_quest,
                                   run_check, submit_verdict, give_hint, push_message)
```

- **Progression:** quests unlock in order within a district. 🔀 Crossroads need only one branch. Each district ends with a
  ⚔️ Guardian Trial quiz. Passing it awards the relic and unlocks the next district. All 7 relics let you ignite the Lakehouse Core.
- **Validation tiers:**

  | Tier | How it's proven | XP |
  |---|---|---|
  | ✔ verified | The server runs a read-only CLI check itself | 100% |
  | ✔ mentor-verified | Mason inspects the workspace and submits evidence via MCP. The server re-checks when it can | 100% |
  | ✔ quiz | Graded by the server (answers never reach the browser) | 100% |
  | ◐ self-attested | You say you did it | 50%, cracked relic |

  You can upgrade a self-attested quest later to polish the relic.
- **Rewards:**
  - XP and ranks: Apprentice Bricklayer → Journeyman Mason → Builder → Master Builder → City Architect → Lakehouse Architect
  - +20% solo bonus (no hints, no failed attempts); +10% for a perfect quiz
  - 15 achievements, some secret
  - blueprint cards that form your personal cheat-sheet
  - a printable certificate
- **Anti-cheat:**
  - Only the server awards XP.
  - Verdicts need an agent token that only the MCP bridge has, plus concrete evidence.
  - Checks refuse any non read-only CLI verb.
- **Profiles:** pick yours in ⚙️ Settings. Only profile *names* are read from `~/.databrickscfg`.
- **Mason's session:** the browser chat is one persistent Claude session. ⌨️ copies `claude --resume <id>` so you can
  continue the same conversation in your terminal.

## Demo mode

`--demo` uses `save/demo.json` and canned CLI fixtures, so no workspace is needed. A **DEMO** ribbon and dev controls appear:

- **Per quest:** pass with evidence, pass without evidence, attest, simulate failure, reset.
- **Global:** unlock all districts, toggle gating, complete a district, adjust XP, trigger any achievement, preview the
  prologue or finale, reset the save.
- **Without the `claude` CLI** (or with `BRICK_CITY_SCRIPTED=1`), Mason falls back to scripted lines.

## Editing content

Everything lives in `content/journey.json`: story, districts, quests, quizzes, hints, blueprints, and achievements.
Automatic checks are in `checks.py`. Each has a predicate plus demo pass/fail fixtures.
