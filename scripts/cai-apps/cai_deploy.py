"""`cai_apps.py deploy`: put a packaged app into a separate CAI project, so its secrets are out of reach of the agent
and of the source project's contributors. The user runs it, not an agent: it asks for secrets, hidden.

  a. the app: the record of the last deploy (deploy/apps.manual.json), else the manifest; shown for confirmation
  b. a bundle and launcher.py (cai_package.py)
  c. a project: a new private one (template "blank"), or one of the user's; its members are listed
  d. optionally a run-as machine user, added with Operator access (which run_as needs)
  e. for an existing app, the settings that differ, applied with one PATCH once confirmed (before any upload);
     for a changed subdomain, whether to keep the old app or delete it once the new one runs
  f. upload to apps/<subdomain>/ (an upload never overwrites: delete first, then check for "name(1).ext")
  g. create the app with the manifest's env plus typed variables, or restart it
  h. the record: the manifest's shape plus a manual_deploy block, with the NAMES of typed variables only

A sibling of cai_apps.py and cai_package.py: copy the scripts folder together. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cai_apps import Api, env_of, is_secret, resolve_runtime, restart  # sibling scripts in this folder
from cai_package import (
    VAR_NAME,
    AppDef,
    Bundle,
    Prompter,
    ask_app,
    confirm_app,
    die,
    load_app,
    package,
    say,
    show_app,
)

RECORD = "apps.manual.json"
SUBDOMAIN = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")
DUPLICATE = re.compile(r"\(\d+\)(\.[^.]*)?$")  # "launcher(1).py": an upload that did not replace


def existing_project(api: Api, app: AppDef, prompter: Prompter) -> tuple[str, str]:
    projects = api.paged("/projects", "projects")
    if not projects:
        die("no projects to choose from")
    for i, p in enumerate(projects, 1):
        print(f"{i:3d}  {p['id']}  {p['owner']['username']}/{p['name']}  ({p['visibility']})", file=sys.stderr)
    default = next((str(i) for i, p in enumerate(projects, 1) if p["name"] == app.last("project")), "")
    p = projects[prompter.pick("Project number", len(projects), default)]
    return p["id"], p["name"]


def choose_project(api: Api, app: AppDef, prompter: Prompter) -> tuple[str, str]:
    choice = prompter.ask("Deploy to a (n)ew project or an (e)xisting one", "e" if app.last("project") else "n")
    if choice.startswith("e"):
        return existing_project(api, app, prompter)
    name = prompter.ask("New project name", app.subdomain)
    # template "blank": "local", which the swagger documents for an empty project, fails at once (26.06.13)
    body = {"name": name, "visibility": "private", "template": "blank", "default_project_engine_type": "ml_runtime"}
    pid = api.call("POST", "/projects", body)["id"]
    say(f"created private project {name} ({pid}), waiting until it is ready")
    for _ in range(60):
        status = api.call("GET", f"/projects/{pid}").get("creation_status", "")
        if status == "success":
            break
        if status.startswith("fail"):
            die(f"project creation failed ({status})")
        time.sleep(2)
    return pid, name


def choose_run_as(api: Api, app: AppDef, prompter: Prompter) -> tuple[str, int]:
    """CAI accepts as run_as only a machine user with Operator access to the project, so it is added with that.
    Like any member it can then read the app's variables."""
    user = prompter.ask(
        "Run the app as a machine user? Its username (empty: the app runs as you)", app.last("run_as_user")
    )
    if not user:
        return "", 0
    perm = next((c.get("permission", "") for c in api.collaborators() if c["user"]["username"] == user), "")
    if perm != "operator":
        say(f"adding {user} to the project with Operator access" + (f" (now: {perm})" if perm else ""))
        path = f"/projects/{api.project}/collaborators/{urllib.parse.quote(user)}"
        api.call("PUT", path, {"permission": "operator"})
    uid = next((u["user_id"] for u in api.machine_users() if u["user_name"] == user), None)
    if uid is None:
        die(f"{user} is not a machine user CAI accepts as run_as in this project")
    say(f"the app will run as {user} (user id {uid})")
    return user, int(uid)


def upload_bundle(api: Api, out: Path, dest: str, kind: str) -> None:
    if kind == "python":  # old wheels of another version would stay next to the new ones
        for old in api.list_files(f"{dest}/wheelhouse"):
            api.remove_file(f"{dest}/wheelhouse/{old}")
    say(f"uploading to {dest}/")
    for local in sorted(p for p in out.rglob("*") if p.is_file()):
        rel = local.relative_to(out).as_posix()
        api.remove_file(f"{dest}/{rel}")  # an upload never overwrites
        api.upload(f"{dest}/{rel}", local)
        print(f"    {dest}/{rel}", file=sys.stderr)
    dupes = [n for folder in (dest, f"{dest}/wheelhouse") for n in api.list_files(folder) if DUPLICATE.search(n)]
    if dupes:
        die(
            f"the upload made copies instead of replacing files: {', '.join(dupes)} "
            "(delete them in the project, then run again)"
        )


