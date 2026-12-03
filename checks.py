"""Read-only Databricks CLI checks used to verify quests.

Each check is a function `fn(run) -> Result`. `run(args)` executes
`databricks <args> -o json --profile <p>` (or, in demo mode, returns a canned
fixture) and returns parsed JSON. Checks never mutate the workspace.
"""
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field

BUILTIN_GROUPS = {"users", "admins", "account users"}
SYSTEM_CATALOGS = {"system", "samples", "hive_metastore", "__databricks_internal"}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

# Only these verbs may ever be run, as a guard against accidental writes.
READ_ONLY_VERBS = {"list", "get", "me", "current", "summary", "list-pipelines", "list-spaces"}


class CheckError(Exception):
    pass


@dataclass
class Result:
    ok: bool
    message: str
    facts: dict = field(default_factory=dict)
    evidence: list = field(default_factory=list)


def _as_list(data, *keys):
    if data is None:
        return []
    if isinstance(data, list):
        return data
    for k in keys:
        if isinstance(data, dict) and k in data:
            return data[k] or []
    return []


# --------------------------------------------------------------------------- runners

def real_runner(profile, log):
    exe = shutil.which("databricks")

    def run(args):
        if not exe:
            raise CheckError("Databricks CLI not found on PATH. Install it or use demo mode.")
        if not profile:
            raise CheckError("No workspace profile selected. Pick one in Settings.")
        if args[1] not in READ_ONLY_VERBS:
            raise CheckError(f"Refusing non read-only command: {args}")
        cmd = [exe, *args, "-o", "json", "--profile", profile]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            raise CheckError(f"Timed out: databricks {' '.join(args)}")
        shown = "databricks " + " ".join(args) + f" --profile {profile}"
        if p.returncode != 0:
            err = (p.stderr or p.stdout).strip().splitlines()
            raise CheckError(f"`{shown}` failed: {err[-1] if err else 'unknown error'}")
        try:
            data = json.loads(p.stdout) if p.stdout.strip() else None
        except json.JSONDecodeError:
            raise CheckError(f"`{shown}` returned non-JSON output")
        log.append(shown)
        return data

    return run


def demo_runner(check_name, fail, log):
    spec = CHECKS[check_name]
    fixtures = spec["fail_fixture"] if fail else spec["fixture"]

    def run(args):
        key = " ".join(args[:2])
        if key.startswith("grants get"):
            key = "grants get"
        log.append("[demo] databricks " + " ".join(args))
        if key not in fixtures:
            return []
        return fixtures[key]

    return run


def run_check(name, profile=None, demo=False, fail=False):
    if name not in CHECKS:
        return Result(False, f"Unknown check '{name}'")
    log = []
    run = demo_runner(name, fail, log) if demo else real_runner(profile, log)
    try:
        res = CHECKS[name]["fn"](run)
    except CheckError as e:
        res = Result(False, str(e))
    except Exception as e:  # defensive: a malformed CLI payload shouldn't crash the server
        res = Result(False, f"Check crashed: {e!r}")
    res.evidence = log + res.evidence
    return res


# --------------------------------------------------------------------------- helpers

def _group_names(run):
    groups = _as_list(run(["groups", "list", "--attributes", "displayName"]), "Resources")
    return {g.get("displayName") for g in groups if g.get("displayName")}


def _looks_like_group(principal, groups):
    if principal in groups:
        return True
    return bool(principal) and "@" not in principal and not UUID_RE.match(principal)


def _custom_catalogs(run):
    cats = _as_list(run(["catalogs", "list"]), "catalogs")
    return [c for c in cats
            if c.get("name") not in SYSTEM_CATALOGS
            and c.get("catalog_type") not in ("SYSTEM_CATALOG", "DELTASHARING_CATALOG", "INTERNAL_CATALOG")
            and not c.get("name", "").startswith("__")]


# --------------------------------------------------------------------------- checks

