# How the dashboard works

One static page: how your social media and website grow over 7, 30 and 90 days. A scheduler on your
machine collects the data; the page only shows it.

```
scheduler (once an hour)
  └─ python run.py auto
       ├─ collector collectors/<source>.py   ── prints one JSON line: the snapshot
       │     └─ data/<key>.jsonl             ── history: the snapshot is appended at the end
       └─ python render.py
             ├─ out/data.json                ── everything the page shows
             ├─ out/health.json              ── how fresh each source is
             └─ out/index.html, app.js, …    ── a copy of the web/ folder
```

There are almost no dependencies: the runner and the render use only the Python 3.11+ standard library;
the collectors need `requests` and (for Telegram) `telethon` from `requirements.txt`; the custom metric
collector uses only the standard library. There is no frontend build: `web/` is plain html, js and css.

Setup for a person: [setup.md](setup.md); for an agent: [AGENTS.md](../AGENTS.md); sources:
[sources/](sources/); custom metric: [metrics.md](metrics.md); a new source: [new-source.md](new-source.md).

## Folders

| Path | What | In git |
|---|---|---|
| `config.toml` | which sources are enabled and their settings; the example is `config.example.toml` | no |
| `secrets/` | keys and tokens: one file per source | no |
| `data/` | snapshots `data/<key>.jsonl`, `status.json`, `schedule.json` | no |
| `out/` | the built page: any static server can serve it | no |
| `demo/` | the demo: invented snapshots and a page from `scripts/demo.py` | no |
| `run.py` | the runner: what to start and when | yes |
| `render.py` | the render: snapshots → `out/data.json` | yes |
| `socialdash/` | shared code: the config, the job list, the render blocks, the page language | yes |
| `collectors/` | one file per source | yes |
| `web/` | the page | yes |
| `locales/` | the page language catalogs, `<code>.json` (section "Page language") | yes |
| `scripts/` | `demo.py` (the demo), `youtube_login.py` (the YouTube sign-in), `secret_scan.py` (the secret scanner) | yes |
| `tests/` | pytest; `fixtures/` holds invented data in the format of real API answers | yes |

"No" in the "In git" column means the `.gitignore` rules for the default names at the repository root
(`/config.toml`, `/data/`, `/out/`, `/secrets/`, `/demo/`). Besides them, `.gitignore` covers key files by
pattern anywhere (`*.session`, `*.session-journal`, `*.login.json`, `client_secret*.json`: the same
patterns as `SECRET_FILES` of the secret scanner; a test compares them). A `[paths]` folder with another
name inside the repository is not covered; it has to live outside the repository, and `run.py check`
warns about such a folder.

## Config

`socialdash/config.py` reads `config.toml` into `Config`. A source is enabled if it has a
`[sources.<name>]` table and the table has no `enabled = false`. Source names: the platforms
`threads`, `telegram`, `linkedin`, `instagram`, `youtube`, `bluesky`, `habr` and the site `site` (Google
Analytics 4).
A disabled source is nowhere: not in the runner's plans, not on the page, not in source health.

In the code: `config.enabled("telegram")`, `config.source("telegram")` (the dict of settings, empty for a
disabled source), `config.platforms()` (the enabled platforms in page order),
`config.secret("telegram.json")` (the path of a file in the secrets folder), `config.language` (the page
language, section "Page language").

Where the config is: `run.py --config PATH …` and `render.py --config PATH`; without the flag, the
environment variable `SOCIALDASH_CONFIG`; without it, `config.toml` next to `run.py`. Relative `[paths]`
and the working folder of custom metric commands are counted from the config's folder. A config error is
one line `run.py: <reason>` and exit code 2. The file is read as UTF-8 with or without a BOM, or as UTF-16
with a BOM (that is how Notepad and PowerShell 5.1 save it); a file in another encoding gives "cannot read
the config (<path>): UnicodeDecodeError — the file is not UTF-8, save it as UTF-8".

