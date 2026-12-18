"""Packaging for `cai_apps.py deploy`: the app definition (from the manifest or the deploy record, confirmed by the
user), a bundle the target project can run without the source, and the launcher rendered from launcher_template.py.

A sibling of cai_apps.py and cai_deploy.py: copy the scripts folder together. Standard library only.
"""

from __future__ import annotations

import fnmatch
import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

from cai_apps import expand, is_secret, mask  # sibling script in this folder

VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
EXCLUDE_DIRS = {".git", ".venv", "node_modules", "__pycache__", "keytabs"}
EXCLUDE_FILES = (".env*", "*.pem", "*.key", "*.keytab")  # secrets never go into a tarball
LAUNCHER_TEMPLATE = Path(__file__).with_name("launcher_template.py")
CONSTANTS_BLOCK = re.compile(r"# --- constants:.*?# --- end of constants ---\n", re.DOTALL)


def die(msg: str) -> NoReturn:
    raise SystemExit(f"error: {msg}")


def say(msg: str) -> None:
    print(f"==> {msg}", file=sys.stderr, flush=True)


def natural(s: str) -> list[Any]:
    """Sort key that puts b10 after b7."""
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s)]


class Prompter:
    """Asks on the terminal; tests pass the answers instead."""

    def __init__(self, answers: list[str] | None = None) -> None:
        self.answers = answers

    def _read(self, prompt: str, hidden: bool) -> str:
        if self.answers is not None:
            if not self.answers:
                die(f"no answer left for: {prompt}")
            return self.answers.pop(0)
        try:
            return getpass.getpass(prompt) if hidden else input(prompt)
        except EOFError:
            die("no answer (stdin is closed): run deploy in a terminal")

    def ask(self, prompt: str, default: str = "") -> str:
        return self._read(f"{prompt}{f' [{default}]' if default else ''}: ", False).strip() or default

    def yes(self, prompt: str, default: bool) -> bool:
        return self.ask(f"{prompt} (y/n)", "y" if default else "n").lower().startswith("y")

    def secret(self, prompt: str) -> str:
        return self._read(f"{prompt}: ", True)

    def pick(self, prompt: str, count: int, default: str = "") -> int:
        """A 1-based number from a printed list; returns its 0-based index."""
        while True:
            answer = self.ask(prompt, default)
            if answer.isdigit() and 1 <= int(answer) <= count:
                return int(answer) - 1
            print(f"    a number from 1 to {count}", file=sys.stderr)


@dataclass
class AppDef:
    name: str
    subdomain: str
    cpu: float
    memory: float
    description: str
    bypass_authentication: bool
    runtime_match: str
    env: dict[str, str]  # filled: what the app gets
    env_template: dict[str, str]  # as written in the manifest: what the record keeps
    manual: dict[str, Any] = field(default_factory=dict)  # the manual_deploy block of the last deploy
    previous_subdomain: str = ""  # set when the confirmation changed the subdomain: the app this one may replace

    def last(self, key: str, default: str = "") -> str:
        v = self.manual.get(key)
        if isinstance(v, list):
            return " ".join(map(str, v)) or default
        return str(v) if v not in (None, "") else default


def load_app(manifest: Path, prompter: Prompter, environ: Mapping[str, str] = os.environ) -> AppDef:
    doc = json.loads(manifest.read_text())
    apps = doc.get("apps", [])
    if not apps:
        die(f"{manifest} has no apps")
    if len(apps) > 1:
        for i, a in enumerate(apps, 1):
            print(f"{i:3d}  {a['subdomain']}  ({a.get('name', '')})", file=sys.stderr)
        a = apps[prompter.pick("App number", len(apps))]
    else:
        a = apps[0]
    missing: set[str] = set()
    template = {k: str(v) for k, v in a.get("env", {}).items()}
    env = {k: expand(v, dict(environ), missing) for k, v in template.items()}
    if missing:
        die("unset variables in the manifest env (export them first): " + ", ".join(sorted(missing)))
    return AppDef(
        a.get("name", a["subdomain"]),
        a["subdomain"],
        float(a.get("cpu", 1)),
        float(a.get("memory", 2)),
        a.get("description", ""),
        bool(a.get("bypass_authentication", False)),
        doc.get("runtime_match", ""),
        env,
        template,
        a.get("manual_deploy", {}),
    )