def workspace_reachable(run):
    me = run(["current-user", "me"]) or {}
    ms = run(["metastores", "current"]) or {}
    if not ms.get("metastore_id"):
        return Result(False, "Workspace reachable, but no Unity Catalog metastore is attached.")
    return Result(True, f"Signed in as {me.get('userName', '?')}. Metastore {ms.get('metastore_id')[:8]}… attached.",
                  {"user": me.get("userName")})


def users_added(run):
    me = (run(["current-user", "me"]) or {}).get("userName")
    users = _as_list(run(["users", "list", "--attributes", "userName,active"]), "Resources")
    others = [u for u in users if u.get("userName") != me and u.get("active", True)]
    if not others:
        return Result(False, "Only you are in this workspace. Add at least one more user.")
    return Result(True, f"{len(others)} other user(s) registered.", {"users": len(others) + 1})


def persona_groups(run):
    groups = _as_list(run(["groups", "list", "--attributes", "displayName,members"]), "Resources")
    custom = [g for g in groups if g.get("displayName", "").lower() not in BUILTIN_GROUPS]
    with_members = [g for g in custom if g.get("members")]
    if not with_members:
        msg = "No persona groups with members yet." if not custom else \
              f"Found {len(custom)} group(s), but none have members."
        return Result(False, msg)
    names = ", ".join(g["displayName"] for g in with_members[:5])
    return Result(True, f"{len(with_members)} persona group(s) with members: {names}",
                  {"persona_groups": len(with_members)})


def metastore_admin_group(run):
    owner = (run(["metastores", "summary"]) or {}).get("owner", "")
    groups = _group_names(run)
    if _looks_like_group(owner, groups):
        return Result(True, f"Metastore admin is group '{owner}'.", {"owner": owner})
    return Result(False, f"Metastore admin is '{owner}', which looks like a person or service principal. Use a group.")


def storage_connected(run):
    locs = _as_list(run(["external-locations", "list"]), "external_locations")
    if not locs:
        return Result(False, "No external locations found yet.")
    return Result(True, f"{len(locs)} external location(s): {', '.join(l.get('name', '?') for l in locs[:3])}")


def connection_exists(run):
    conns = _as_list(run(["connections", "list"]), "connections")
    if not conns:
        return Result(False, "No Unity Catalog connections found yet.")
    return Result(True, f"{len(conns)} connection(s): {', '.join(c.get('name', '?') for c in conns[:3])}")


def pipeline_completed(run):
    pipes = _as_list(run(["pipelines", "list-pipelines"]), "statuses")
    done = [p for p in pipes if any(u.get("state") == "COMPLETED" for u in p.get("latest_updates", []))]
    if not done:
        return Result(False, f"Found {len(pipes)} pipeline(s), but none has a COMPLETED update." if pipes
                      else "No pipelines found yet.")
    return Result(True, f"Pipeline '{done[0].get('name')}' completed an update.")


def warehouse_exists(run):
    whs = _as_list(run(["warehouses", "list"]), "warehouses")
    if not whs:
        return Result(False, "No SQL warehouses found.")
    return Result(True, f"{len(whs)} SQL warehouse(s) available, e.g. '{whs[0].get('name')}'.")


def scheduled_job(run):
    jobs = _as_list(run(["jobs", "list"]), "jobs")
    sched = [j for j in jobs if any(k in (j.get("settings") or {}) for k in ("schedule", "trigger", "continuous"))]
    if not sched:
        return Result(False, f"{len(jobs)} job(s) found, none scheduled or triggered." if jobs else "No jobs found yet.")
    return Result(True, f"Job '{sched[0]['settings'].get('name')}' runs on a schedule or trigger.", {"scheduled_jobs": len(sched)})


def catalog_group_owner(run):
    cats = _custom_catalogs(run)
    if not cats:
        return Result(False, "No custom catalogs yet. Create one first.")
    groups = _group_names(run)
    owned = [c for c in cats if _looks_like_group(c.get("owner", ""), groups)]
    if not owned:
        return Result(False, f"{len(cats)} catalog(s) found, but all are owned by individuals.")
    return Result(True, f"Catalog '{owned[0]['name']}' is owned by group '{owned[0]['owner']}'.")