**The local day.** `utc_offset_hours` is a fixed offset from UTC. It sets what counts as "today", the daily
series and the weeks. There is no daylight saving time, on purpose: the result is the same on any machine,
and tzdata is not needed. In the render, `timeutil.set_utc_offset()` sets the zone once per process; the
functions are `timeutil.local_date(dt)`, `timeutil.iso_week(dt)` and `timeutil.tz()`. A collector gets the
same value with the `--utc-offset` flag.

## Jobs and collectors

`socialdash/jobs.py` is the only list of jobs. A job is a key (`telegram-stats`), a source, a collector
file, a plan (`hourly`, `daily` or `site`), a timeout, a title and a threshold for the health row, and the
arguments to pass (a custom metric also has the collector's environment variables, `Job.env`). The runner
and the health block read the same list.

A collector is a **self-contained file**: it imports none of its neighbours and runs as
`python collectors/<file>.py <arguments>`, also on its own, without the runner. Everything it needs comes
in arguments (the exception is the address of a custom metric: it comes in an environment variable, see
section "Custom metric"):

| Flag | Meaning |
|---|---|
| positional mode | for collectors with several modes: `count`/`stats`, `profile`/`daily`, `profile`/`posts` |
| `--creds PATH` | the JSON file with the source's keys |
| `--utc-offset HOURS` | the local day, a number (may be fractional) |
| the rest | the source's settings from its table: `--channel`, `--login`, `--property`, `--profile-url`, … |

Collector rules:

- stdout gets **one JSON line** of the snapshot, nothing else:
  `{"v": 1, "source": "<key>", "captured_at": "<ISO UTC>", "data": {…}, "errors": {…}}`.
- `errors` holds partial failures (`{"part": "text"}`): one metric did not arrive, but the snapshot is
  usable, exit code 0. A total failure is a non-zero exit code and the reason as the last line of stderr;
  no snapshot is written.
- An error text holds the exception type, the HTTP code and `error.message`, **never `str(e)`**: it holds
  the URL with the token. The functions `scrub_error`, `emit` and `redact` are copied verbatim from
  `collectors/common_snippet.md` (a test compares the copy).
- Third-party libraries (`requests`, `telethon`) are imported inside functions: the tests load the module
  without a network and without them.
- `argparse` parses the arguments; a missing required flag gives exit code 2 and a `usage` hint.
- A secret is never printed: not to stdout, not to stderr, not into `errors`.
- Collector texts are diagnostics: English only, whatever the page language.

The runner (`run.py`):

- `auto` starts what is due: the `hourly` plan every time, `daily` and `site` once per local day they are
  due for (`run.plan_day`: today's, if the plan's time from `[schedule]` has come, otherwise yesterday's).
  A plan goes out if `data/schedule.json` marks it for an earlier day or has no mark at all. That is why
  the scheduler has one line, once an hour: a plan with no mark goes out on the first run, and a missed
  time from yesterday is caught up in the morning: a laptop that was off yesterday after `site_at` collects
  the site for yesterday's time, and once more after today's `site_at`.
- Failed jobs of a daily plan `auto` retries in the next runs of the same day, up to 3 runs in all
  (`MAX_TRIES`: the first one and two retries); the plan as a whole is not repeated.
- `data/schedule.json` is `{"daily": "YYYY-MM-DD", "site": "YYYY-MM-DD", "retry": {plan: {"day", "keys",
  "tries"}}}`: the day each plan has already gone out for, which of its jobs failed that day and how many
  times they ran. A mark never moves back.
- `hourly | daily | site`: one plan as a whole, then the render; `daily` and `site` are marked done for the
  local day of the start (not the end: a run across midnight does not close the next day), and `auto`
  does not repeat the plan that day, but does retry its failed jobs.
- `one <key> [args…]`: one collector without the render; `args` are added to the job's arguments
  (`run.py one ga4 --days 400`).
- `check`: what is enabled, which settings and key files are missing, when the last snapshot was. Secret
  files are not read, only checked to exist. Exit code 0: everything enabled has what it needs. A `data`,
  `out` or `secrets` folder from `[paths]` inside the repository that `.gitignore` does not cover (not
  `data`, `out`, `secrets` or `demo` at its root, and not a subfolder of them) gives the line "warning:
  paths.<key> = <path> is inside the repository, and .gitignore covers only data, out, secrets and demo at
  its root: `git add .` would put this folder into a commit. Use a folder outside the repository or the
  default name"; it does not change the exit code.
- The result of each run goes to `data/status.json`: `{key: {last_ok, last_error, last_error_at}}`; the log
  gets the line `<time> <key>: ok | <error>`. The error is the last non-empty line of the collector's stderr
  without URLs, without the values of `token=`, `key=`, `hash=` (they become `<hidden>`) and without the
  folders of absolute paths (a Windows drive, `\\server\…` and the POSIX roots where home folders and
  temporary files live: `/home/…`, `/Users/…`, `/tmp/…`, `/var/…` and the like; the list is
  `run._PATH_DIRS`): of a path only the file name stays, and a path without a name becomes `<path>`. At most
  300 characters; a collector that did not finish within the job's timeout plus 20 s gives `timeout Ns`.
- If a required setting or key file is missing, the collector does not start, and the reason ("not set in
  the config: …", "missing in the secrets folder: …") goes to `status.json`.
- The plans and `one` run under one lock, `data/.run.lock`: if it is taken, `auto` and the plans skip their
  turn (exit code 0), and `one` exits with code 3. The lock file holds the owner's mark "pid uuid"; a run
  refreshes the lock before every job, and only the owner releases it. A lock not refreshed for 2 h counts
  as abandoned and is taken away by renaming: of two runs that notice it at the same time, only one
  succeeds. A run whose lock was taken over (the machine slept in the middle of it) stops without marking
  the daily plans and without the render, with the line "stopped: another run took over the lock (…)" and
  exit code 1. The Telegram sign-in (`collectors/tg_login.py`) and starting a collector directly do not
  take the lock.
- Collectors run with the same interpreter as `run.py`: the scheduler must call the Python from `.venv`.
  A collector's environment is the runner's environment plus the job's `Job.env`; the runner's own
  environment does not change.
- Everything the runner prints is English, whatever the page language.

## Render

`render.py` builds `data.json` from the blocks in `socialdash/blocks/`. A block takes snapshots through
`ctx.latest(key)` / `ctx.snapshots(key)` and settings through `ctx.settings("<source>")`.
Each block is called through `blocks.safe`: an exception turns into an `{"error": …}` tile, and the rest
of the page is built.

A platform block is a module with four functions:

| Function | What it returns |
|---|---|
| `followers_daily(ctx)` | `{date: followers}` at the close of each local day |
| `card(ctx, daily)` | the card: `blocks.card_base(...)` plus its own fields |
| `recent_posts(ctx)` | a list of posts or `blocks.no_posts()` |
| `post_times(ctx)` | the times of publications (`None`: unknown) for the posting activity chart |

The keys of `data.json`: `generated_at`, `today`, `ui` (`title`, `utc_offset_hours`, `windows`,
`language`, `strings`, `plurals`), `order`, `colors`, `cards`, `overview`, `charts`, `posts`, `site`,
`apify`, `health`, `connect`. `order`, `cards`, `posts` and `colors` hold only the enabled platforms; in `order`,
`cards` and `colors` the custom metrics follow them (section "Custom metric"). `site` and `apify` of a
disabled source are `null`, and `charts` has no chart of a disabled platform. The page must survive
this: no data, no section.

`connect` (`socialdash/blocks/connect.py`) is what can be connected: `{connected, total, items}`. An item is a
source that is off (`"state": "off"`) or on but not set up (`"unfinished"`: no snapshot yet and
`jobs.blocker` names a missing setting or key file, `missing`), with what it shows, what it needs, how hard it
is (`level` 1–3), its cost, a link to its guide and `prompt`, a phrase for the coding agent. The phrase names
the missing file or setting, never a value from the config. A card whose source lacks something also has
`setup`, the same reason.

Every platform card and custom metric card (not an error tile) has `cadence` and `step_end`, which
`render.py` sets with `blocks.set_cadence`. `cadence` is the plan of the job that collects the card's
audience series: for a platform, the job whose key equals the platform name (a test checks that every
platform has one); for a metric, its `plan`. Now `hourly` are Telegram and the Instagram profile; `daily`
are Threads, LinkedIn, YouTube, Bluesky, Habr; a metric follows its `plan`, `daily` by default.

- `"hourly"`: `today` and `yesterday` are the growth over today's and yesterday's local days; `step_end` is
  `null`.
- `"daily"`: the snapshot is taken once a day (at 00:45 by default), and the difference between the closes
  of neighbouring days is the growth over the previous day, not today. So `today` and `yesterday` are the
  two latest daily steps of the series: the end is today, or yesterday while there is no snapshot today;
  `today` = point(end) − point(end − 1), `yesterday` = point(end − 1) − point(end − 2); if any of the points
  is missing, `null`. `step_end` is the date of the end (`YYYY-MM-DD`); a stale series (neither today's nor
  yesterday's point) gives `null`.

The page windows are listed in one place, `blocks.WINDOWS` (`"7"`, `"30"`, `"90"`). Any dict "by window"
in `data.json` has exactly these keys; the value of a window the source has no data for is `null` or an
empty list. The daily series for the lines are `blocks.SPARK_DAYS` long (the longest window): the page
cuts the series itself.

**A window without history.** For many sources the API gives only "now" (followers nearly everywhere,
Habr, custom metrics) or a history shorter than the window (Telegram, Instagram). The convention for every
block:

- a window that starts before the known history gets `null` (on the page, "—"), not a number for a shorter
  span: a 30-day sum under a "90 days" label would be a substitution;
- a sum over a window only when every day of it is known: a gap inside the window (days without data in
  the series) also gives `null`, not the sum of the known days. This is how Threads views (over a window
  and by week), Telegram channel views and forwards, and Habr views and comments work;
- growth over a window (`series.delta`) covers exactly w days: the end is today, or yesterday while there
  is no snapshot today (`series.delta_end`), and the start is exactly w days before the end. If either of
  the two points is missing, `null`: the nearest earlier point is not used, or growth over 10 or 100 days
  would sit under a "7 days" label. If the reason is not a short history, `blocks.delta_gap` names it:
  "no snapshot on {day}" (there is no snapshot on the first day of the window: the machine did not collect
  that day) or "last snapshot: {day}" (the series is stale: neither today's nor yesterday's point). The
  blocks count "history shorter than the window" from the same end of the windows, not from today;
- the reason and the date go into a hint next to the metric (`hint`) or a card note (`notes`): the day the
  history starts and when the window fills up ("history starts {day}, the window is longer", "history
  starts {day}, the window fills up on {day}", "growth appears in N days", "no data for {day} and N more
  days, the window fills up on {day}", "Habr does not provide past days: history starts {day}, the 90-day
  window fills up on {day}");
- a change "vs the previous window" only when both windows are known in full;
- nothing is filled in or extrapolated: a gap in the series is a gap on the line;
- if the API gives a history, the collector takes it for the longest window and the same span before it
  (Threads: 182 days of views; YouTube: 186 days of Analytics; GA4: the 90-day window and the previous 90;
  Instagram: 90 days of reach). GA4 puts `first_day` into the snapshot: the first day the property has
  data. A window that itself starts before `first_day` gets `null` in every tile (with the hint "GA4 data
  starts {day}, the window is longer"), in the traffic sources and in the pages; each part is checked
  against the `end` of its own snapshot (a part from the previous snapshot, at most 48 h old, is counted
  for the window a day earlier). Days of the daily series before `first_day` are `null` (gaps on the line),
  though the collector writes zeros into them. If the window is complete but the previous one starts before
  `first_day`, the previous window counts as incomplete, and there is no change against it. Without
  `first_day`, or with `null` in it, there is no check, and everything is as in the snapshot;
- a count that builds up from the dashboard's own snapshots is not passed off as a full window either:
  Instagram stories over a window that starts before stories are known are `null` with the hint "counted
  since {day}, the window is longer; the N-day window fills up on {day}"; Instagram posting activity by
  week, when the list of publications is cut (the snapshot has exactly `MEDIA_LIMIT` = 50, a copy of the
  collector's limit, a test compares them), is `null` in the week of the oldest publication and before it
  (`instagram.posts_since`), like LinkedIn before its continuous post history starts;
- two different numbers on one card have different labels: on YouTube, the change in subscribers at the
  top follows the dashboard's own snapshots up to today, while "subscribers gained − lost (Analytics)" in
  the period block follows YouTube Analytics up to `data_through`, with the hint "data through {day}".

A part missing from the latest snapshot (one part failed in a daily run) the block takes from an earlier
snapshot at most 48 h old (`blocks.latest_part`); an older one leaves the part unknown.

`out/health.json` = `{generated_at, sources: [a row per job]}`; a row is
`{key, title, captured_at, age_h, threshold_h, status: ok|stale|missing, last_error,
token_days_left, partial}`. There is a row for every job of the enabled sources and custom metrics; the
threshold `threshold_h` is the job's `stale_h`, now 26 h for all (hourly ones too: one missed run does not
turn the row stale). `status` follows only the age of the last snapshot; `last_error` comes from
`data/status.json`; `partial` is the `errors` of the last snapshot (a part's text up to 120 characters);
`token_days_left`, for Threads and Instagram, is the number of local calendar days until the token
expires (`TOKEN_EXPIRY` in `socialdash/blocks/health.py`). A token can have several expiry dates, and the
earliest one counts: for Instagram they are `expires_at` (the token itself, about 60 days for a user
token; `null` means no expiry, as with a Page token) and `data_access_expires_at` (data access, about 90
days). A date that has passed is skipped if a later snapshot still brought data (`blocks.token_expiry`):
Meta may go on returning data after `data_access_expires_at`. `title` is the job title in the page language, and a custom metric's own title as is
(`jobs.page_title`); `status` and the other fields are never translated. If the health block fails, `health.json` is not rewritten: the old `generated_at`
shows that the render has stopped.

## Custom metric

A number from any service of yours, no code needed: newsletter subscribers, chat members, repository
stars, revenue. Each `[[metrics]]` table of the config is one metric (an example with comments is in
`config.example.toml`): `key`, `title` and exactly one of two: `url` (GET, the answer is JSON, the number
at a dot-separated `path`; the key goes in the `header` header, and its value is the file `secret` in the
secrets folder) or `command` (a list of arguments; the command prints the number and runs without a shell
from the config's folder). `socialdash/config.py` checks the whole table; the address is `https://` only,
`http://` only for `localhost` and `127.0.0.1`.

- **The job** is dynamic and is not in `JOBS`: `jobs.enabled(config)` and `jobs.find(config, key)` return
  the static jobs and the metric jobs together. The key is `metric-<key>`, the plan is the table's `plan`
  (`daily` by default, or `hourly`), the timeout 60 s, the health row title is `title`, the threshold 26 h.
  `python run.py one metric-<key>` and `check` work with it like with any other job.
- **The collector** `collectors/metric.py` uses only the standard library (`urllib`, `subprocess`): the
  metric works without `requests`. The snapshot is `data/metric-<key>.jsonl`, `data = {"value": number}`.
  The answer is at most 1 MiB and 30 s; a redirect with the key header only to the same host. An error
  holds the type and the HTTP code or the command's exit code: not the URL (it may hold the key), not the
  answer body, not the command's stderr. On Windows the command runs without a console window.
- **The address** the runner passes to the collector not as an argument but in the environment variable
  `SOCIALDASH_METRIC_URL` (`jobs.METRIC_URL_ENV`, the `Job.env` field) with the `--url-from-env` flag: any
  user of the machine sees a process's command line (`ps`, `/proc/<pid>/cmdline`), but only the process
  owner sees its environment. The address is checked as with `--url`; it never gets into the run log,
  `status.json` or the job's `repr`. The `--url` flag stays for running the collector by hand.
- **The card** is `socialdash/blocks/metrics.py` (not `metric.py`: a submodule with that name would
  overwrite the function `blocks.metric`). The id is `"m_" + key`; in `order`, `colors` and `cards` the
  metrics come after the platforms, in config order. The card is `blocks.card_base(title, "", daily,
  today)`, where `daily` is the value at the close of each local day, plus `kind: "metric"`,
  `audience_label` (`label`, or "value" in the page language), `link` (or `null`), `period {window:
  [growth]}` and `captured_at`. The color is `color`, or a fallback palette by the metric's number. A
  metric is not in `posts`, `overview` or `charts`: it is never added to followers.
- **Windows.** The service gives only "now" and has no history: the series builds up from the dashboard's
  own snapshots from the first run. Growth over a window is `null` until the history covers it (7 days
  after connecting for the 7-day window, 90 for the 90-day one), and the card note says the day the
  snapshots start. No snapshot on the first day of the window, or a stale series, also gives `null`, with
  the reason in the hint next to the growth (`blocks.delta_gap`: "no snapshot on {day}" / "last snapshot:
  {day}"). Nothing is filled in.

## Page

`web/` is a flat folder; the render copies it to `out/` (a file is rewritten only if it changed).
`app.js` reads `data.json` and draws the sections; each section is in its own `try`, so one failure does
not bring the others down. Other people's text (posts, titles, site page names) reaches the DOM only
through `textContent`, links only as `https`, and a color from the data is checked with a regular
expression. The page makes no external requests: no fonts, no CDN. `index.html` has `noindex` and
`no-referrer`.

- **Only over HTTP.** `data.json` is read with `fetch` once, when the page opens (`cache: "no-store"`). The
  browser does not let a page opened as a file (`file://`) read `data.json`; the page then says "Could not
  load data.json: … — open the page through an HTTP server …". This message is always English: before
  `data.json` the page has no catalog. Fresh data comes with a reload.
- **State** is in `localStorage`, key `social-dashboard:v1`: `{period, followersMode, hidden,
  cardModes}`: the chosen window, the mode of the shared followers chart, the cards hidden by the filter,
  and the "followers | views" choice per card. If the storage is unavailable or broken, the defaults apply;
  a saved window missing from `ui.windows` gives the first window.
- **From `data.ui`**: the title (and `<title>`), the time zone for time labels, the period buttons, and the
  page language with its catalog (`ui.language`, `ui.strings`, `ui.plurals`; section "Page language").
- **Hiding sections.** If `site` or `apify` is `null`, the "Site" or "Apify limit" section is hidden along
  with its heading; an error tile or junk keeps the section visible with "no data". If `order` has no
  platform at all (only custom metrics, or nothing), the summary, "Followers, day by day", "Platform
  charts" and "Latest posts" are hidden. With only the site enabled (no platforms, no custom metrics), the
  card row is hidden. A disabled platform has no chart, and `null` in a window shows as "—".
- **What can be connected** (`data.connect`). With nothing connected, the offers are the whole page, under the
  heading "Connect your first source". With one or two sources, the first offers fill the free places of the
  card row (dashed; on a narrower screen only those that fit the row), and the full list is folded at the
  bottom. From three sources on, only the folded list is left; it opens by itself if it holds an unfinished
  source that is not in the card row. With nothing left to connect, there is neither. An unfinished source is shown only there: its card, chip, charts and
  posts would be dashes. The page takes no keys, so a card has no "connect" button: it has a phrase to copy
  and send to the coding agent.
- **The card toggle** is "followers | views"; Telegram and YouTube have "subscribers | views". LinkedIn
  and Bluesky have no views and no toggle.
- **The row of the two latest steps** under the card's number follows `cadence` (section "Render"; with
  no field, as for `hourly`). An hourly source (Telegram, Instagram, a custom metric with
  `plan = "hourly"`) shows "yesterday +N today +N": the growth over your local yesterday and today. A daily
  one (Threads, LinkedIn, YouTube, Bluesky, Habr, a custom metric with the default `daily` plan) shows "day before"
  and "last day" in the same places, with the hover hint "this source is collected once a day: "last day"
  is the difference between the two latest daily snapshots (latest: {day}), "day before" is the same
  difference a day earlier"; with `step_end` = `null`, without the date. The "views" mode does not use this
  row: it shows the two latest days of the views series with their own dates.
- **"· data since {day}"** next to the "—" of a card's growth shows only when the start of the series is
  visible in its line (`spark`): there are series days before the window's first point, and none of them
  has a number. With a gap on the window's first day, with a stale series, and in the 90-day window of a
  series whose first point is the first day of the line, there is no label: the block's hint under the
  period block or a card note names the reason.
- **Posting activity.** The tile "Posting activity · last N weeks" adds up a platform only if each of the N
  weeks is known; otherwise the platform shows "—" and how many weeks are known ("Instagram — (8 of 13
  weeks)"; none known is just "—"). The total covers the platforms known for all weeks, with an "excluding
  …" line below. Instagram stories work the same way. On the chart, a week with `null` has no segment for
  that platform, and the tooltip shows "—".
- **The running week.** On weekly charts (Threads by week, "Posting activity by week"), the week of today
  is still running: its bar is pale with a dashed outline, the hover hint says "(in progress, day N of 7)",
  and the chart caption says "WNN in progress: pale bar, total for N days of 7".
- **Site: a window before the GA4 data.** If no tile of a window has a number and all tiles have the same
  hint (this is how the block marks a window that starts before `first_day`), the tiles show "—" and the
  hint ("GA4 data starts {day}, the window is longer") goes in one line under them. It is also the reason
  for the empty lists of the window: "Traffic sources" shows "no data: GA4 data starts {day}, the window is
  longer". Days of the series before `first_day` are gaps on the line, and the chart caption says "(data
  for N of 90 days)". A window without a single number and without a hint shows "no data: no totals for
  the last N days in the snapshots".
- **Source health.** The section is recounted every 30 s: an "ok" row turns "stale" if the page stays open
  longer than the threshold. "Updated … ago" in the header turns orange when `data.json` is older than 2 h:
  the render runs once an hour, so the schedule has stopped. The token expiry shows as "token: N days",
  "token expires today" or "token expired".
- The 90-day window on daily charts (the shared followers chart in growth mode, Telegram "joined and
  left") is summed by 7 days: 90 bars cannot be read on a phone screen. It is the sum of the known days,
  without smoothing; if not all days of a 7-day span are known, the hover hint says how many: "(5 of 7
  days)" on the followers chart, "(data for 5 of 7 days)" on "joined and left".

## Page language

The page language is the top-level `language` setting of `config.toml`: `en` by default, or a file in
`locales/` (`ru` comes with the project). Only page texts follow it. Diagnostics stay English in every
language: collector errors, `run.py` and `render.py` output, config errors, `jobs.blocker`, the scripts,
the hook and the scanner. People search for these texts and paste them.

- **The catalog** is one file per language, `locales/<code>.json`, shared by Python and the page:
  `{"language": "<code>", "name": "<the language's own name>", "strings": {"<English template>":
  "<translation>"}, "plurals": {"<English singular template>": ["<form>", …]}}`. The key is the English
  text itself, a template with named `{placeholders}`. `<code>` is a language code: two or three lowercase
  letters, optionally with a region (`pt-BR`). `i18n.languages()` lists `en` and the files in `locales/`;
  `language` with another value is a config error that names the available ones.
- **Python:** `socialdash/i18n.py`, standard library only. `render.render()` calls
  `i18n.set_language(config.language)` before it builds the page; like `timeutil.set_utc_offset`, the
  language is process state. `t("no snapshot on {day}", day=...)` gives the translation of a template; `tn(n, "{n} day", "{n} days")` the plural form
  for `n`, with the singular as the key; `N_("...")` marks a module-level label that goes through `t()`
  where the data is built. `number`, `day_short`, `day_full`, `join_and` and `day_list` write numbers,
  dates and lists in the page language: English "17,081", "14 Dec", "14 Dec 2026", "7, 30 and 90 days";
  Russian "17 081", "14.12", "14.12.2026", with "and" and "days" from the catalog.
- **Fallbacks.** A missing translation, or one that does not fit its values, gives the English template.
  A broken or missing catalog does not take the page down: `set_language` keeps the page in English and
  prints "i18n: <reason>; the page stays in English" to stderr. `load_catalog` checks the shape, the
  number of plural forms and the placeholders of every translation.
- **Plurals and formats.** `PLURAL_RULES` gives each language the number of plural forms and the rule that
  picks one (English: one, other; Russian: one, few, many). `FORMATS` gives the short day, the day with
  the year, the thousands separator and the decimal mark. A language without an entry in them uses the
  English rule and formats; a language that needs its own gets an entry in both `socialdash/i18n.py` and
  `web/app.js`.
- **data.json.** `ui.language` is the language actually set, and `ui.strings` and `ui.plurals` are the
  catalog's parts (empty for English). The default title "My dashboard" is page text and is translated; a
  `title` from the config is the person's own and is shown as is.
- **The page.** `web/app.js` has `t(key, vars)` and `tn(n, one, other, vars)` with the same keys and the
  same fallbacks, over `data.ui.strings` and `data.ui.plurals`; `{n}` in `tn` is the number in the page
  format. Numbers, dates, the minus sign and the percent sign follow the language: English "17,081",
  "0.034", "14 Dec", "14 Dec 20:12", "-6%"; Russian "17 081", "0,034", "14.12", "−6 %". `index.html` is
  English; once `data.json` arrives, `app.js` sets `<html lang>` and the static texts and `aria-label`s
  by id. Before that, the page is English.
- **Keys are literals at the call site**: no f-strings, no variables, no sentences glued from translated
  pieces, because word order differs between languages. `tests/test_i18n.py` collects the keys of `t`, `tn`
  and `N_` from `socialdash/`, `render.py` and `web/*.js`, and checks that `locales/ru.json` has every key,
  no unused ones and the same placeholders. Values that logic depends on (statuses, keys, data fields) are
  never translated.

## Demo

`scripts/demo.py [--days N] [--out FOLDER] [--language CODE]`, with no network and no keys, creates an
invented history of every source and one custom metric in `<folder>/data` and the page in `<folder>/out`
(by default `demo/` at the root; it is in `.gitignore`). `--language` sets the page language (`en` or a
file in `locales/`); the invented content stays English. At the end the demo prints how to open the page:
`<Python> -m http.server -d demo/out 8765 --bind 127.0.0.1`, where Python is the one from `.venv` if it
exists, otherwise `python3` (on Windows, `py -3`).

## Tests

```bash
python -m pip install -r requirements-dev.txt     # pytest and cryptography (the tests check the GA4 JWT signature with it)
python -m pytest -q -W error -p no:cacheprovider tests
python scripts/secret_scan.py                     # --staged: the index, --history: the whole git history
git config core.hooksPath .githooks               # once per clone: the scanner before every commit
```

The page tests run `web/app.js` in node; without node they are skipped. CI (`.github/workflows/ci.yml`)
runs the scanner and the tests on Linux with Python 3.11 and 3.13, and on Windows with 3.12, with node;
`requests` and `telethon` are deliberately not installed there: the modules must load without them.
Fixtures are invented data in the format of real API answers: the repository holds no live numbers, the
author's or anyone else's.

`tests/test_i18n.py` checks the page language: the catalog against the code, the fallbacks, plurals,
numbers and dates in both languages, and that no Cyrillic sits outside its allowlist (`locales/ru.json`,
`README.ru.md` and the tests of the Russian page).

The secret scanner: exit code 0 means clean, 1 hits (file, type, the first 12 characters), 2 the scanner
did not work (an unknown flag, git did not answer). Key files from `SECRET_FILES` (the Telegram session,
the steps of its sign-in, the Google client JSON) are a hit by their name alone. The hook
`.githooks/pre-commit` checks the index (`secret_scan.py --staged`: exactly what goes into the commit) and
stops the commit both on a hit and on a scanner failure; it looks for Python 3.11+ under the names
`python`, `python3`, `py -3`. On Linux and macOS git runs the hook only if the file has the executable
bit: in the index it must have mode 100755 (a test checks this in a git clone). Git for Windows adds new
files with mode 100644; then run `git update-index --chmod=+x .githooks/pre-commit`. The CI step checks the
working tree, the index and the whole history.
