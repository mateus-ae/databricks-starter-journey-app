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

Requirements: Python 3.9+ (stdlib only, in both local and app mode). Optional: the Databricks CLI for real checks, and Claude Code (`claude`) for Mason.

```bash
python3 server.py            # live mode: verifies against your workspace (read-only)
python3 server.py --demo     # also offer the demo: a toggle switches between the real game and the demo
```

Or, from Claude Code in this folder, run **`/brick-city`** (or `/brick-city demo`). This starts the server, opens the
browser, and makes the terminal session act as Mason through the `brick-city` MCP server (`.mcp.json`).

With `--demo`, one server holds both your real game and the demo, each with its own save and its own Mason
conversation. Terminal Mason (MCP) acts on whichever one you're viewing in the browser.

## Run as a Databricks App

The same code runs as a Databricks App, so a whole team can play in their workspace. `app.yaml` switches it to app
mode, and only four things change:

| | Local | Databricks App |
|---|---|---|
| Player | you | each signed-in user (by email) |
| Saves | `save/*.json` | one JSON per player in a UC volume (`<catalog>.brick_city.brick_city_saves`) |
| Checks | Databricks CLI with your profile | read-only REST calls **as the signed-in user** (on-behalf-of) |
| Mason | your Claude Code (`claude` CLI) | a Claude model served by the workspace |

Deploy with the bundle in `databricks.yml`. It creates a `brick_city` schema and the saves volume in a catalog you
choose (you need `CREATE SCHEMA` on it). You also need the name of a Claude serving endpoint
(`databricks serving-endpoints list`):

```bash
V="--var catalog=<catalog> --var model_endpoint=<endpoint>"
databricks bundle validate --profile <profile> $V
databricks bundle deploy   --profile <profile> $V
databricks bundle run brick_city --profile <profile> $V    # starts the app; prints its URL
databricks apps logs brick-city --profile <profile>        # if something looks off
```

Grant your players `CAN USE` on the app. `BRICK_CITY_DEMO` in `app.yaml` controls the demo: `"1"` lets players
switch between the real game and the demo (🎭 in the top bar or ⚙️ Settings), `"0"` offers only the real game.

Limits of the app version:
- It checks only the workspace it runs in, so players start from an existing workspace. Account-level steps
  (e.g. SSO) are verified by Mason or self-attested.
- Checks need the matching user-authorization scopes (`user_api_scopes` in `databricks.yml`). A check whose API
  isn't covered says so and falls back to Mason or self-attest.
- Mason's replies arrive in one piece instead of word by word, and there's no "continue in terminal".

## How it works

```
browser (web/)  ──HTTP/SSE──▶  server.py  ── game.py (rules, XP, relics, achievements; the only source of rewards)
                                   │          stores.py (saves: local file, or UC volume in an app)
                                   │          checks.py (read-only checks: CLI locally, REST as the user in an app)
                                   │          mason.py  ──▶ claude -p (local) / served Claude model (app)
                                   │          dbx.py    (stdlib Databricks REST helper, app mode)
                                   ▲
Claude Code (terminal or Mason) ─ mcp_server.py (stdio MCP proxy: get_journey_state, get_quest,
                                   run_check, submit_verdict, give_hint, push_message)   [local only]
```

- **Progression:** quests unlock in order within a district. 🔀 Crossroads need only one branch. Each district ends with a
  ⚔️ Guardian Trial quiz. Passing it awards the relic and unlocks the next district. All 7 relics let you ignite the Lakehouse Core.
- **Validation tiers:**

  | Tier | How it's proven | XP |
  |---|---|---|
  | ✔ verified | The server runs a read-only CLI check itself | 100% |
  | ✔ terminal evidence | App only: the player runs the check's commands on their own machine and pastes the output; the server applies the same rule (the pasted `current-user me` must match the signed-in player) | 100% |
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

`--demo` (locally) or `BRICK_CITY_DEMO="1"` (in the app) makes the demo available **next to** the real game.
First-time visitors start in the demo (**Demo mode On**); switch with the toggle in the top bar or in ⚙️ Settings,
and the browser remembers the choice. Each player keeps a separate demo save (`save/demo.json` locally,
the volume's `demo/` folder in the app), so the real game is never touched. The demo uses canned CLI fixtures, so
no workspace is needed. While you're in it, a **DEMO** ribbon and dev controls appear:

- **Per quest:** pass with evidence, pass without evidence, attest, simulate failure, reset.
- **Global:** unlock all districts, toggle gating, complete a district, adjust XP, trigger any achievement, preview the
  prologue or finale, reset the save.
- **Without the `claude` CLI** (or with `BRICK_CITY_SCRIPTED=1`), Mason falls back to scripted lines.

## Editing content

Everything lives in `content/journey.json`: story, districts, quests, quizzes, hints, blueprints, and achievements.
Automatic checks are in `checks.py`. Each has a predicate plus demo pass/fail fixtures.
