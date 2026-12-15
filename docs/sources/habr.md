# Habr

> **Status.** The only source that has run on live data in this repository: the collector,
> `run.py one habr`, `run.py auto` and the render on the profile of a public author. Not tested: an author
> without publications, an author with more than 500 publications, an author who publishes only in English,
> and how views build up over many days in a row.

The commands below are for macOS and Linux, from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same.

[Habr](https://habr.com) is a Russian-language tech publishing platform: authors post articles, readers
vote for them and for the authors' karma. It is the only source without keys, which makes it a good first
one: it tests the whole pipeline (collector → `data/habr.jsonl` → render → page) without any account.

## What appears on the page

A "Habr" card with the handle `@login`:

- followers, their growth over 7, 30 and 90 days, "day before" and "last day" (Habr is collected once a
  day: these are the difference between the two latest daily snapshots and the same difference a day
  earlier);
- karma with the number of votes and the rating rank (the period block shows not karma but its growth:
  "karma growth");
- under the number, the non-zero profile counters (articles, comments);
- the period block: views, the number of publications by publication date, comments on publications,
  karma growth;
- the 🔥 streak of days with publications and "days without a post";
- the three latest publications with links `https://habr.com/ru/articles/<id>/`;
- the "followers | views" switch, from the second daily snapshot.

Habr publications also count towards the shared "Posting activity by week" chart.

## What you need

Only the author's login: the part of the profile address `https://habr.com/ru/users/LOGIN/` (the profile
shows it as `@LOGIN`). Latin letters, digits, `_` and `-`, up to 40 characters; a leading `@` is fine.
No keys, no sign-in and no file in `secrets/`. The collector needs `requests` from `requirements.txt`.

## Settings in config.toml

```toml
[sources.habr]
enabled = true
login = "example_user"
```

There is one job, `habr`, in the plan `daily`: once per local day, on the first `run.py auto` after
`[schedule] daily_at` (00:45 by default). The health row turns "stale" when the snapshot is older than 26 h.

## Check

```bash
.venv/bin/python collectors/habr.py --login example_user   # one JSON line on stdout, exit 0; writes nothing
.venv/bin/python run.py check                              # habr in the list, nothing "missing"
.venv/bin/python run.py one habr                           # the line "… habr: ok", a snapshot in data/habr.jsonl
.venv/bin/python render.py                                 # the page in out/
```

Success: `run.py one habr` prints `habr: ok` and exits with code 0; in `out/health.json` the `habr` row
has `"status": "ok"`, `"last_error": null`, `"partial": null`.

The collector and `run.py one habr` go to the site, two requests or more each time. Do not run them many
times in a row: Habr's bot protection may block access for a while (`HTTP 403`, see below).

## The 90-day window

**Right away, from the first snapshot:**

- the number of publications over 7, 30 and 90 days: the author's list is complete, with no date limit
  (up to 500 publications);
- posting activity by week, 🔥 and "days without a post";
- the current followers, karma, rating and profile counters.

**Builds up from your own snapshots** (Habr gives only current and running values, no past days):

- views and comments per day, from the second daily snapshot; over an N-day window, N days after the first
  snapshot (like followers and karma growth), "—" until then; the comparison with the previous N days after
  about 2N days (both windows must be known in full);
- followers and karma growth over an N-day window, N days after the first snapshot, "—" until then;
- the followers and views lines fill up one point a day.

Views and comments over a window are shown only when every day of it is known. While the history is shorter
than the window, the card shows "—", and the period block has the hint "history starts {day}, the window
fills up on {day}". The 7-day window fills up 7 days after the first snapshot, the 30-day one after 30, the
90-day one after 90. If views, comments and karma growth have the same hint in one window (usually right
after connecting), it shows once, on the first of them.

Karma growth covers exactly the window: no snapshot on the window's first day gives the hint "no snapshot on
{day}", a stale series gives "last snapshot: {day}".

While the history is shorter than 90 days, the card says: "Habr does not provide past days: history starts
{day}, the 90-day window fills up on {day}". The window ends today, or yesterday while there is no snapshot
today, so on the day it fills up the note stays until the daily snapshot of that day.

**Never:** followers, karma, views and comments by day before you connected.

## How views per day are counted

Habr gives only the running number of views of a publication. The views of day D are the growth between the
first full snapshot of date D and the first full snapshot of date D+1 (dates follow your local day,
`utc_offset_hours`):

- Habr recounting views down gives no minus: the block takes `max(0, difference)`;
- a publication that came out after the earlier snapshot counts whole;
- a day counts only if the snapshots are 20–28 h apart;
- if collection failed for several days, only the sum over the whole gap is known: it is not split by days
  and counts in a window only if the gap lies inside it whole. If a window covers a gap only in part, its
  days in that window are unknown and the window has no number: "—" with the hint "no data for {day} [and N
  more days], the window fills up on {day}". The same hint shows when the window has a day without a pair of
  snapshots (not 20–28 h apart). The "fills up on" date is the day the window's start passes the last unknown
  day, if collection runs every day. On the line, gap days are gaps.

For a laptop this means: if one day it came on at 09:00 and the next at 21:00, the snapshots are more than
28 h apart, that day is missing from the views, and the windows that contain it show "—" until they move
past it.

## Limits and common errors

- **The API is unofficial** (`https://habr.com/kek/v2`, the JSON the site itself uses). It has changed
  before: posts and news became articles. The collector checks every field: a missing field is an entry in
  `errors` (on the page, "partial: …" in source health), not a zero.
- **More than 500 publications**: the list is not collected, with the error "more than 500 publications (5
  pages): the list is not collected; raise PAGES_MAX in collectors/habr.py".
- **Unknown login**: `profile: HTTP 404: no such user LOGIN`.
- **HTTP 403**: `profile: HTTP 403: Habr is temporarily limiting requests from this address (bot protection)
  — try again in a few hours; publications: HTTP 403: …` (both parts failed, no snapshot) or, if one part
  failed, "partial: publications — HTTP 403: Habr is temporarily limiting requests …" in source health.
  Habr itself answers with an empty body; the explanation comes from the collector. It is not the login and
  not a setting: the site sits behind bot protection (the answer is signed `Server: QRATOR`), and it
  temporarily blocks requests from your address, for example after a few runs in a row. The site does not
  say why or for how long. Do not run the collector again and again: repeat `run.py one habr` once a few
  hours later; if a VPN or a proxy is on, try without it. On schedule, `run.py auto` retries Habr itself in
  the next runs of the same day (up to 3 runs, once an hour), and if that fails too, on the next local day.
- **A login with invalid characters**: exit 2 and `argument --login: expected the login from the profile
  address habr.com/ru/users/LOGIN/: Latin letters, digits, _ and -`.
- **No login set**: `not set in the config: sources.habr.login`.
- **No `requests`**: `ModuleNotFoundError: No module named 'requests'`: the collector ran with the wrong
  Python. The scheduler must call the Python from `.venv`; dependencies: `.venv/bin/python -m pip install -r
  requirements.txt`.
- Publication bodies are not stored, only the title up to 80 characters.