def app_by_subdomain(api: Api, subdomain: str) -> dict | None:
    return next((a for a in api.apps() if a["subdomain"] == subdomain), None)


def ask_value(name: str, prompter: Prompter) -> str:
    """A hidden value; asked twice when the name looks secret, since a typo can't be seen."""
    while True:
        value = prompter.secret(f"    value of {name} (hidden)")
        if not is_secret(name) or prompter.secret(f"    {name} again") == value:
            return value
        print("    the two values differ, try again", file=sys.stderr)


def ask_env(app: AppDef, prompter: Prompter, copied: list[str] | None = None) -> dict[str, str]:
    if copied:
        say(f"copied from the old app: {' '.join(copied)}")
    say(
        "secrets and other variables not in the manifest: a name, then its value (typing hidden). "
        "An empty name finishes."
    )
    if app.last("prompted_env"):
        say(f"last deploy set: {app.last('prompted_env')}")
    typed: dict[str, str] = {}
    while name := prompter.ask("    name"):
        if not VAR_NAME.fullmatch(name):
            print("    not a valid name", file=sys.stderr)
            continue
        typed[name] = ask_value(name, prompter)
    return typed


def update_env(api: Api, app: AppDef, names: list[str], prompter: Prompter) -> str:
    """Set variables on the deployed app and restart it. The environment is a JSON-encoded string and PATCH
    replaces it whole, so the new values are merged into the current ones (as `set` does)."""
    for name in names:
        if not VAR_NAME.fullmatch(name):
            die(f"not a variable name: {name}")
    api.project, _ = existing_project(api, app, prompter)
    existing = app_by_subdomain(api, app.subdomain)
    if not existing:
        die(f"no application {app.subdomain} in that project: deploy it first")
    env = env_of(existing)
    new = {name: ask_value(name, prompter) for name in names}
    say(f"{app.subdomain}: " + ", ".join(f"{n} {'changed' if n in env else 'added'}" for n in new) + "; restarting")
    api.call("PATCH", f"{api.apps_path}/{existing['id']}", {"environment": json.dumps({**env, **new})})
    new.clear()
    return restart(api, existing)


def plan_changes(api: Api, existing: dict, app: AppDef, run_as: int, prompter: Prompter) -> dict[str, Any]:
    """The PATCH that brings an existing app in line with the confirmed settings, shown and confirmed first.
    Variables: only the manifest's are compared, merged into the app's own (typed secrets stay). Runtime: kept
    while it still matches runtime_match. Run-as: changed only to a named machine user."""
    current_env = env_of(existing)
    patch: dict[str, Any] = {}
    lines: list[str] = []
    for key, want in (("name", app.name), ("description", app.description), ("cpu", app.cpu), ("memory", app.memory)):
        have = existing.get(key)
        if (float(have or 0) != float(want)) if key in ("cpu", "memory") else (have or "") != want:
            patch[key] = want
            lines.append(f"{key}: {have!r} -> {want!r}")
    runtime = existing.get("runtime_identifier", "")
    if app.runtime_match not in runtime:
        patch["runtime_identifier"] = resolve_runtime(api, app.runtime_match)
        lines.append(f"runtime: {runtime} -> {patch['runtime_identifier']}")
    if bool(existing.get("bypass_authentication")) != app.bypass_authentication:
        patch["bypass_authentication"] = app.bypass_authentication
        was, now = str(not app.bypass_authentication).lower(), str(app.bypass_authentication).lower()
        lines.append(f"bypass_authentication: {was} -> {now}")
    if run_as and existing.get("run_as") != run_as:
        patch["run_as"] = run_as
        lines.append(f"run_as: {existing.get('run_as')} -> {run_as}")
    elif not run_as and existing.get("run_as"):
        say(f"the app runs as user id {existing['run_as']}; that stays (change it in the app's settings)")
    changed = {k: v for k, v in app.env.items() if current_env.get(k) != v}
    for k, v in changed.items():
        if k not in current_env:
            lines.append(f"env {k}: added {'<set>' if is_secret(k) else repr(v)}")
        elif is_secret(k):
            lines.append(f"env {k}: changed")
        else:
            lines.append(f"env {k}: {current_env[k]!r} -> {v!r}")
    if changed:
        patch["environment"] = json.dumps({**current_env, **changed})  # a JSON string, replacing the whole value
    if not lines:
        say(f"{app.subdomain} exists in this project with these settings: the redeploy only updates the code")
        return {}
    say(f"{app.subdomain} exists in this project; the redeploy also changes:")
    for line in lines:
        print(f"    {line}", file=sys.stderr)
    if patch.get("bypass_authentication"):
        say("bypass_authentication true: anyone with the URL can reach the app without logging in to CAI")
        if prompter.ask("Type the subdomain to confirm") != app.subdomain:
            die("stopped: nothing was uploaded or changed")
    if not prompter.yes("Apply these changes and restart?", True):
        die(
            "stopped: nothing was uploaded or changed "
            "(to keep the app's settings, answer the confirmation with its current values)"
        )
    return patch