def ask_app(source: Path, prompter: Prompter) -> AppDef:
    say("no manifest: answer a few questions (a cai-apps manifest, deploy/apps.json, skips them)")
    sub = prompter.ask("Subdomain", source.name)
    name = prompter.ask("Application name", sub)
    cpu, mem = float(prompter.ask("CPU", "1")), float(prompter.ask("Memory (GB)", "2"))
    runtime = prompter.ask(
        "Runtime to match (a substring of the runtime image id)", "pbj-workbench-python3.12-standard"
    )
    health = prompter.ask("Health path, liveness only (CDSW_APP_POLLING_ENDPOINT)", "/health")
    env = {"CDSW_APP_POLLING_ENDPOINT": health}
    return AppDef(name, sub, cpu, mem, "", False, runtime, dict(env), dict(env))


def confirm_app(app: AppDef, prompter: Prompter) -> AppDef:
    """Show the settings taken from the manifest and let the user accept or change them. A changed variable is
    recorded as the literal value; a changed subdomain is a new app (the one under the old subdomain stays)."""
    while True:
        show_app(app)
        if prompter.yes("Use these settings?", True):
            return app
        sub = prompter.ask("Subdomain", app.subdomain)
        original = app.previous_subdomain or app.subdomain
        if sub != app.subdomain:
            say(f"{sub} is a different app; once the project is chosen you'll be asked what happens to {original}")
        app.previous_subdomain = "" if sub == original else original
        app.subdomain = sub
        app.name = prompter.ask("Application name", app.name)
        app.cpu = float(prompter.ask("CPU", f"{app.cpu:g}"))
        app.memory = float(prompter.ask("Memory (GB)", f"{app.memory:g}"))
        app.runtime_match = prompter.ask("Runtime to match (a substring of the runtime image id)", app.runtime_match)
        app.bypass_authentication = prompter.yes(
            "Reachable without a CAI login (bypass_authentication)?", app.bypass_authentication
        )
        for k in list(app.env):
            if is_secret(k):  # shouldn't be in a manifest, but don't echo it if it is
                value = prompter.secret(f"    {k} (hidden; empty keeps it)") or app.env[k]
            else:
                value = prompter.ask(f"    {k}", app.env[k])
            if value != app.env[k]:
                app.env[k] = app.env_template[k] = value


def show_app(app: AppDef) -> None:
    print(
        f"    {app.name} ({app.subdomain}): cpu {app.cpu:g}, memory {app.memory:g} GB, "
        f"runtime *{app.runtime_match}*, bypass_authentication {str(app.bypass_authentication).lower()}",
        file=sys.stderr,
    )
    for k, v in sorted(mask(app.env).items()):
        print(f"    {k}={v}", file=sys.stderr)


@dataclass
class Bundle:
    kind: str = ""
    pkg: str = ""
    wheel: str = ""
    entry: str = ""
    start: str = ""
    python_version: str = ""
    java_major: str = ""
    java_sdk: str = ""
    node_major: str = ""
    node_version: str = ""
    node_sha256: str = ""
    port_var: str = ""
    required: list[str] = field(default_factory=list)


