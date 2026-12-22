# Workloads Report

A read-only web report of every Cloudera AI (CAI) workload: sessions, applications, job runs, models, Spark executors and workers. Filter by date range, workload type, status, project, name and user to see:

- counts of workloads, users and projects
- a timeline of workloads, vCPU-hours or memory GiB-hours
- CPU, memory and GPU hours by application, project, user and workload type
- requested vCPU and memory per user, and what is running now
- the languages (kernels) projects use
- a paged table of the workloads themselves

It is built only on the CAI API. It never touches CAI's database. It runs as a CAI Application.

## Safety

- **Read-only.** The app only sends `GET`s to CAI, and only to the export, usage and projects endpoints.
- **Keys stay on the server.** The two API keys are app variables. They are never sent to the browser, logged or written to the store. The v1 key is sent to one path on the configured CAI host only.
- **Access.** Run it with `bypass_authentication: false` in a private project, so only that project's collaborators can open it.
- **Local copy.** The store names users and projects. It lives in a folder with mode 700 and a file with mode 600.
- **Front end.** Every value from the API is written as text, never as HTML. Chart.js and Bootstrap CSS are vendored, with no CDNs.

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/). The app itself uses the standard library only.
- Two keys from an account with the **MLAdmin** role. Other keys see only their owner's workloads, or get 403 on the export.
  - an API v2 key
  - a legacy API v1 key

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CAI_API_KEY` | (required) | MLAdmin API v2 key; store it as a secret. Don't use the injected `CDSW_APIV2_KEY`, which belongs to the run-as account |
| `CAI_API_V1_KEY` | (required) | MLAdmin legacy API v1 key, for the site export; store it as a secret |
| `CAI_HOST` | `https://$CDSW_DOMAIN` | CAI address |
| `CAI_CA_BUNDLE` | (system) | CA bundle for CAI's certificate |
| `WR_CACHE_DB` | `.cache/cai_cache.sqlite3` | The store's file. Give each running copy its own: two processes must not write the same file |
| `WR_LOG_LEVEL` | `INFO` | Log level |
| `CDSW_APP_PORT` / `WR_PORT` | `8100` | Listen port (`CDSW_APP_PORT` is set by CAI) |

Without both keys, the page shows an alert and the API answers 503.

## How it works

- **Sources:**
  - Every workload except models comes from the v1 site export (`/api/v1/site/dashboards/export`), which returns them all as CSV.
  - Models come from API v2 usage (`/api/v2/usage`). So does the "OOM killed" mark, which the export lacks.
  - The project count comes from `/api/v2/projects`.
- **Store:** [store.py](src/workloads_report/store.py) keeps a SQLite copy of the workloads, and every answer comes from it.
- **Syncing:**
  - **First start, or after a format change:** a full sync reads the export month by month, newest first. Requests wait for it.
  - **Background:** once the data is older than a minute, a request starts one background sync and gets the stored data meanwhile. That sync reads only what is new, plus the days with unfinished workloads, since those still change.
  - **"Refresh data":** syncs at once.
  - **"Fetch all":** reads everything again (at most every 10 minutes) and drops workloads CAI no longer lists.
- **Hours:** vCPU or GiB × duration. A running workload counts up to now, and its hours count on the day it started.
- **Time zones:** the browser sends its time zone. Dates, months and the timeline are cut in it, and times are shown in it. The store keeps UTC.
- **Server:** [server.py](src/workloads_report/server.py) is a standard-library `ThreadingHTTPServer`.
  - The page is at `/`.
  - The JSON API is `api/workloads` (with `/summary`, `/options`, `/allocated`, `/projects`, and `POST /refresh`, which takes `?all=1` for "fetch all"), plus `api/config`.
  - `/health` is a liveness check that never calls CAI.
  - CAI errors come back as 502.
- **Front end:** plain JavaScript in [static/](src/workloads_report/static/). Filters live in the URL, so a view can be bookmarked or shared.

## Development

```bash
uv sync                  # dev tools: pytest, pyright, black
uv run pytest -q         # tests (no CAI needed; they use a fake CAI)
uv run pyright           # type check; keep it at 0 errors and 0 warnings
uv run black .           # format (line length 120)
```

Run locally against CAI, with a store of its own:

```bash
CAI_API_KEY=... CAI_API_V1_KEY=... CDSW_DOMAIN=... WR_CACHE_DB=/tmp/wr.sqlite3 env -u CDSW_APP_PORT WR_PORT=8101 uv run workloads-report
```

Then open `http://localhost:8101/`.

To run the same checks before every commit, enable the repository's hook once per clone:

```bash
git config core.hooksPath .githooks
```

The hook also runs [check_pii.py](scripts/check_pii.py) on the lines being committed. It blocks:

- IPv4 addresses outside the loopback and documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`)
- email addresses outside `example.com`, `example.org` and `example.net`
- any term from `.git/info/pii-denylist`, a per-clone list of real usernames, names and hosts (one per line) that git never commits

Use fakes in tests and fixtures (`alice`, `192.0.2.10`, `bob@example.com`). If a flagged line is fine, add `pii-ok` to it.

## Deployment

The app is deployed as a CAI Application with the vendored [cai-apps](scripts/cai-apps/README.md) script. The manifest is [deploy/apps.json](deploy/apps.json).

```bash
uv run --script scripts/cai-apps/cai_apps.py deploy .                              # deploy or redeploy
uv run --script scripts/cai-apps/cai_apps.py deploy . --update-env CAI_API_KEY     # change a key, then restart
uv run --script scripts/cai-apps/cai_apps.py deploy . --package-only <empty dir>   # build the bundle only, no API calls
```

- **What it asks for:** the target project and the run-as user. It prompts for both keys without echoing them.
- **The record:** it records the answers (never the key values) in `deploy/apps.manual.json`, which git ignores, and the next redeploy reuses them. Keep that file in your clone.
- **Where to deploy:** use a project of its own, because every member of a project can read its apps' variables, including the keys. Run the app as an account that no other app uses.
- **After a deploy:** the first start after a change to `cai.py` or `store.py` runs a full sync, so the page waits for it once.
