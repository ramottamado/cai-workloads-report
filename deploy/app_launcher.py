"""CAI Application launcher: install the project's dependencies with uv and run it from source.

CAI runs this in a Jupyter kernel, so the project root is a fixed path, never __file__.
"""

import logging, os, shutil, subprocess, sys
from pathlib import Path

# same format as the app (workloads_report.server.LOG_FORMAT); own handler, because the Jupyter kernel
# CAI runs this in may have set up logging already
log = logging.getLogger("workloads_report.launcher")
_handler = logging.StreamHandler(sys.stderr)
_handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
log.addHandler(_handler)
log.setLevel(logging.INFO)
log.propagate = False

if not os.environ.get("CDSW_APP_PORT"):
    sys.exit("CDSW_APP_PORT is not set: run this as a Cloudera AI Application.")
if not os.environ.get("CAI_API_KEY"):
    log.warning("CAI_API_KEY is not set: the report will say so (cai_apps.py set workloads-report CAI_API_KEY=@<file>)")

env = {**os.environ}
uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
if not Path(uv).exists():
    sys.exit("uv not found: run `pip install --user uv`")

root = Path(os.environ.get("PROJECT_ROOT", "/home/cdsw")) / "workloads-report"
if not (root / "pyproject.toml").exists():
    sys.exit(f"no project in {root}")
log.info("running from source in %s (uv %s)", root, uv)
rc = subprocess.run([uv, "sync", "--frozen", "--no-dev", "--inexact"], cwd=root, env=env).returncode
if rc:
    sys.exit(rc)
sys.exit(subprocess.run([uv, "run", "--frozen", "--no-sync", "workloads-report"], cwd=root, env=env).returncode)
