# How to add a source

**First check whether a custom metric is enough.** If you need one number from a service (subscribers,
members, stars, revenue), a `[[metrics]]` table in `config.toml` is enough: no code, no tests and no
changes to the page: [metrics.md](metrics.md). A full source is needed when the platform has posts, daily
series and its own card with a period block.

How everything fits together is in [architecture.md](architecture.md); here is what to change and where.
The examples of a source without keys are Bluesky, the shorter one (`collectors/bluesky.py`,
`socialdash/blocks/bluesky.py`, `tests/test_bluesky.py`), and Habr, which also builds daily views from
running totals (the same files with `habr`).

## 1. The collector: `collectors/<source>.py`

A self-contained file: it imports none of its neighbours and runs on its own as
`python collectors/<source>.py <arguments>`.

- Arguments go through `argparse`: `--creds PATH` (the JSON key file), `--utc-offset HOURS` (if the
  collector needs the local day), and the rest are the source's settings (`--login`, `--channel`, …).
  A missing required flag gives exit code 2 and `usage`.
- stdout gets **one JSON line**:
  `{"v": 1, "source": "<key>", "captured_at": "<ISO UTC>", "data": {…}, "errors": {…}}`.
- Each part of the data is in its own `try`: a failed part is an entry `errors["part"] = "text"`, the
  snapshot is usable, exit code 0. If nothing was collected, exit code 1 and the reason as the last line of
  stderr; no snapshot is written. An answer without an expected field is also an entry in `errors`, not a
  silent zero.
- Copy `scrub_error`, `emit` and (if there is a token) `redact` **verbatim** from
  [collectors/common_snippet.md](../collectors/common_snippet.md): a test compares the copy. An error text
  holds the exception type, the HTTP code and `error.message`, **never `str(e)`**: it holds the URL with
  the token.
- A secret is never printed: not to stdout, not to stderr, not into `errors`. Send the token in the
  `Authorization: Bearer` header, not as a URL parameter, where the API allows it.
- Import `requests` and other third-party libraries inside functions: the tests load the module without
  them. Do not add new dependencies without need; if one is needed, add it to `requirements.txt`.
- Time limits: the total request budget and the request timeout are shorter than the job's timeout in
  `socialdash/jobs.py`, so that the collector has time to print a partial snapshot before the runner
  kills it. When the budget runs out, the entry is `errors[part] = "out of time (budget N s)"`.
- If the API gives a history, ask for the longest page window (`blocks.WINDOWS`, now 90 days) and, if a
  comparison is needed, for the same window before it. The collector keeps its own copy of the windows
  constant (it does not import the package): a test compares it with `blocks.WINDOWS`.
- Every text the collector prints is a diagnostic: plain English, never through `t()`. People search for
  these texts and paste them.

## 2. The config: `socialdash/config.py` and `config.example.toml`

- The name of a platform with a card goes into `PLATFORMS` (the default order on the page). A section that
  is not a platform (like `site`) goes only into `SOURCES`, and then it has to be wired into
  `render.build` separately.
- `config.example.toml` gets a `[sources.<source>]` table with `enabled = false`, invented values and
  comments on every setting.

## 3. The job: a line in `socialdash/jobs.py`

```python
Job("myplatform", "myplatform", "myplatform.py", "daily", 120, N_("My platform"),
    settings=(("login", "--login"),), utc_offset=True, **_files("myplatform.json")),
```

The fields: the key (the file `data/<key>.jsonl` and the health row), the config table, the collector file,
the plan (`hourly`, `daily` or `site`), the timeout in seconds, the health row title (page text, so mark
it with `N_` and add its translation to the catalog, step 6; a bare platform name like "LinkedIn" needs
neither); `mode` holds the collector's positional arguments, `files`/`needs` the files in the secrets folder
(`_files("name.json")` passes the path with the `--creds` flag and requires the file), `settings` the
required settings (`(name, flag)`), `optional` the optional ones, `utc_offset=True` passes `--utc-offset`,
and `stale_h` is the "stale" threshold (26 h by default). The runner, `run.py check` and source health take
the jobs from here: they need no registration anywhere else. For a platform with a card, the key of the job
that collects its followers equals the platform name: the render sets the card's `cadence` from that job's
plan (the labels "yesterday / today" or "day before / last day"), and a test checks that such a job
exists. If the token has an expiry, add the paths to it in the snapshot to `TOKEN_EXPIRY` in
`socialdash/blocks/health.py`; there may be several (Instagram has the token itself and its data access),
and source health takes the earliest, skipping a passed date if a later snapshot still brought data.

## 4. The block: `socialdash/blocks/<source>.py`

A platform block is a module with four functions:

| Function | What it returns |
|---|---|
| `followers_daily(ctx)` | `{date: followers}` at the close of each local day (`series.daily_close`) |
| `card(ctx, daily)` | `blocks.card_base(title, handle, daily, ctx.today)` plus its own fields: `views` (`blocks.views_part`), `period {window: [metrics]}`, `pulse`, `days_since_post`, `streak`, `captured_at`, `notes` |
| `recent_posts(ctx)` | a list of posts or `blocks.no_posts()` |
| `post_times(ctx)` | a list of publication times, or `None`: "unknown" |

Rules:

- Snapshots through `ctx.latest(key)` / `ctx.snapshots(key)`, settings through `ctx.settings("<source>")`.
  A part missing from the latest snapshot can come from an earlier one at most 48 h old:
  `blocks.latest_part`.
