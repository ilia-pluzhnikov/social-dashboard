# Custom metric

> **Status.** New. Tested by the test suite, by hand against a local HTTP server and a local command, and
> with one request to a public https API (example 1 below). Not tested against real services with a key
> in a header or with redirects.

The commands below are for macOS and Linux, run from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same.

A custom metric is one number from any service of yours, with no code: newsletter subscribers, chat
members, repository stars, revenue, rows in your own spreadsheet. Each `[[metrics]]` table in
`config.toml` is a separate card on the page. If you need one number rather than a full platform with
posts, this is quicker than writing a source ([new-source.md](new-source.md)).

## Where the number comes from

Exactly one of two ways:

- **`url`**: a GET request; the response is JSON, and the number sits at `path`. If the service needs a
  key, it goes in one header (`header`), and the header value lives in the file `secret` in the secrets
  folder.
- **`command`**: your command, which prints one number to stdout.

## Settings

| Key | Required | What |
|---|---|---|
| `key` | yes | the name: lowercase Latin letters, digits and `_`, up to 30 characters. It names the snapshot file `data/metric-<key>.jsonl` and the job key `metric-<key>`. Change `key`, and the history starts over |
| `title` | yes | the title of the card and of the health row |
| `url` | one of `url` and `command` | an `https://…` address; `http://` only for `localhost` and `127.0.0.1` |
| `path` | no, only with `url` | a dot-separated path to the number: `"data.subscribers"`; in an array, a part made of digits is a zero-based element index (`"items.0.count"`); `""` (the default) means the response itself is the number |
| `header` | only together with `secret` | the name of the header with the key, e.g. `"Authorization"` |
| `secret` | only together with `header` | a file name in the secrets folder (no folders); the file holds one line, the whole header value, e.g. `Bearer <key>` |
| `command` | one of `url` and `command` | a list of arguments with full paths: `["/full/path/python", "/outside/the/repo/count.py"]` (example 3). It runs without a shell; the working folder is the folder of `config.toml` |
| `label` | no | the caption of the number on the card; "value" by default |
| `link` | no | a link from the card, `https://` only |
| `color` | no | the card color, `"#rrggbb"`; without it the color comes from a fallback palette |
| `plan` | no | `"daily"` (the default) or `"hourly"` |

The number is an integer or a decimal, also as a string: `42`, `"3.5"`. `"1 234"` and `"1,5"` are refused:
they do not tell which is the thousands separator and which the decimal mark. The page shows a decimal
number like this: below 1 in absolute value, up to three significant digits (`0.034`); from 1, up to two
decimals (`4.85`; `1,234.56`; `1234.567` → `1,234.57`); a whole number without decimals. A Russian page
writes them its own way (`0,034`, `1 234,57`).

The config is checked as a whole at every start: an error in a metric table stops `run.py` with a clear
text, e.g. `metrics.newsletter: expected exactly one of url and command`.

## Example 1. A number from public JSON

The stars of a public GitHub repository need no key. In GitHub's response the star count sits, among
other fields, in `watchers_count` (not the "watchers" of the web interface, but exactly the stars):

```toml
[[metrics]]
key = "stars"
title = "Repository stars"
url = "https://api.github.com/repos/<owner>/<repository>"
path = "watchers_count"
label = "stars"
link = "https://github.com/<owner>/<repository>"
```

## Example 2. With a key in a header