def apply_changes(api: Api, aid: str, patch: dict[str, Any]) -> None:
    """PATCH, then read back: a PATCH may ignore a value (as `public` notes for false)."""
    if not patch:
        return
    api.call("PATCH", f"{api.apps_path}/{aid}", patch)
    after = api.call("GET", f"{api.apps_path}/{aid}")
    for key, want in patch.items():
        have = after.get(key)
        if key == "environment":
            same = json.loads(have or "{}") == json.loads(want)
        elif key in ("cpu", "memory"):
            same = float(have or 0) == float(want)
        else:
            same = have == want
        if not same:
            shown = "<environment>" if key == "environment" else repr(have)
            say(f"warning: {key} didn't change (still {shown}); set it in the app's settings")


@dataclass
class OldApp:
    """The app under the subdomain the confirmation replaced, and what to do with it."""

    app: dict
    delete: bool = False
    carried: dict[str, str] = field(default_factory=dict)  # its variables, for a new app; never shown


def plan_old_app(api: Api, app: AppDef, new_exists: bool, prompter: Prompter) -> OldApp | None:
    """Asked before anything is uploaded. Deleting waits until the new app runs, so there's always one."""
    old = app_by_subdomain(api, app.previous_subdomain) if app.previous_subdomain else None
    if not old:
        return None
    prev = app.previous_subdomain
    say(f"you changed the subdomain from {prev} to {app.subdomain}")
    plan = OldApp(old)
    if prompter.ask(f"(k)eep {prev} running, or (d)elete it once {app.subdomain} runs", "k").startswith("d"):
        say(f"deleting {prev} is permanent (its files under apps/{prev}/ stay)")
        if prompter.ask(f"Type {prev} to confirm") != prev:
            die("stopped: nothing was uploaded or changed")
        plan.delete = True
    question = f"Copy {prev}'s variables to {app.subdomain}? (values aren't shown; the manifest's own win)"
    if not new_exists and prompter.yes(question, True):
        plan.carried = {k: v for k, v in env_of(old).items() if k not in app.env}
    return plan


def finish_old_app(api: Api, plan: OldApp | None, new_status: str) -> bool:
    """Deletes the old app if asked to and the new one runs. Returns whether it was deleted."""
    if not plan or not plan.delete:
        return False
    sub = plan.app["subdomain"]
    if new_status != "APPLICATION_RUNNING":
        say(f"the new app isn't running ({new_status}): {sub} was NOT deleted")
        return False
    api.call("DELETE", f"{api.apps_path}/{plan.app['id']}")
    say(f"deleted the old app {sub}")
    return True


def create_or_restart(
    api: Api,
    app: AppDef,
    dest: str,
    run_as: int,
    prompter: Prompter,
    existing: dict | None = None,
    patch: dict[str, Any] | None = None,
    carried: dict[str, str] | None = None,
) -> tuple[str, list[str] | None, str]:
    """Returns the app id, the names of the variables typed or carried over (None: an existing app), and its
    status once it settles."""
    if existing:
        apply_changes(api, existing["id"], patch or {})
        return existing["id"], None, restart(api, existing)
    runtime = resolve_runtime(api, app.runtime_match)
    say(f"runtime: {runtime}")
    if app.bypass_authentication:
        say("bypass_authentication is true: anyone with the URL can reach the app without logging in to CAI")
        if prompter.ask("Type the subdomain to confirm") != app.subdomain:
            die("stopped")
    carried = carried or {}
    typed = ask_env(app, prompter, list(carried))
    extra = list(dict.fromkeys([*carried, *typed]))
    say(f"creating {app.name} with the manifest's variables plus: {' '.join(extra) or '(none)'}")
    body: dict[str, Any] = {
        "name": app.name,
        "subdomain": app.subdomain,
        "description": app.description,
        "script": f"{dest}/launcher.py",
        "cpu": app.cpu,
        "memory": app.memory,
        "runtime_identifier": runtime,
        "bypass_authentication": app.bypass_authentication,
        "environment": {**app.env, **carried, **typed},
    }
    if run_as:
        body["run_as"] = run_as
    typed.clear()
    aid = api.call("POST", api.apps_path, body)["id"]  # creating an app starts it
    say("waiting for the app to start (a first start may download uv, a JDK or Node.js)")
    return aid, extra, api.wait(aid, timeout=600)