def run_step(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    rc = subprocess.run(cmd, check=False, cwd=cwd, env=env).returncode
    if rc:
        die(f"{' '.join(cmd[:3])} ... exited with {rc}")


def fetch_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.read().decode()


def detect_kind(source: Path) -> str:
    if (source / "pyproject.toml").exists():
        return "python"
    if any((source / f).exists() for f in ("pom.xml", "build.gradle", "build.gradle.kts")):
        return "java"
    return "node" if (source / "package.json").exists() else "other"


def package_python(source: Path, out: Path, work: Path, app: AppDef, b: Bundle, prompter: Prompter) -> None:
    try:
        import tomllib
    except ImportError:
        die("packaging a Python app needs Python 3.11 or newer (tomllib): run this with uv run --script")
    uv = shutil.which("uv") or die("uv not found")
    if not (source / "uv.lock").exists():
        die(f"no uv.lock in {source}: run 'uv lock' first")
    m = re.search(r"python(\d+\.\d+)", app.runtime_match)
    b.python_version = prompter.ask(
        "Python version of the target runtime", app.last("python_version", m.group(1) if m else "3.12")
    )
    say(f"building the wheel and downloading every dependency as a wheel for Python {b.python_version}")
    run_step([uv, "build", "-q", "--wheel", "--out-dir", str(work / "dist")], cwd=source)
    requirements = out / "requirements.txt"
    export = [uv, "export", "-q", "--frozen", "--no-dev", "--no-emit-project", "--no-header", "-o", str(requirements)]
    run_step(export, cwd=source)
    if not requirements.read_text().strip():  # CAI's files API rejects an empty upload ("rpc error: ... EOF")
        requirements.write_text("# no runtime dependencies\n")
    (out / "wheelhouse").mkdir()
    platforms = ["--platform", "manylinux2014_x86_64", "--platform", "manylinux_2_28_x86_64"]
    run_step(
        [shutil.which("uvx") or "uvx", "-q", "--from", "pip", "pip", "download", "-q", "--no-deps"]
        + ["--only-binary=:all:", "--python-version", b.python_version, *platforms, "--implementation", "cp"]
        + ["-r", str(requirements), "-d", str(out / "wheelhouse")]
    )
    wheel = next((work / "dist").glob("*.whl"))
    shutil.copy2(wheel, out / "wheelhouse" / wheel.name)
    b.wheel = wheel.name
    project = tomllib.loads((source / "pyproject.toml").read_text()).get("project", {})
    b.pkg = re.sub(r"[-_.]+", "-", project["name"]).lower()
    first_script = next(iter(project.get("scripts", {})), "")
    b.entry = prompter.ask("Command to run (a [project.scripts] entry)", app.last("entry", first_script))
    if not b.entry:
        die("no command to run")


def package_java(source: Path, out: Path, app: AppDef, b: Bundle, prompter: Prompter) -> None:
    jars = sorted(
        (
            p
            for d in ("target", "build/libs")
            for p in (source / d).glob("*.jar")
            if not p.name.startswith("original-") and not re.search(r"-(plain|sources|javadoc)\.jar$", p.name)
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    hint = "Jar to deploy (build it first: ./mvnw package, or ./gradlew bootJar)"
    jar = Path(prompter.ask(hint, str(jars[0]) if jars else ""))
    if not jar.is_file():
        die(f"no jar at '{jar}'")
    shutil.copy2(jar, out / "app.jar")
    # The runtimes have no suitable JDK: the launcher installs SDKMAN and this JDK on first start.
    b.java_major = prompter.ask("Java version the app needs (major)", app.last("java_major", "21"))
    newest = ""
    try:
        listing = fetch_text("https://api.sdkman.io/2/candidates/java/linuxx64/versions/all").strip().split(",")
        ids = [v for v in listing if v.endswith("-tem") and re.match(re.escape(b.java_major) + r"[.+-]", v)]
        newest = max(ids, key=natural) if ids else ""
    except OSError as e:
        say(f"could not list SDKMAN's JDKs ({e}); type an identifier")
    if app.last("java_sdk").startswith((b.java_major + ".", b.java_major + "+", b.java_major + "-")):
        newest = app.last("java_sdk")  # keep the JDK of the last deploy
    b.java_sdk = prompter.ask(
        "JDK for SDKMAN to install (an identifier from 'sdk list java'; newest Temurin by default)", newest
    )
    if not b.java_sdk:
        die("no JDK identifier")


def fetch_node(work: Path, app: AppDef, b: Bundle, prompter: Prompter) -> Path:
    """Newest Node.js release of a major version, checked against nodejs.org's SHASUMS256.txt; returns its bin."""
    b.node_major = prompter.ask("Node.js version the app needs (major)", app.last("node_major", "22"))
    releases = json.loads(fetch_text("https://nodejs.org/dist/index.json"))
    b.node_version = next((r["version"] for r in releases if r["version"].startswith(f"v{b.node_major}.")), "")
    if not b.node_version:
        die(f"no Node.js {b.node_major} release on nodejs.org")
    name = f"node-{b.node_version}-linux-x64.tar.xz"
    sums = fetch_text(f"https://nodejs.org/dist/{b.node_version}/SHASUMS256.txt")
    b.node_sha256 = next((line.split()[0] for line in sums.splitlines() if line.endswith(f"  {name}")), "")
    if not b.node_sha256:
        die(f"no checksum for {name}")
    say(f"downloading {name}")
    archive = work / name
    urllib.request.urlretrieve(f"https://nodejs.org/dist/{b.node_version}/{name}", archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != b.node_sha256:
        die(f"checksum mismatch for {name}")
    with tarfile.open(archive) as t:
        t.extractall(work, filter="data")
    say(f"Node.js {b.node_version} (sha256 checked); the app downloads and checks the same build on first start")
    return work / f"node-{b.node_version}-linux-x64" / "bin"


def copy_tree(source: Path, dest: Path) -> None:
    def ignore(folder: str, names: list[str]) -> set[str]:
        return {n for n in names if n in EXCLUDE_DIRS or any(fnmatch.fnmatch(n, g) for g in EXCLUDE_FILES)}

    shutil.copytree(source, dest, ignore=ignore, symlinks=True)


def package_tree(source: Path, out: Path, work: Path, app: AppDef, b: Bundle, prompter: Prompter) -> None:
    """node or other: a tarball of the folder; node also gets production node_modules."""
    tree = work / "tree"
    copy_tree(source, tree)
    if b.kind == "node":
        if not (source / "package-lock.json").exists():
            die(f"no package-lock.json in {source}")
        node_bin = fetch_node(work, app, b, prompter)
        say(f"installing production dependencies with Node.js {b.node_version} (npm ci --omit=dev)")
        node_env = {**os.environ, "PATH": f"{node_bin}:{os.environ.get('PATH', '')}"}
        run_step(["npm", "ci", "--omit=dev", "--no-audit", "--no-fund"], cwd=tree, env=node_env)
    files = sorted(str(p.relative_to(tree)) for p in tree.rglob("*") if p.is_file() and "node_modules" not in p.parts)
    say("files in the tarball (secrets like .env*, *.pem, *.key and keytabs are left out):")
    for f in files[:40]:
        print(f"    {f}", file=sys.stderr)
    if len(files) > 40:
        print(f"    ... and {len(files) - 40} more", file=sys.stderr)
    if not prompter.yes("Upload these files?", False):
        die("stopped")
    with tarfile.open(out / "app.tar.gz", "w:gz") as t:
        t.add(tree, arcname=".")
    default_start = app.last("start", "npm start" if b.kind == "node" else "")
    b.start = prompter.ask("Start command, run with bash in the unpacked folder", default_start)
    if not b.start:
        die("no start command")


def render_launcher(b: Bundle, app_dir: str) -> str:
    """launcher_template.py with its constants block replaced by this app's values."""
    consts = {
        "KIND": b.kind,
        "APP_DIR": app_dir,
        "PKG": b.pkg,
        "WHEEL": b.wheel,
        "ENTRY": b.entry,
        "START": b.start,
        "PORT_VAR": b.port_var,
        "REQUIRED": tuple(b.required),
        "JAVA_SDK": b.java_sdk,
        "NODE_VERSION": b.node_version,
        "NODE_SHA256": b.node_sha256,
    }
    template = LAUNCHER_TEMPLATE.read_text()
    block = "".join(f"{k} = {v!r}\n" for k, v in consts.items())
    rendered, n = CONSTANTS_BLOCK.subn(lambda _: block, template)
    if n != 1:
        die(f"{LAUNCHER_TEMPLATE} has no constants block")
    return rendered


def package(source: Path, out: Path, work: Path, app: AppDef, prompter: Prompter) -> Bundle:
    b = Bundle()
    b.kind = prompter.ask("App type (python, java, node, other)", app.last("kind", detect_kind(source)))
    if b.kind == "python":
        package_python(source, out, work, app, b, prompter)
    elif b.kind == "java":
        package_java(source, out, app, b, prompter)
    elif b.kind in ("node", "other"):
        package_tree(source, out, work, app, b, prompter)
    else:
        die(f"unknown app type {b.kind}")
    # cai-apps: the launcher sets only values generated at start, i.e. the program's own port variable. Its name
    # belongs to the program (its docs, not a guess); host and fixed settings go in the app environment.
    b.port_var = prompter.ask(
        "Port variable the program reads, filled from CDSW_APP_PORT (empty: it reads CDSW_APP_PORT itself)",
        app.last("port_var"),
    )
    if b.port_var and not VAR_NAME.fullmatch(b.port_var):
        die(f"not a variable name: {b.port_var}")
    b.required = prompter.ask(
        "Variables it can't start without, space-separated (the launcher fails fast, naming them)",
        app.last("required"),
    ).split()
    (out / "launcher.py").write_text(render_launcher(b, f"apps/{app.subdomain}"))
    files = [p for p in out.rglob("*") if p.is_file()]
    say(f"bundle: {len(files)} files, {sum(p.stat().st_size for p in files) / 1048576:.1f} MB")
    return b
