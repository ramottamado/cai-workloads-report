# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project purpose

Workloads report: a read-only web report of Cloudera AI sessions, jobs, applications and models, built **only on the CAI API** (v2 usage, projects and runtimes; v1 dashboards for runtimes). It never touches a database. It runs as the CAI Application `workloads-report`.

It started as the `/workloads` page of `/home/cdsw/user-events-monitoring` (the `event-monitor` app) and was split out on 2026-12-16, from that repo's commit `945bde8`; its history up to then is there. Requests to `/workloads` and `/sessions` (its old addresses) redirect to `/`.

## Commands

```bash
uv sync                      # dev tools (pytest, pyright, black); no runtime dependencies (stdlib only)
uv run pytest -q             # all tests (no CAI needed: tests/mock_usage.py fakes the API)
uv run pytest tests/test_cai.py::test_month_filter -q   # one test
uv run pyright               # keep at 0 errors, 0 warnings
uv run black .               # format (line length 120, in pyproject.toml)
CAI_API_KEY=... CDSW_DOMAIN=... env -u CDSW_APP_PORT WR_PORT=8101 uv run workloads-report   # local run
```

Env:
- `CAI_API_KEY`: a dedicated **MLAdmin** API v2 key, a masked secret on the app. Never use the injected `CDSW_APIV2_KEY`, which belongs to the run-as account. Without it the page shows an alert and the API answers 503.
- `CAI_API_V1_KEY` (optional, masked): an MLAdmin's legacy API v1 key, the same key as job-monitoring's `CML_API_V1_KEY`. With it, project languages include sessions.
- `CAI_HOST` defaults to `https://$CDSW_DOMAIN`. `CAI_CA_BUNDLE` is optional.
- `WR_CACHE_DB` (default `.cache/cai_cache.sqlite3` under the working directory, i.e. the repo when deployed; gitignored), `WR_LOG_LEVEL` (INFO). The port comes from `CDSW_APP_PORT`, else `WR_PORT`, else 8100.

## Architecture

- `src/workloads_report/filters.py`: `FilterError` (HTTP 400), `one()` for query strings, `PAGE_SIZES`, and `timeline()`. `timeline()` zero-fills per day, or per month when the range is longer than 92 days or `bucket="month"`, and takes an unbounded range's ends from the data.
- `src/workloads_report/cai.py`: the API client (stdlib urllib, GETs only).
  - **Filters.** **No date range**, by the user's decision. `month=YYYY-MM` (`parse_month`) narrows everything to that month (UTC); without it everything is all time. With no type (or `type=all`) every type is shown, which is the default.
  - **Table.** `page()` fetches one cursor page with rows trimmed for the table, and only `http(s)` links are kept. The project link is `https://<cai>/<owner>/<slug>`, built from `project_info.url` by `project_page()`, because `project_info.html_url` lacks the owner.
  - **Summary.** `summary()` reads up to 5000 records (`SUMMARY_CAP`, marked `truncated` beyond that). It returns the timeline (`usage_timeline`), counts by status and type, top users and projects, CPU, memory and GPU hours, OOM kills, and vCPU-hours and memory GiB-hours per application and per project (for the four pies).
    - The timeline is per month for all time and per day for one month. Its points carry `count`, `cpu_hours` and `memory_gb_hours`, and a workload's hours count on the day it started.
    - Applications are named `name · project`, because names repeat across projects.
    - A running workload reports duration 0, so it is counted until now.
  - **Allocated now.** `allocated_now()` returns vCPU and GiB held by workloads whose status is exactly `running`, per user (top 15). It ignores the month and status filters but keeps the others.
  - **Dropdowns.** `options()` gives the types, statuses and `months` (from the current month back to the oldest record's).
  - **Projects and languages.** `projects_overview(f)` follows **all the filters**, the month included (the user's decision, 2026-12-16). It counts the distinct projects of the matching workloads (`project_key`: `<owner>/<slug>` from `project_info.url`, else the name, because names repeat across owners; **not** `project_info.id`, which repeats across projects: live, 44 projects with workloads gave 10 ids) and projects per language among them. `all_projects` (`/api/v2/projects?include_all_projects=true`) is shown as a note. It is cached 60 s per filter set (one extra usage fetch besides the summary's); the languages come from `_language_map()`, unfiltered and cached 600 s under `"languages"`. `_language_map()` is fetched in the request thread before the filtered compute starts, so no background worker waits on another (2 workers could deadlock).
    - With `CAI_API_V1_KEY`, the language comes from the runtime of **every workload**, as a map from workload `id` to kernel, so it follows the month. The app collects the distinct `project_info.url` values from the usage records (`https://<cai>/api/v1/projects/<owner>/<slug>`) and calls API v1 `<url>/dashboards` once per project (8 threads, `limit=1000`, offset paging with `x-total-count`). It reads `runtime.kernel` (a legacy engine shows as `Engine: <kernel>`).
    - The v1 key is sent as the Basic-auth user name, and only ever to `<CAI host>/api/v1/projects/…` (`_is_v1_project_url`).
    - Without the v1 key it falls back to the v2 runtimes of each project's applications and jobs as they are now, whatever the month (2 calls per project; v2 gives no runtime for sessions), keyed by `<owner.username>/<slug>` and matched to usage records by `owner_slug()` (from `project_info.url`; the usage `project_info.id` doesn't identify the project). The response's `source` says which method was used.
    - A project counts under every language it uses, and Totals shows the distinct projects that have one.
    - On 2026-12-16: about 52 calls per refresh (v1) vs about 141 (v2 fallback); 4.0 s vs 1.6 s on first load; 50 vs 41 projects with a language.