A newsletter service returns `{"data": {"subscribers": 1234}}` for a key in the `Authorization` header
(the address is invented: put in your service's address):

```toml
[[metrics]]
key = "newsletter"
title = "Newsletter"
url = "https://api.example.com/v1/stats"
path = "data.subscribers"
header = "Authorization"
secret = "newsletter.txt"
label = "subscribers"
```

The file `secrets/newsletter.txt` is one line; create it in your editor:

```
Bearer <your key>
```

A key in the address (`…?api_key=…`) works too, but then it sits in `config.toml`; a header with a file in
`secrets/` is safer. The key goes no further than the original address: a redirect to another host, port
or scheme stops the request.

The runner passes the address to the collector not as an argument but in the environment variable
`SOCIALDASH_METRIC_URL` (the collector's `--url-from-env` flag): any user of the machine can see a
process's command line (`ps`), while only the process owner sees its environment. The address never
reaches the run log, `data/status.json` or health.

## Example 3. Your own command

The number of rows in your file `subscribers.csv` (without the header row). Keep your scripts and data
**outside the repository folder**, e.g. in `/home/you/dashboard-local/`: `.gitignore` covers only
`config.toml`, `data/`, `out/`, `secrets/` and `demo/`, and `git add .` would put everything else in the
repository into a commit, the subscriber list with its addresses included. The script is
`/home/you/dashboard-local/count_rows.py`, and the table sits next to it:

```python
from pathlib import Path

rows = Path(__file__).with_name("subscribers.csv").read_text(encoding="utf-8").splitlines()[1:]
print(sum(1 for row in rows if row.strip()))
```

```toml
[[metrics]]
key = "csv_rows"
title = "Subscribers from the table"
command = ["/home/you/social-dashboard/.venv/bin/python", "/home/you/dashboard-local/count_rows.py"]
plan = "hourly"
```

Use full paths. The interpreter: a scheduler (cron, launchd, Windows Task Scheduler) runs the command
with its own short `PATH`, where plain `python` may be missing or be a different one. On Windows the
command runs without a console window: `python.exe` or `curl.exe` under Task Scheduler do not open a
window on every run. The script path: the command runs from the folder of `config.toml`, that is, from
the repository, and a relative path would point inside it. The script finds the table next to itself
through `Path(__file__)`, whatever the working folder. On Windows, forward slashes are handy in paths:
`"C:/Users/you/social-dashboard/.venv/Scripts/python.exe"`, `"C:/Users/you/dashboard-local/count_rows.py"`.

## Check

```bash
.venv/bin/python run.py check                  # a line custom metrics: metric-<key> "<title>", nothing "missing"
.venv/bin/python run.py one metric-newsletter  # "metric-newsletter: ok"
.venv/bin/python render.py
```

To see the number or the reason for a refusal without the runner:

```bash
.venv/bin/python collectors/metric.py --key stars --url https://api.github.com/repos/<owner>/<repository> --path watchers_count
```

With the `--url` flag the address shows in the process list while the run lasts and stays in the shell
history. Pass an address with a key the way the runner does, in an environment variable:
`SOCIALDASH_METRIC_URL='<address>' .venv/bin/python collectors/metric.py --key newsletter --url-from-env --path data.subscribers`.

## On the page

The card comes after the platforms, in config order: the current value with its caption, growth over 7,
30 and 90 days, "day before" and "last day" (the difference between the two latest daily snapshots and
the same difference a day earlier; for a metric with `plan = "hourly"`, "yesterday" and "today": growth
over your local yesterday and today), a line for the selected window, a link. Metrics do not add up with
platform followers: they are not in the "Total audience", the common follower chart, posting activity or
the posts. On a page with metrics only, the platform sections are hidden. Health has a row with the
metric's title, "stale" if the snapshot is older than 26 h (for `hourly` too).

## Windows of 7, 30 and 90 days

The service returns only "now", it has no history: the series builds up from your own snapshots from the
first run on (the value at the close of each local day). Growth over 7 days appears 7 days after you add
the metric, over 30 days after 30, over 90 days after 90; until then the card shows "—" and a note like
"snapshots since 12 Oct 2026: growth over 7, 30 and 90 days appears once the history covers the window".
Nothing is filled in or replaced by a number for a shorter window.

Growth covers exactly 7, 30 and 90 days: the end is today (until today's snapshot, yesterday), the start
is exactly one window earlier. No snapshot on the window's first day (the machine did not collect that
day): "—" and the hint "no snapshot on 12 Oct". A stale series (no snapshot today or yesterday): "—" for
every window with the hint "last snapshot: 9 Oct", and then there is no "snapshots since …" note. Until
today's snapshot, the note counts short history from yesterday.

## Limits

- One number per metric. GET and JSON only; at most 1 MiB and 30 s per request, 40 s per command.
- One header with a key. Services that need a signed request or OAuth go through `command`: your script
  gets the number any way it likes and prints it.
- No history is loaded from the service.
- Remove a `[[metrics]]` table, and its card and job disappear; the file `data/metric-<key>.jsonl` stays.

## Common errors

The text is the last line of the error; you see it in `run.py one`, in `data/status.json` and in health.

| Text | What to do |
|---|---|
| `at data: no key "subs"` | a wrong `path`: open the service's response and check the path |
| `at path data: expected a number, got an object` | the path leads to an object: extend it to the number |
| `HTTPError HTTP 401` / `HTTP 403` / `HTTP 404` | a wrong key, no access or the wrong address |
| `the response is not JSON` | the service returns something other than JSON (a login page, HTML) |
| `missing in the secrets folder: newsletter.txt` | create the `secret` file in the secrets folder |
| `newsletter.txt: expected one line, the header value` | the secret file has more than one line |
| `redirect to another host: the key header was not sent there, the request is stopped` | give the service's final address |
| `the command did not print a number: print only the number, e.g. 42` | the command prints extra text: leave only the number |
| `the command did not start: FileNotFoundError` | the program from `command` was not found: give the full path |
| `the command exited with code N` | the command failed; run it yourself from the folder of `config.toml`: the dashboard does not read its stderr |
| `metrics.<key>.url: expected an https://… address (http:// only for localhost and 127.0.0.1)` | change the address to https |