def env_catalogs(run):
    cats = _custom_catalogs(run)
    if len(cats) < 2:
        return Result(False, f"Found {len(cats)} custom catalog(s). Create one per environment (e.g. dev, prod).")
    return Result(True, f"{len(cats)} catalogs: {', '.join(c['name'] for c in cats[:5])}")


def catalog_group_grants(run):
    cats = _custom_catalogs(run)
    if not cats:
        return Result(False, "No custom catalogs to inspect.")
    groups = _group_names(run)
    for c in cats[:5]:
        grants = _as_list(run(["grants", "get", "catalog", c["name"]]), "privilege_assignments")
        hits = [g for g in grants
                if g.get("principal", "").lower() not in BUILTIN_GROUPS and _looks_like_group(g.get("principal", ""), groups)]
        if hits:
            g = hits[0]
            return Result(True, f"'{g['principal']}' has {', '.join(g.get('privileges', []))} on catalog '{c['name']}'.")
    return Result(False, "No group grants found on your catalogs yet.")


def dashboard_exists(run):
    dashes = _as_list(run(["lakeview", "list"]), "dashboards")
    if not dashes:
        return Result(False, "No AI/BI dashboards found yet.")
    return Result(True, f"{len(dashes)} dashboard(s), e.g. '{dashes[0].get('display_name')}'.")


def genie_space(run):
    spaces = _as_list(run(["genie", "list-spaces"]), "spaces")
    if not spaces:
        return Result(False, "No Genie agents (spaces) found yet.")
    return Result(True, f"Genie agent '{spaces[0].get('title')}' is ready.")


def registered_model(run):
    models = _as_list(run(["registered-models", "list"]), "registered_models")
    if not models:
        return Result(False, "No models registered in Unity Catalog yet.")
    return Result(True, f"Model '{models[0].get('full_name')}' is registered in UC.")


def git_folder(run):
    repos = _as_list(run(["repos", "list"]), "repos")
    if not repos:
        return Result(False, "No Git folders found.")
    return Result(True, f"Git folder linked to {repos[0].get('url')}.")


def bundle_deployed(run):
    jobs = _as_list(run(["jobs", "list"]), "jobs")
    b = [j for j in jobs if ((j.get("settings") or {}).get("deployment") or {}).get("kind") == "BUNDLE"]
    if not b:
        return Result(False, "No bundle-deployed jobs found. Run `databricks bundle deploy`.")
    return Result(True, f"Job '{b[0]['settings'].get('name')}' was deployed by a bundle.")


# --------------------------------------------------------------------------- registry + demo fixtures

_ME = {"userName": "architect@brick.city"}
_MS = {"metastore_id": "a1b2c3d4-0000-0000-0000-brickcity001"}
_GROUPS = [{"displayName": "admins"}, {"displayName": "data_admins"}, {"displayName": "data_engineers"},
           {"displayName": "data_analysts"}]
_CATS = [{"name": "dev", "owner": "data_admins"}, {"name": "prod", "owner": "data_admins"}, {"name": "system"}]