- `src/workloads_report/cache.py`: `SqliteCache`, the cache for CAI API answers. Summary, allocated and projects are kept 60 s; options and the language map 600 s; the table page is never cached.
  - It **persists across restarts**, by the user's choice.
  - It's **stale-while-refresh**. An expired answer (up to 24 h old, `STALE_MAX`) is served at once while one background thread (`UsageClient._background`, 2 workers) fetches its replacement. A missing answer is fetched while the request waits, and simultaneous requests share that one fetch (`_inflight`, keyed by name and refresh generation). A fetch that started before a refresh is not stored. A failed background fetch is logged and the stale answer stays.
  - The file is on the shared project filesystem, so it uses one connection behind a lock and the default rollback journal (no WAL). The folder is 700 and the file 600, because it holds usernames and project names.
  - Keys (`cache_name`) are `CACHE_VERSION` (a hash of `cai.py` and `filters.py`) then the `repr` of frozen dataclasses (`UsageFilters`), and values are JSON. The version is there because the cache outlives restarts: on 2026-12-16 a summary cached by the previous release, without a new field, broke the page after a deploy. A deploy that changes those files starts cold (one slow first load); entries of older versions are deleted a day later. Every cached dict gets a `fetched_at`, which the page shows.
  - `POST api/workloads/refresh` (the "Refresh data" button) empties the table, at most once per 30 s (`REFRESH_MIN_INTERVAL`, 429 otherwise), because one refresh costs about 50 API calls.
- `src/workloads_report/server.py`: stdlib `ThreadingHTTPServer`.
  - The page is at `/`. Routes: `static/*`, `api/config` (`cai_api` true/false and the `Remote-User` header; never a key), `api/workloads`, `api/workloads/summary`, `api/workloads/options`, `api/workloads/allocated`, `api/workloads/projects`, `POST api/workloads/refresh`, and `/health`.
  - `/health` is liveness only: it never calls CAI and isn't logged.
  - CAI errors return 502 with CAI's message, and a missing key returns 503.
