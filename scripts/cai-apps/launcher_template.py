"""CAI Application launcher written by cai_apps.py deploy (cai-apps skill rules): installs the uploaded
bundle when it changed, then runs the program in the foreground and exits with its status.

CAI runs this in a Python kernel, so paths come from PROJECT_ROOT (default /home/cdsw), never __file__.
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

# --- constants: cai_package.py replaces this block with the app's values when it renders the launcher ---
KIND = "other"  # python, java, node or other
APP_DIR = "apps/example"  # the app's folder, relative to the project root
PKG = ""  # python: the package name, as `uv tool list` shows it
WHEEL = ""  # python: the app's wheel in wheelhouse/
ENTRY = ""  # python: the console script to run
START = "true"  # node, other: the start command, run with bash in the unpacked folder
PORT_VAR = ""  # the program's own port variable, filled from CDSW_APP_PORT ("" if it reads CDSW_APP_PORT)
REQUIRED = ()  # variables the program can't start without
JAVA_SDK = ""  # java: the SDKMAN identifier of the JDK
NODE_VERSION = ""  # node: the Node.js release, e.g. v22.12.0
NODE_SHA256 = ""  # node: the sha256 of node-<version>-linux-x64.tar.xz
# --- end of constants ---


def log(msg):
    print(f"[launcher] {msg}", flush=True)


port = os.environ.get("CDSW_APP_PORT") or sys.exit("CDSW_APP_PORT is not set: run this as a Cloudera AI Application.")
missing = [v for v in REQUIRED if not os.environ.get(v)]
if missing:
    sys.exit(f"[launcher] not set: {', '.join(missing)}. Set them on the CAI Application.")
root = Path(os.environ.get("PROJECT_ROOT", "/home/cdsw"))  # fixed path, never __file__
app = root / APP_DIR
env = {**os.environ}  # only generated or CAI-derived values are added below
if PORT_VAR:
    env[PORT_VAR] = port
stamp = app / ".bundle"  # digest of the installed bundle: reinstall only when it changed


def digest(*paths):
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def step(cmd, step_env=None):
    rc = subprocess.run(cmd, check=False, env=step_env or env).returncode
    if rc:
        log(f"{' '.join(map(str, cmd[:3]))} ... exited with {rc}")
        sys.exit(rc)


def download(url):
    fd, path = tempfile.mkstemp(prefix="launcher-")
    os.close(fd)
    urllib.request.urlretrieve(url, path)
    return path


def install_jdk(sdk):
    """SDKMAN (once per project) and then the JDK JAVA_SDK, both under sdk (the project's ~/.sdkman)."""
    sdk_env = {**env, "SDKMAN_DIR": str(sdk)}
    if not (sdk / "bin/sdkman-init.sh").exists():
        log(f"SDKMAN not found in {sdk}: installing it (rcupdate=false: shell rc files are left alone)")
        step(["bash", download("https://get.sdkman.io?rcupdate=false")], sdk_env)
    config = sdk / "etc/config"  # no questions, no colour codes in the app log
    keep = [
        line
        for line in config.read_text().splitlines()
        if not line.startswith(("sdkman_auto_answer=", "sdkman_colour_enable="))
    ]
    config.write_text("\n".join(keep + ["sdkman_auto_answer=true", "sdkman_colour_enable=false"]) + "\n")
    log(f"installing JDK {JAVA_SDK} with SDKMAN")
    step(["bash", "-c", 'source "$SDKMAN_DIR/bin/sdkman-init.sh" && sdk install java "$1"', "sdk", JAVA_SDK], sdk_env)


def install_node(target):
    """The Node.js build chosen at packaging, checked against the sha256 recorded then."""
    name = f"node-{NODE_VERSION}-linux-x64.tar.xz"
    log(f"Node.js {NODE_VERSION} not found in {target.parent}: downloading {name} from nodejs.org")
    path = download(f"https://nodejs.org/dist/{NODE_VERSION}/{name}")
    if hashlib.sha256(Path(path).read_bytes()).hexdigest() != NODE_SHA256:
        sys.exit(f"[launcher] {name}: sha256 differs from the one recorded at packaging; not using it")
    staging = target.parent / f".{target.name}.partial"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    with tarfile.open(path) as t:
        t.extractall(staging, filter="data")
    (staging / target.name).rename(target)
    shutil.rmtree(staging)
    os.unlink(path)


if KIND == "python":
    # cai-apps: Python runs through uv; a packaged app is a uv tool whose executable is run directly.
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    if not Path(uv).exists():
        log("uv not found: installing it from PyPI (pip install --user uv)")
        step([shutil.which("python3") or sys.executable, "-m", "pip", "install", "--user", "--quiet", "uv"])
        uv = str(Path.home() / ".local/bin/uv")
    tools, house = app / "tools", app / "wheelhouse"
    env.update(UV_TOOL_DIR=str(tools), UV_TOOL_BIN_DIR=str(tools / "bin"))  # paths built at start
    want = digest(app / "requirements.txt", *house.glob("*.whl"))
    if not stamp.exists() or stamp.read_text() != want:
        log(f"new bundle: installing {WHEEL} as a uv tool from the uploaded wheels (no index)")
        step(
            [
                uv,
                "--color",
                "never",
                "tool",
                "install",
                "--force",
                "--offline",
                "--no-index",
                "--find-links",
                str(house),
                "--constraints",
                str(app / "requirements.txt"),
                "--python",
                shutil.which("python3") or sys.executable,
                str(house / WHEEL),
            ]
        )
        stamp.write_text(want)
    exe = tools / PKG / "bin" / ENTRY
    if not exe.exists():
        sys.exit(f"[launcher] {exe} does not exist: is {ENTRY!r} a [project.scripts] entry of {PKG}?")
    cmd, cwd = [str(exe)], app
elif KIND == "java":
    # an explicit JDK: JAVA_HOME from the app environment, else JAVA_SDK installed with SDKMAN
    if os.environ.get("JAVA_HOME"):
        java, source = Path(os.environ["JAVA_HOME"]) / "bin/java", "JAVA_HOME"
    else:
        sdk = Path(os.environ.get("SDKMAN_DIR") or Path.home() / ".sdkman")
        java, source = sdk / "candidates/java" / JAVA_SDK / "bin/java", f"SDKMAN {JAVA_SDK}"
        if not java.exists():
            install_jdk(sdk)
    if not java.exists():
        sys.exit(f"[launcher] no java at {java} ({source})")
    log(f"java: {java} ({source})")
    cmd, cwd = [str(java), "-jar", str(app / "app.jar")], app
else:
    current, want = app / "current", digest(app / "app.tar.gz")
    if not current.is_dir() or not stamp.exists() or stamp.read_text() != want:
        log("new bundle: unpacking it")
        shutil.rmtree(current, ignore_errors=True)
        current.mkdir()
        with tarfile.open(app / "app.tar.gz") as t:
            t.extractall(current, filter="data")
        stamp.write_text(want)
    if KIND == "node":
        # NODE_HOME from the app environment, else the build chosen at packaging, under the project's home
        if os.environ.get("NODE_HOME"):
            node_dir, source = Path(os.environ["NODE_HOME"]), "NODE_HOME"
        else:
            node_dir, source = (
                Path.home() / ".local/share/node" / f"node-{NODE_VERSION}-linux-x64",
                f"Node.js {NODE_VERSION}",
            )
            if not (node_dir / "bin/node").exists():
                install_node(node_dir)
        if not (node_dir / "bin/npm").exists():
            sys.exit(f"[launcher] no npm in {node_dir}/bin ({source})")
        env["PATH"] = f"{node_dir}/bin:{env.get('PATH', '')}"  # a PATH prepend: built at start
        log(f"node: {node_dir}/bin ({source})")
    cmd, cwd = ["bash", "-c", START], current

log(f"starting the {KIND} app on 127.0.0.1:{port}" + (f" ({PORT_VAR})" if PORT_VAR else "") + f": {' '.join(cmd)}")
sys.exit(subprocess.run(cmd, check=False, cwd=cwd, env=env).returncode)
