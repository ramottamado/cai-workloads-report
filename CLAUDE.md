# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project purpose

Workloads Report: a read-only web report of every Cloudera AI workload (sessions, applications, jobs, models, spark executors, workers), built **only on the CAI API**: the v1 site dashboards export for everything but models, and v2 usage for models and OOM kills. It keeps its own SQLite copy of the workloads (the store) and never touches CAI's database. It runs as the CAI Application `workloads-report`.

It started as the `/workloads` page of `/home/cdsw/user-events-monitoring` (the `event-monitor` app) and was split out on 2026-12-16, from that repo's commit `945bde8`; its history up to then is there. Requests to `/workloads` and `/sessions` (its old addresses) redirect to `/`.

## Commands

```bash
uv sync                      # dev tools (pytest, pyright, black); no runtime dependencies (stdlib only)
uv run pytest -q             # all tests (no CAI needed: tests/mock_usage.py's FakeCai fakes the export, usage and projects)
uv run pytest tests/test_cai.py::test_month_filter -q   # one test
uv run pyright               # keep at 0 errors, 0 warnings
uv run black .               # format (line length 120, in pyproject.toml)
CAI_API_KEY=... CAI_API_V1_KEY=... CDSW_DOMAIN=... WR_CACHE_DB=/tmp/wr.sqlite3 env -u CDSW_APP_PORT WR_PORT=8101 uv run workloads-report   # local run
```

A local run needs its own `WR_CACHE_DB`: the default is the deployed app's store (`.cache/` in this repo), and two processes must not write it.

Tests: `test_cai.py` (API client, filters, paging, times), `test_store.py` (row mapping, filter rules, OOM marks, paging), `test_report.py` (calculations; full, incremental and fetch-all syncs; refresh; time zones, with an injected clock), `test_server.py` (routes).

Env:
- `CAI_API_KEY`: a dedicated **MLAdmin** API v2 key, a masked secret on the app. Never use the injected `CDSW_APIV2_KEY`, which belongs to the run-as account.
- `CAI_API_V1_KEY`: an MLAdmin's legacy API v1 key (masked), the same key as job-monitoring's `CML_API_V1_KEY`. **Required** since 2026-12-17: every workload but the models comes from the v1 site export. Without either key the page shows an alert and the API answers 503.
- `CAI_HOST` defaults to `https://$CDSW_DOMAIN`. `CAI_CA_BUNDLE` is optional.
- `WR_CACHE_DB` (default `.cache/cai_cache.sqlite3` under the working directory, i.e. the repo when deployed; gitignored) is the store's file. `WR_LOG_LEVEL` (INFO). The port comes from `CDSW_APP_PORT`, else `WR_PORT`, else 8100.

## Architecture