def write_record(
    path: Path, app: AppDef, dest: str, b: Bundle, project: str, run_as_user: str, prompted: list[str], drop: str = ""
) -> None:
    """The cai-apps manifest's shape plus the manual_deploy block; never a secret value."""
    doc: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
    doc.setdefault(
        "_comment",
        "Written by cai_apps.py deploy after each deploy. Same shape as the cai-apps manifest (runtime_match, "
        "apps[]; script = the uploaded launcher, relative to the target project root), plus a manual_deploy block "
        "per app with the answers of the last deploy. No secret values: prompted_env lists names only.",
    )
    doc["runtime_match"] = app.runtime_match
    manual = {
        "project": project,
        "run_as_user": run_as_user,
        "kind": b.kind,
        "entry": b.entry,
        "start": b.start,
        "python_version": b.python_version,
        "java_major": b.java_major,
        "java_sdk": b.java_sdk,
        "node_major": b.node_major,
        "port_var": b.port_var,
        "required": b.required,
        "prompted_env": prompted,
    }
    entry = {
        "name": app.name,
        "subdomain": app.subdomain,
        "script": f"{dest}/launcher.py",
        "cpu": app.cpu,
        "memory": app.memory,
        "description": app.description,
        "bypass_authentication": app.bypass_authentication,
        "env": app.env_template,
        "manual_deploy": {k: v for k, v in manual.items() if v not in ("", [])},
    }
    doc["apps"] = [a for a in doc.get("apps", []) if a.get("subdomain") not in (app.subdomain, drop)] + [entry]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n")
    path.chmod(0o644)


def cmd_deploy(args: argparse.Namespace, prompter: Prompter | None = None, api: Api | None = None) -> int:
    prompter = prompter or Prompter()
    os.umask(0o077)
    source = args.source.resolve()
    record = source / "deploy" / RECORD
    manifest = args.manifest or next((p for p in (record, source / "deploy" / "apps.json") if p.exists()), None)
    if manifest:
        say(f"app definition from {manifest} (its 'script' is replaced by the generated launcher)")
        app = confirm_app(load_app(manifest, prompter), prompter)
    else:
        app = ask_app(source, prompter)
        show_app(app)
    if not SUBDOMAIN.fullmatch(app.subdomain):
        die(f"subdomain '{app.subdomain}': lowercase letters, digits and dashes only")
    dest = f"apps/{app.subdomain}"
    if args.package_only and args.update_env:
        die("--update-env and --package-only don't go together")
    if not args.package_only:
        api = api or Api(need_project=False)

    if args.update_env:
        status = update_env(api, app, args.update_env, prompter)
        say(f"status: {status}")
        return 0 if status == "APPLICATION_RUNNING" else 1

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        if args.package_only:
            out = args.package_only.resolve()
            out.mkdir(parents=True, exist_ok=True)
            if any(out.iterdir()):
                die(f"{out} is not empty")
        else:
            out = work / "bundle"
            out.mkdir()
        bundle = package(source, out, work, app, prompter)
        if api is None:
            say(f"package only: bundle and launcher are in {out} (upload them to {dest}/)")
            return 0
        api.project, project = choose_project(api, app, prompter)
        say("members of the project (anyone listed can read its app variables, even as a viewer):")
        members = api.collaborators()
        for c in members:
            print(f"    {c['user']['username']} {c.get('permission', '')}", file=sys.stderr)
        if not members:
            print("    (none besides the owner)", file=sys.stderr)
        if not prompter.yes("Continue with this project?", True):
            die("stopped")
        run_as_user, run_as = choose_run_as(api, app, prompter)
        existing = app_by_subdomain(api, app.subdomain)
        patch = plan_changes(api, existing, app, run_as, prompter) if existing else {}  # asked before any upload
        old = plan_old_app(api, app, existing is not None, prompter)
        upload_bundle(api, out, dest, bundle.kind)
        carried = old.carried if old else None
        _, typed, status = create_or_restart(api, app, dest, run_as, prompter, existing, patch, carried)
    prompted = typed if typed is not None else app.last("prompted_env").split()
    say(f"status: {status}")
    deleted = finish_old_app(api, old, status)
    drop = app.previous_subdomain if deleted else ""
    write_record(record, app, dest, bundle, project, run_as_user, prompted, drop=drop)
    say(f"recorded this deploy in {record} (no secret values; commit it)")
    say(f"URL: https://{app.subdomain}.{api.domain}/  (logs: the application's page in the target project)")
    return 0 if status == "APPLICATION_RUNNING" else 1