- Dicts "by window" are built from `blocks.WINDOWS`: no hard-coded `"7"`, `"30"`, `"90"`. Daily series are
  `blocks.SPARK_DAYS` long.
- **A window without history.** If the source has no data for the whole window, the window's value is
  `None` (on the page, "—") with a hint next to the metric or a card note: the day the history starts and
  when the window fills up. A sum over a window only when every day of it is known; growth is
  `series.delta` (exactly over the window), and if it is missing for a reason other than a short history,
  `blocks.delta_gap` gives the reason ("no snapshot on {day}", "last snapshot: {day}"). Never put in the
  number of a shorter window, and never fill anything in.
- **Page texts** (labels, hints, notes) are English in the code and go through the translation functions
  of `socialdash/i18n.py`: `t("no data for {day}", day=day_short(d))`, `tn(n, "{n} post", "{n} posts")`. The
  key is a literal at the call site, with named `{placeholders}`: no f-strings, no `+`, no `.format()`, and
  no sentence glued from translated pieces, because word order differs between languages. A module-level
  label holds the English text marked with `N_("...")` and goes through `t()` where the data is built.
  Numbers, dates and lists go through `number`, `day_short`, `day_full`, `join_and` and `day_list`, so that
  they follow the page language. Values that logic depends on (statuses, keys, data fields) are never
  translated.
- A broken snapshot line (not an object, a bad timestamp, not a number) is skipped; it does not bring the
  block down.
- Other people's text (posts, titles) is data only: the page shows it through `textContent`, links only
  as `https`.
- The standard library only, compatible with Python 3.11.

## 5. The render: `render.py`

- The block's module goes into `PLATFORM_BLOCKS`, its color into `COLORS`.
- A platform's own chart goes into `PLATFORM_CHARTS` (`"<name in charts>": ("<platform>", "<block
  function>")`).
- Posts in "Posting activity by week": a line in `CONTENT` in `socialdash/blocks/overview.py`.
- "What else you can connect": a line in `SOURCES` in `socialdash/blocks/connect.py` (what it shows, what it
  needs, how hard, the cost, the guide), or a new person never learns of the source. A test checks it.

## 6. The page and the catalog: `web/app.js`, `locales/ru.json`

- The platform goes into `PLATFORMS` and `COLORS` (a test compares them with
  `socialdash.config.PLATFORMS` and `render.COLORS`), its name into `NAMES`, the card's default mode into
  `DEFAULT_CARD_MODE` (if the card has `views`). If its audience is "subscribers" rather than "followers",
  add it to `SUBSCRIBERS`.
- A chart of its own goes into `PLATFORM_PANELS`, with a drawing function.
- Each section is in its own `try`; with no data, the section or chart is not drawn. The page makes no
  external requests.
- Page texts in `app.js` go through `t(key, vars)` and `tn(n, one, other, vars)` with the same rules as in
  Python: the key is the English template, a literal at the call site; a constant label is marked with
  `N_("...")`.
- Every new key of `t`, `tn` and `N_`, in Python and in `app.js`, gets its Russian translation in
  `locales/ru.json`: `"strings"` for `t` and `N_`, `"plurals"` for `tn` (the singular is the key, with three
  Russian forms: one, few, many). `tests/test_i18n.py` collects the keys from the code and fails on a key
  missing from the catalog, on an unused one, on different placeholders and on a key built from pieces.

## 7. Tests and fixtures

- `tests/test_<source>.py`: parsing answers on a stub `requests` (`load_collector` from
  `tests/conftest.py`), partial failures, exit codes 0/1/2, that the secret never gets into the output,
  that the collector accepts the arguments from `jobs.args`, the verbatim copy of `common_snippet.md`, the
  collector's windows equal to `blocks.WINDOWS`, the block on fixtures and on an empty data folder.
- The source goes into `SOURCES` in `tests/conftest.py` (with invented settings); if needed, expectations in
  `tests/test_render.py`, `tests/test_overview.py`, `tests/test_web.py`.
- Tests expect the English page; for the Russian page, use the `lang_ru` fixture of `tests/conftest.py`.
  Cyrillic is allowed only in the files listed in `CYRILLIC_ALLOWED` of `tests/test_i18n.py`.
- Fixtures are `tests/fixtures/<source>/<key>.jsonl`: **invented** data in the format of real API answers.
  No live numbers, names or links, yours or anyone else's. If you take the shape from a live answer, strip
  the signed URLs, tokens and everything personal: the secret scanner catches only what looks like a key.
- A new kind of secret gets a pattern in `PATTERNS` in `scripts/secret_scan.py`. A new key file that cannot
  be recognized by its content (binary, like the Telegram session) gets a pattern in `SECRET_FILES` of the
  same file and the same line in `.gitignore` (a test compares them).

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q -W error -p no:cacheprovider tests
.venv/bin/python scripts/secret_scan.py
```

The page tests run `web/app.js` in node; without node they are skipped, and in CI they run.

## 8. Documentation

- `docs/sources/<source>.md`, following its neighbours: what is on the page, what you need, the keys step
  by step, the key file with invented values, the settings, the check, the 90-day window, errors, what is
  not tested.
- A row in the sources table of `README.md` and in the sources table of `AGENTS.md`.

## What not to add

This version only shows data: it has no forecasts, models, ratings or recommendations. The unknown stays
unknown ("—" and an explanation); it is not filled in.