Since 2026-12-17 the report reads CAI into a local store and answers everything from it (the user's design: a full fetch the first time and after a format change, then only what is new). Before, it paged the v2 usage API per filter with a 5,000-record cap, which cut prod's single months (16,824 workloads in 2026-12) to the newest 30%.

- `src/workloads_report/cai.py`: `CaiApi`, the API client (stdlib urllib, GETs only).
  - `export(start, end)`: GET `/api/v1/site/dashboards/export` (`start_min`/`start_max` ISO, `order_by=created_at`, `order_sort=desc`, `apiv2=false`), Basic auth with the v1 key as the user name, sent only to that one path on our host. Streams the CSV into dicts.
  - `usage(search, since)`: every page of `/api/v2/usage` (Bearer v2 key), with `with_token()` repeating the filters the server used.
  - `count_projects()`: `/api/v2/projects?include_all_projects=true`.
  - `parse_time()` and `iso()`: the store's time format is `YYYY-MM-DDTHH:MM:SSZ` (UTC), so times sort and compare as text.
- `src/workloads_report/filters.py`: `Filters` (frozen), `parse_filters()`, `parse_range()` (`parse_day()`, `parse_month()`), `month_list()`, `parse_paging()` (page from 1, `PAGE_SIZES`), `FilterError` (HTTP 400), and `timeline()`, which zero-fills per day, or per month for all time and ranges over 92 days (`MAX_DAILY_BUCKETS`).
  - **Date range** (brought back by the user, 2026-12-18, after a spell of month-only): `from`/`to` (`YYYY-MM-DD`, days in the viewer's zone, `to` inclusive, either end may be left out), or `month=YYYY-MM` (old links and API callers; with `from`/`to` too it is a 400), or all time. `from` after `to` is a 400. With no type (or `type=all`) every type is shown.
  - **The viewer's time zone** (the user's choice, 2026-12-17): every API call carries `tz`, the browser's IANA zone (`Intl…timeZone`), validated by `zone()` (zoneinfo; a bad name or a path is a 400). Months and the per-day timeline are cut in it (`local_midnight()`, UTC bounds in `where()`), and so is the month list. The store keeps UTC; the page shows times in local time (`fmtTime`, "Data as of 18:31 GMT+7"), with the UTC time in the cell's tooltip.
- `src/workloads_report/store.py`: `WorkloadStore`, SQLite at `WR_CACHE_DB`.
  - Tables: `workloads` (one row per workload: id, created_at, type, status, creator, owner, project, name, cpu, memory, gpu, duration, kernel, message, source `export`|`usage`), `oom` (ids the usage API marks `oom_killed`, kept apart so a row read again keeps its mark), `meta` (version, synced_at, fetched_all_at, failed_newest, all_projects, projects_at). The old answer-cache table `cache` is dropped on open.
  - `from_export()`: Pod Type `job-run` becomes `job` and `spark-executor` becomes `spark executor`. An empty Pod Type is a `job` when it has a Job Id (141 of 156 here, failed starts in 2026-09/10), else a `session`. `worker` and `spark executor` are their **own types**, by the user's choice: they are pods spawned by a session or job (each has a Parent Id), so they add to the counts.
  - `from_usage()` (models): the owner comes from `project_info.url` (`…/api/v1/projects/<owner>/<slug>`).
  - `where()`: the page's filters as SQL, matching as the usage API does: substrings ignoring case (ASCII `lower`) for type, status, project and name (the name filter also matches the project), and the **username exact and case-sensitive**.
  - The file is on the shared project filesystem: one connection behind a lock, the default rollback journal (no WAL), folder 700 and file 600 (it names users and projects).
- `src/workloads_report/report.py`: the calculations (`summarize`, `usage_timeline`, `allocated_by_user`, `project_languages`, `table_row`) and `WorkloadsService`.
  - **Sync.** `STORE_VERSION` is a hash of `cai.py` and `store.py`. When it differs from the store's, or the store was never synced, the store is emptied and filled by a **full sync**: the export month by month, newest first, until 12 empty months in a row (`EMPTY_MONTHS_STOP`). Requests wait for it (2.4 s here for 1,477 rows).
  - After that, a request finding data older than `SYNC_TTL` (60 s) starts one background sync and is answered from the store as it is. A failing background sync is logged and retried only after another `SYNC_TTL`, by the service's clock.
  - An **incremental sync** reads the export since the newest stored export row less `OVERLAP` (1 day), then each older day that has a workload in `UNFINISHED` (running, pending, starting, scheduling, stopping, unknown), because those still change. It also reads every model (usage `workload_type=model`, replacing source `usage`), the failed workloads since the newest one seen less a day (usage `status=failed`, for `oom_killed`; all of them the first time), and the project count every 10 minutes.
  - `refresh()` ("Refresh data", `POST api/workloads/refresh`) runs a sync now and waits. When the store's `synced_at` is under 30 s old it answers at once with `skipped: true` and calls nothing (the page shows "(already up to date)"); this holds across restarts. After a failed refresh the next try waits 30 s (429), by the service's clock.
  - **"Fetch all"** (`POST api/workloads/refresh?all=1`, after a confirm on the page) reads everything again **over the stored rows**: the page keeps answering from them meanwhile, and a failure leaves them as they were. It then deletes the export rows CAI no longer lists (`delete_missing`), unless it saw fewer than half of them (`KEEP_AT_LEAST`, more likely a CAI glitch), and re-reads every failed workload and the project count. At most once per 10 minutes, counted from `fetched_all_at` in the store (set by every full sync, the first one included), so a restart doesn't reset it.
  - Answers are kept in memory until the next sync (`_answer`, at most 500). They carry `fetched_at` (the store's `synced_at`), which the page shows as "Data as of".
  - Hours: vCPU or GiB × duration. A running workload counts until now (the export gives running ones a live duration too). A workload's hours count on the day it started.
  - The "# of projects" card shows the number of projects in CAI (`all_projects`, from API v2, counted every 10 minutes) as its big number, and the projects with workloads matching the filters as its subtitle (the user's choice, 2026-12-17).
  - Projects are told apart by owner and name (`project_key`), because names repeat across owners. The export has no project slug or id, and usage's `project_info.id` isn't per project.
  - Languages: a workload's `kernel` (the export's `Kernel`); a project counts under every kernel its matching workloads used. Models have none.
  - The summary's `hours_by[breakdown][measure]` (breakdowns `application`, `project`, `user`, `type`; measures `cpu`, `memory`, `gpu`; largest first, zeros left out) feeds the page's 12 donuts. Applications are named `name · project`, because names repeat across projects; only applications count in that breakdown.
  - `allocated_now()` (running now) ignores the date range and status filters but keeps the others.
- `src/workloads_report/server.py`: stdlib `ThreadingHTTPServer`.
  - The page is at `/`. Routes: `static/*`, `api/config` (`cai_api` true when both keys are set, and the `Remote-User` header; never a key), `api/workloads` (`page`, `size`), `api/workloads/summary`, `api/workloads/options`, `api/workloads/allocated`, `api/workloads/projects`, `POST api/workloads/refresh` (`?all=1`: fetch all), and `/health`. Every data route takes `tz`.
  - `/health` is liveness only: it never calls CAI and isn't logged.
  - CAI errors return 502 with CAI's message, and a missing key returns 503.
- `src/workloads_report/static/`: `index.html`, `workloads.js` and `common.js` (shared helpers: `el`, `link` (http(s) only), `getJson`, the filter form and URL helpers, `barChart` (optionally clickable), `doughnutChart`, the palette).
  - The page uses vanilla JS with Bootstrap 5.3.9 CSS and Chart.js 4.6.3 vendored in `static/vendor/`. No CDNs and no Bootstrap JS. Chart.js was checked against npm's sha512 and its source-map line removed.
  - Use relative URLs only (`api/...`). Every value from the API is written with `textContent`, never `innerHTML`. Filters live in the URL query string, and the applied filters (`state.filters`) are separate from the form.
  - The workload table pages by number (Newer/Older), newest first, and has **no links** (the user doesn't need them; the export has no URLs). The project cell's tooltip names the owner.
  - "Requested vCPU and memory, per user" (`requestedChart`, from the summary's `requested_by_user`: vCPU and GiB requested by every workload matching the filters, **summed, not per hour**, top 40 users) is one stacked bar per user: vCPU below, memory above, each amount written inside its segment (`segmentLabels`, a small inline Chart.js plugin; across, else turned up the bar, none under 14 px), largest first. It copies a chart the user showed (2026-12-16), and keeps that chart's spacing: the box is at most 90 + 44 px per user wide. The axis mixes units, so the height is vCPU + GiB and mostly memory; the labels and tooltip give the amounts. The running-now totals are a line in the card's footer.
  - The timeline switches between workloads, vCPU-hours and memory GiB-hours. Clicking a month's bar drills into its days (kept inside the current range), and "All time" clears the dates.
  - Dates: From and To are `<input type=date>`s (in the URL as `from`/`to`). The Month dropdown is only a shortcut that fills them (it isn't sent); it shows the month the dates span exactly, else "Custom range". An old `?month=` link is turned into `from`/`to` on load.
  - **12 hours donuts** (the user's choice, 2026-12-17, all shown, no switch): three rows (CPU-hours, memory GiB-hours, GPU-hours) by four columns (per application, project, user, workload type), ids `chart-<measure>-<breakdown>`. An empty GPU donut says "No GPU-hours for these filters".
  - Colours follow the entity, never its rank: fixed slots for known workload types (session, job, application, model, spark executor, worker; the type donuts use them too), status colours by meaning (failed red, timedout orange). The application, project and user donuts use rank-ordered colours, because the names change.
  - Doughnuts were the user's choice; the dataviz skill prefers segmented bars. They show at most 6 slices, fold the rest into "Other", and have an HTML legend with values and shares.
- Access control is CAI's only: `bypass_authentication: false` on a private project, so only project collaborators reach the app.

## CAI API facts (checked live 2026-12-16 and 17)

- Usage results depend on the key: a non-admin key sees only its owner's workloads, and filtering on another `creator` gives 400 "no access".
- The usage `search_filter` values name, project_name, status and workload_type match substrings, ignoring case. `creator` (the Username filter) matches **exactly and case-sensitively**.
- Usernames that differ only in `-` and `_` (`alice-x` and `alice_x`, `svc-x` and `svc_x`) are **different accounts** (confirmed by the user), not one person under two names.
- `time_range_search_filter` needs both min and max, in UTC. Results come oldest-first unless `sort=-created_at`.
- The **page token is base64 JSON of the filters the server used**, and the next request must repeat them, or it gets 400 "provided token did not match parameters". The server adds `creator=<owner>` for non-admin keys, so `with_token()` copies the token's `searchFilter` into the next request.
- Usage `project_info` (still read for models' owners) holds `id` (an int that is **not** unique per project; it seems to be the owner's), `slug`, `url` (`https://<cai>/api/v1/projects/<owner>/<slug>`) and `html_url`, which is only `https://<cai>/<slug>`, without the owner, so it leads nowhere. `workload_url` is correct (`/<owner>/<slug>/…`). Usage `id`s are strings.
- **Site export (checked live 2026-12-17)**: `/api/v1/site/dashboards/export` needs an MLAdmin v1 key (a non-admin user's v1 key gets 403). It returns CSV with columns Id, Name, Creator, Team, Owner, Project (the name), Job Id, Kernel, Editor, Edition, Version, CPU, Memory, GPU, Created At, Duration (seconds), Status, Engine Image, Error Message, Deleted, Pod Type, Parent Id, Finished At. One call, no paging; without dates it returns everything (1,477 rows from 2026-08-29 in 0.3 s here). `start_min`/`start_max` bound Created At.
- **Export vs usage, all time here (2026-12-17)**: the export has 1,477 workloads and usage 703, with 672 in both. In those 672 they agree (status 671, CPU and memory 671). Usage barely covers 2026-09/10 (7 against 532). The export also has more sessions, applications and job runs from November on, spark executors (22) and workers (7). Only usage has models (14). The export has no OOM flag: usage's 4 `oom_killed` are plain `failed` there. `{"workload_type": "model"}` returns exactly the models.
- API v1 `/api/v1/projects/<owner>/<slug>/dashboards` (no longer used: the site export replaced ~50 of these calls per refresh) lists every session, application run and job run of a project with its `runtime` (`kernel`, `edition`, `description`); its `id`s are the usage records' `id`s. It needs the v1 key (the v2 Bearer key gets 401). The entries also hold a `share_token`, which the app never reads or passes on.
- This workspace's data (2026-12-17, store after a full sync): 71 projects, 69 with workloads; 1,492 workloads since 2026-08-29 from 25 users: session 616, application 587, job 245, spark executor 22, model 14, worker 7; 4 OOM kills; 2026-12 alone about 367. Statuses: stopped, failed, succeeded, timedout, running, unknown, pending, deployed, skipped. (The usage API alone had ~700 workloads from 10 users, with no duration for September and October.)

## Deploy (cai-apps skill)

- The skill's scripts are vendored in `scripts/cai-apps/` (version 0.8.0, MIT, with one local fix for an empty `requirements.txt`; see its README): `uv run --script scripts/cai-apps/cai_apps.py <command>`. black and pyright skip that folder. Update it by copying the skill's `scripts/*.py` over it, keeping the local fix.
- **The app is deployed into a separate private project** (run as an MLAdmin service account) with `cai_apps.py deploy` (the skill's `references/manual-deploy.md`), so its two keys are out of reach of this project's contributors and of the agent. **The user runs the deploy, never the agent**: it asks for `CAI_API_KEY` and `CAI_API_V1_KEY` on the terminal. This session can't see that project: the API lists no such project, and the app's status, settings and logs aren't readable from here.
- `deploy/apps.json` is the manifest (no secrets). `deploy/apps.manual.json` is the record of the last deploy (its answers, the required and typed variable names, no values). It is git-ignored and never committed, because it names the target project and the run-as account (it was removed from history on 2026-12-22); keep it in this clone, since redeploys read it. The target project gets a bundle (the app's wheel and a generated `launcher.py` under `apps/workloads-report/`), not the source; the store is `apps/workloads-report/.cache/` there.
- Deploying a code change: commit, then the user runs `uv run --script scripts/cai-apps/cai_apps.py deploy .` (it reads the record, redeploys and restarts; typed keys stay). To change a key: `... deploy . --update-env CAI_API_KEY`.
- `deploy/app_launcher.py` (`uv sync --frozen --no-dev --inexact`, then `uv run --frozen --no-sync workloads-report`) is the launcher of the old in-project app, unused since 2026-12-18.
- **State as of 2026-12-18:** the in-project app (run as a service account, running `23ff68a`) was deleted, after a backup that stays out of the repo, and `workloads-report` was deployed into that project from `5aa0166` (the app code is still `23ff68a`). Checked from here: a signed-out `/` and `/health` get 302 to the CAI login. Whether it runs and syncs has to be checked in a browser by the user.
- The first start after a deploy that changes `cai.py` or `store.py` runs a full sync: the page waits for it once.
- Sibling projects `/home/cdsw/user-events-monitoring` (the events page) and `/home/cdsw/job-monitoring` follow the same conventions. job-monitoring's CLAUDE.md has the headless Chromium (Playwright) recipe used for UI checks.
- UI checks against real data: run the app locally (port 8101, its own `WR_CACHE_DB` in the scratchpad) with an MLAdmin v2 and v1 key the user provides in chmod-600 files, read into the process environment only, never printed (the deployed app's keys are in the other project, out of reach). Drive it with Playwright, using `timezone_id="Asia/Jakarta"` to check local times. Stop the server by its process afterwards.

## Git

- Repo on `main`, pushed to the public GitHub remote `origin`. Author and committer come from the session's `GIT_AUTHOR_*` / `GIT_COMMITTER_*` env vars.
- This clone's `.git/info/exclude` keeps out `/export_only_*.csv` / `/usage_only_*.csv` (comparisons of the export with the usage API, which named users and projects; the user removed them on 2026-12-17). Never commit such files.
- Every commit is SSH-signed, with the same repo-local setup as job-monitoring: `gpg.format ssh`, `commit.gpgsign true`, an ed25519 `user.signingkey` from the SSH agent, and `gpg.ssh.allowedSignersFile` = `~/.config/git/allowed_signers`.
- The pre-commit hook `.githooks/pre-commit` runs `scripts/check_pii.py`, `uv lock --check`, `uv run black --check .`, `uv run pyright` and `uv run pytest -q`, and blocks the commit if any fails. The last four check the working tree, not only what is staged.
- `scripts/check_pii.py` (copied from user-events-monitoring on 2026-12-22; keep the two in step) checks only the staged diff's added lines: IPv4 addresses outside loopback and the documentation ranges, email addresses outside `example.com/.org/.net`, and whole-word, case-ignored terms from `.git/info/pii-denylist` (per clone, mode 600, never committed). A line containing `pii-ok` is skipped; `uv.lock` and `static/vendor/` are skipped; matched text is never printed. Tests: `tests/test_check_pii.py`. Enable it per clone with `git config core.hooksPath .githooks` (already set in this clone).