- `src/workloads_report/static/`: `index.html`, `workloads.js` and `common.js` (shared helpers: `el`, `link` (http(s) only), `getJson`, the filter form and URL helpers, `barChart` (optionally clickable), `doughnutChart`, the palette).
  - The page uses vanilla JS with Bootstrap 5.3.9 CSS and Chart.js 4.6.3 vendored in `static/vendor/`. No CDNs and no Bootstrap JS. Chart.js was checked against npm's sha512 and its source-map line removed.
  - Use relative URLs only (`api/...`). Every value from the API is written with `textContent`, never `innerHTML`. Filters live in the URL query string, and the applied filters (`state.filters`) are separate from the form.
  - Table paging keeps a stack of page tokens (newer/older).
  - "Requested vCPU and memory, per user" (`requestedChart`, from the summary's `requested_by_user`: vCPU and GiB requested by every workload matching the filters, **summed, not per hour**, top 40 users) is one stacked bar per user: vCPU below, memory above, each amount written inside its segment (`segmentLabels`, a small inline Chart.js plugin; across, else turned up the bar, none under 14 px), largest first. It copies a chart the user showed (2026-12-16), and keeps that chart's spacing: the box is at most 90 + 44 px per user wide, so a few users don't spread across the card. The axis mixes units, so the height is vCPU + GiB and mostly memory; the labels and tooltip give the amounts. The running-now totals (`allocated_now()`) are only a line in the card's footer since then.
  - The timeline switches between workloads, vCPU-hours and memory GiB-hours. Clicking a month's bar drills into it, and "All months" goes back.
  - Colours follow the entity, never its rank: fixed slots for known workload types, status colours by meaning (failed red, timedout orange). The application and project pies use rank-ordered colours, because the names change.
  - Doughnuts were the user's choice; the dataviz skill prefers segmented bars. They show at most 6 slices, fold the rest into "Other", and have an HTML legend with values and shares.
- Access control is CAI's only: `bypass_authentication: false` on a private project, so only project collaborators reach the app.

## CAI API facts (checked live 2026-12-16)

- Usage results depend on the key: a non-admin key sees only its owner's workloads, and filtering on another `creator` gives 400 "no access".
- The usage `search_filter` values name, project_name, status and workload_type match substrings, ignoring case. `creator` (the Username filter) matches **exactly and case-sensitively**.
- Usernames that differ only in `-` and `_` (`alice-x` and `alice_x`, `svc-x` and `svc_x`) are **different accounts** (confirmed by the user), not one person under two names.
- `time_range_search_filter` needs both min and max, in UTC. Results come oldest-first unless `sort=-created_at`.
- The **page token is base64 JSON of the filters the server used**, and the next request must repeat them, or it gets 400 "provided token did not match parameters". The server adds `creator=<owner>` for non-admin keys, so `with_token()` copies the token's `searchFilter` into the next request.
- Usage `project_info` holds `id` (an int that is **not** unique per project; it seems to be the owner's), `slug`, `url` (`https://<cai>/api/v1/projects/<owner>/<slug>`) and `html_url`, which is only `https://<cai>/<slug>`, without the owner, so it leads nowhere. `workload_url` is correct (`/<owner>/<slug>/…`). Usage `id`s are strings.
- API v1 `/api/v1/projects/<owner>/<slug>/dashboards` lists every session, application run and job run of a project with its `runtime` (`kernel`, `edition`, `description`); its `id`s are the usage records' `id`s. It needs the v1 key (the v2 Bearer key gets 401). The entries also hold a `share_token`, which the app never reads or passes on.
- With the MLAdmin key (2026-12-16): 69 projects; about 690 workloads since 2026-09-07 from 10 users. Types: application, session, model, job. Statuses: stopped, failed, succeeded, timedout, running, unknown, pending, deployed, skipped. Workloads from September and October report no duration, so their hours show as 0.

## Deploy (cai-apps skill)

- `deploy/apps.json` (manifest; no secrets) and `deploy/app_launcher.py` (source only: `uv sync --frozen --no-dev --inexact`, then `uv run --frozen --no-sync workloads-report`, from `/home/cdsw/workloads-report`). The CAI project root is `/home/cdsw`, and this repo is a subfolder of it.
- Secrets: `cai_apps.py set workloads-report CAI_API_KEY=@<chmod-600 file> CAI_API_V1_KEY=@<chmod-600 file> --restart`.
- Run-as: a service account, the same as the sibling apps.
- **State as of 2026-12-16:** app `workloads-report` is **running**, created from `deploy/apps.json` with `bypass_authentication: false`. `CAI_API_KEY` and `CAI_API_V1_KEY` were copied app-to-app from `event-monitor`, never printed (the v1 key is originally the CML Jobs Browser's `CML_API_V1_KEY`), and then removed from `event-monitor`. The SQLite cache file was moved here from `user-events-monitoring/.cache/`. Verified live: a signed-out `/` gets 302 to the CAI login; `/health` returns 200 with a Bearer token; it was served from the moved cache (0.02 s); languages come from workloads (69 projects, 50 with a language); `/workloads?…` redirects to `./?…`.
- Deploying a code change: save the files, then `cai_apps.py restart workloads-report`.
- Sibling projects `/home/cdsw/user-events-monitoring` (the events page) and `/home/cdsw/job-monitoring` follow the same conventions. job-monitoring's CLAUDE.md has the headless Chromium (Playwright) recipe used for UI checks.

## Git

- Repo on `main`, no remote yet. Author and committer come from the session's `GIT_AUTHOR_*` / `GIT_COMMITTER_*` env vars.
- Every commit is SSH-signed, with the same repo-local setup as job-monitoring: `gpg.format ssh`, `commit.gpgsign true`, an ed25519 `user.signingkey` from the SSH agent, and `gpg.ssh.allowedSignersFile` = `~/.config/git/allowed_signers`.
- The pre-commit hook `.githooks/pre-commit` runs `uv lock --check`, `uv run black --check .`, `uv run pyright` and `uv run pytest -q`, and blocks the commit if any fails. It checks the working tree, not only what is staged. Enable it per clone with `git config core.hooksPath .githooks` (already set in this clone).