CHECKS = {
    "workspace_reachable": {"fn": workspace_reachable,
                            "fixture": {"current-user me": _ME, "metastores current": _MS},
                            "fail_fixture": {"current-user me": _ME, "metastores current": {}}},
    "users_added": {"fn": users_added,
                    "fixture": {"current-user me": _ME, "users list": [_ME, {"userName": "baker@brick.city"}, {"userName": "analyst@brick.city"}]},
                    "fail_fixture": {"current-user me": _ME, "users list": [_ME]}},
    "persona_groups": {"fn": persona_groups,
                       "fixture": {"groups list": [{"displayName": "users", "members": [{}]},
                                                   *[{"displayName": g, "members": [{"value": "1"}]} for g in ("data_admins", "data_engineers", "data_analysts")]]},
                       "fail_fixture": {"groups list": [{"displayName": "users", "members": [{}]}, {"displayName": "admins"}]}},
    "metastore_admin_group": {"fn": metastore_admin_group,
                              "fixture": {"metastores summary": {"owner": "data_admins"}, "groups list": _GROUPS},
                              "fail_fixture": {"metastores summary": {"owner": "architect@brick.city"}, "groups list": _GROUPS}},
    "storage_connected": {"fn": storage_connected,
                          "fixture": {"external-locations list": [{"name": "bakehouse_raw", "url": "s3://bakehouse-raw/"}]},
                          "fail_fixture": {"external-locations list": []}},
    "connection_exists": {"fn": connection_exists,
                          "fixture": {"connections list": [{"name": "salesforce_bakehouse"}]},
                          "fail_fixture": {"connections list": []}},
    "pipeline_completed": {"fn": pipeline_completed,
                           "fixture": {"pipelines list-pipelines": [{"name": "bakehouse_medallion", "latest_updates": [{"state": "COMPLETED"}]}]},
                           "fail_fixture": {"pipelines list-pipelines": [{"name": "bakehouse_medallion", "latest_updates": [{"state": "FAILED"}]}]}},
    "warehouse_exists": {"fn": warehouse_exists,
                         "fixture": {"warehouses list": [{"name": "Serverless Starter Warehouse"}]},
                         "fail_fixture": {"warehouses list": []}},
    "scheduled_job": {"fn": scheduled_job,
                      "fixture": {"jobs list": [{"settings": {"name": "nightly_bakehouse_refresh", "schedule": {"quartz_cron_expression": "0 0 2 * * ?"}}}]},
                      "fail_fixture": {"jobs list": [{"settings": {"name": "adhoc_run"}}]}},
    "catalog_group_owner": {"fn": catalog_group_owner,
                            "fixture": {"catalogs list": _CATS, "groups list": _GROUPS},
                            "fail_fixture": {"catalogs list": [{"name": "dev", "owner": "architect@brick.city"}], "groups list": _GROUPS}},
    "env_catalogs": {"fn": env_catalogs,
                     "fixture": {"catalogs list": _CATS},
                     "fail_fixture": {"catalogs list": [{"name": "dev", "owner": "x"}]}},
    "catalog_group_grants": {"fn": catalog_group_grants,
                             "fixture": {"catalogs list": _CATS, "groups list": _GROUPS,
                                         "grants get": {"privilege_assignments": [{"principal": "data_analysts", "privileges": ["USE_CATALOG", "USE_SCHEMA", "SELECT"]}]}},
                             "fail_fixture": {"catalogs list": _CATS, "groups list": _GROUPS, "grants get": {"privilege_assignments": []}}},
    "dashboard_exists": {"fn": dashboard_exists,
                         "fixture": {"lakeview list": [{"display_name": "Bakehouse Franchise Performance"}]},
                         "fail_fixture": {"lakeview list": []}},
    "genie_space": {"fn": genie_space,
                    "fixture": {"genie list-spaces": {"spaces": [{"title": "Bakehouse Sales Assistant"}]}},
                    "fail_fixture": {"genie list-spaces": {"spaces": []}}},
    "registered_model": {"fn": registered_model,
                         "fixture": {"registered-models list": [{"full_name": "prod.ml.bakehouse_demand"}]},
                         "fail_fixture": {"registered-models list": []}},
    "git_folder": {"fn": git_folder,
                   "fixture": {"repos list": {"repos": [{"url": "https://github.com/brick-city/bakehouse"}]}},
                   "fail_fixture": {"repos list": {"repos": []}}},
    "bundle_deployed": {"fn": bundle_deployed,
                        "fixture": {"jobs list": [{"settings": {"name": "[dev architect] bakehouse_job", "deployment": {"kind": "BUNDLE"}}}]},
                        "fail_fixture": {"jobs list": [{"settings": {"name": "manual_job"}}]}},
}
