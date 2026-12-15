# AGENTS.md: setting up the dashboard

This file is for an AI coding agent (Claude Code, Codex and the like) that a person has asked to set up the
dashboard: "read AGENTS.md and set it up". Read it in full before the first command, then go step by step.
Each step has a check: do not move on until it passes.

## Who you are and what the result should be

You are setting up the dashboard on the person's machine (Windows, macOS or Linux). It is one static page:
how their social media and website grow over 7, 30 and 90 days. A scheduler on the same machine collects
the data; the project has no server. This version only shows data: it has no forecasts, ratings or
recommendations. One optional setting looks like a goal: `posts_per_week_target` of Threads. The person's
number is drawn as is, as a dashed "target" line on the post charts, and nothing is computed from it.

Done when:

1. The Python environment is in `.venv`, and the dependencies from `requirements.txt` are installed.
2. `config.toml` enables the platforms the person chose, and only those.
3. Every enabled source has passed `run.py one <key>` with the answer `ok` (the exception is Habr with
   `HTTP 403`, step 6).
4. `run.py check` exits with code 0.
5. The scheduler runs `run.py auto` once an hour.
6. The person has opened the page and sees "ok" in "Source health".
7. You have told the person what is connected, what will appear later and where everything is (section
   "Summary for the person").

## Safety rules

1. **Never read secrets out loud.** Do not print, retell or quote the contents of `secrets/`, tokens, keys,
   `api_hash` or session files: not in answers, not in commands, not in commits. Do not open them with
   commands like `cat` or `type`. `run.py check` checks that the files exist (it does not read them); a
   command that prints only the field names checks the format (step 6).
2. **The person puts the keys into the file.** Create a template file with placeholders and ask the person
   to open it in their editor and paste the values. There is no need to send keys in the chat. If the
   person sends a key in the chat anyway, write it to the file with your file-writing tool and never repeat
   it anywhere else. Commands where secrets are typed in (the Telegram sign-in, the YouTube sign-in,
   exchanging the Threads code and the Instagram token through `curl`) are run by the person in their own
   terminal; you do not run them. For Instagram, first suggest the Access Token Debugger: it needs no app
   secret (docs/sources/instagram.md, step 4). Do not suggest opening an address with the app secret in
   the browser's address bar: it would stay in the browser history and go into its sync.
3. **Never commit personal files.** `.gitignore` covers `config.toml` and the folders `data/`, `out/`,
   `secrets/`, `demo/` at the repository root, and only those folders; anywhere in the tree it also covers
   key files by pattern (`*.session`, `*.login.json`, `client_secret*.json`). Keep `[paths]` folders with
   other names, and the scripts and data of custom metrics, outside the repository: for a `[paths]` folder
   inside the repository, `run.py check` prints the line "warning: …". Do not change `.gitignore` and do
   not run `git add -f`. Do not commit or push unless the person asks.
4. **The page is personal statistics.** Do not publish `out/` (GitHub Pages, a public bucket, an open port)
   without the person's explicit consent. Start `http.server` only with `--bind 127.0.0.1`. For access from
   the internet, only a password over HTTPS (docs/setup.md).
5. **Paid things only with consent.** LinkedIn works through the paid Apify scraper: about $0.02 per daily
   run, about $0.72 a month, and up to $0.20 to seed the history. Do not enable it and do not run
   `run.py one linkedin` or `linkedin-posts` without the person's explicit "yes" to these amounts.
   `run.py one apify` is free.
6. **A Telegram session is access to the account.** `secrets/telegram.session` lets anyone read the
   person's messages and write on their behalf. Do not copy it, send it or open it with other programs.
7. **Nothing global.** Packages go only into `.venv`. `sudo`, system packages and installing Python only
   with the person's consent.
8. **Do not change the code unless asked.** First look for the cause in the table "If something goes
   wrong".

## How to write commands

- Run every command from the repository root (where `run.py` and `config.example.toml` are).
- The environment's Python in the commands below is `.venv/bin/python` (macOS, Linux). On Windows, replace
  it with `.venv\Scripts\python.exe` (PowerShell, cmd) or `.venv/Scripts/python.exe` (Git Bash); the rest of
  the command stays the same: Python on Windows understands paths with `/`. Do not activate the
  environment: call Python by its path.
- `run.py` and `render.py` take `--config PATH` (before the command: `run.py --config PATH check`); without
  it, they use `config.toml` at the repository root or the path in the `SOCIALDASH_CONFIG` variable.
- `python -m http.server` does not exit by itself: run it in the background or ask the person to run it in
  their own terminal.

## Step 1. Environment

```bash
python3 --version      # macOS, Linux
py -3 --version        # Windows; if there is no py: python --version
git --version
```

You need Python **3.11 or newer**. If there is no Python or it is older, ask the person to install 3.11+
(python.org, a package manager); do not install it yourself. If `python` on Windows says "Python was not
found" or opens the Microsoft Store, Python is not installed. Node is not needed.

Check: version 3.11+, and the current folder has `run.py` and `config.example.toml`.

## Step 2. Virtual environment and dependencies

```bash
python3 -m venv .venv                                  # Windows: py -3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -c "import requests, telethon; print('ok')"
```

On Debian and Ubuntu, the answer "ensurepip is not available" means the `python3-venv` package is needed
(`sudo apt install python3-venv`, with the person's consent).

Check: the last command prints `ok`.

## Step 3. Demo

Show the person what the page looks like before you ask for keys:

```bash
.venv/bin/python scripts/demo.py
.venv/bin/python -m http.server -d demo/out 8765 --bind 127.0.0.1
```

The demo creates an invented history of every source and one custom metric in `demo/data` and the page in
`demo/out`, with no network and no keys; `scripts/demo.py --language ru` builds the same page in Russian.
Ask the person to open http://127.0.0.1:8765/. Stop the server when they have looked.

Check: `demo/out/index.html` and `demo/out/data.json` exist.

## Step 4. Questions for the person

Ask them in one message:

1. **Which platforms do we connect?** Show the table:

   | Platform | What you will need | Paid |
   |---|---|---|
   | Bluesky | the handle | no |
   | Habr (a Russian-language tech publishing platform) | the login | no |
   | Site (Google Analytics 4) | access to the GA4 property, a Google Cloud project, a service account | no |
   | YouTube | a Google Cloud project, a sign-in in the browser on this machine | no |
   | Telegram | keys from my.telegram.org, a sign-in with your account by code; statistics only for a channel admin | no |
   | Threads | a Meta app, exchanging a code for a token in the terminal | no |
   | Instagram | a professional account linked to a Facebook Page; a Meta app; a token you renew by hand (a user token lives about 60 days; the page warns 21 days ahead) | no |
   | LinkedIn | an Apify account and its token | yes: about $0.72 a month |
   | Custom metric | an address that returns JSON with a number, or a command of your own | — |

2. **The local day**: `utc_offset_hours`, the offset from UTC by which "today", days and weeks are counted.
   One number, with no daylight saving time (London 0, Berlin 1, Moscow 3, New York -5). If the site is
   connected, better take the same zone as the GA4 property.
3. **The page title** (`title`), "My dashboard" by default.
4. **The page language** (`language`): `en` by default, or `ru` for Russian. Errors, logs and `run.py`
   output stay in English in any language.
5. **Where it will run:** a laptop (collects while it is on: a missed daily run goes out on the first start
   after the laptop wakes up, but the days when it was off stay gaps for sources whose API has no history)
   or a server (always on; view the page through an SSH tunnel or with a password). On a server without a
   browser, the YouTube sign-in is done on the laptop, and the key file is copied to the server.
6. **If LinkedIn is chosen:** do they agree to the Apify costs (about $0.02 a day) and to a one-time seeding
   of the post history (about $0.08)?

## Step 5. config.toml

Copy the example (with your file tool or a command) and create the keys folder:

```bash
cp config.example.toml config.toml          # PowerShell: Copy-Item config.example.toml config.toml
mkdir -p secrets && chmod 700 secrets       # PowerShell: New-Item -ItemType Directory -Force secrets
```

In `config.toml`:

- `title`, `language`, `utc_offset_hours`: from the person's answers.
- In the example every source has `enabled = false`. For now, enable **only a source without keys**, Bluesky
  (`enabled = true`, `handle`) or Habr (`enabled = true`, `login`), if the person chose it; enable the rest
  one by one in step 6. Leave the sources the person did
  not choose with `enabled = false`. A source is enabled if its `[sources.<name>]` table exists and has no
  `enabled = false`.
- Do not touch `[schedule]` and `[paths]` without a reason.

```bash
.venv/bin/python run.py check
```

Check: the config is read (no `run.py: …` line with a config error). Exit code 1 with "missing" or with
"no sources enabled" (neither Bluesky nor Habr is chosen, and the rest are still off) is normal while the
sources are not connected.

## Step 6. Sources one by one

Order: **a source without keys first**, Bluesky or Habr: it tests the whole pipeline (collector → `data/` →
render → `out/`). If neither is among the chosen ones, start with the simplest of the chosen: a custom metric
or the site.

If Habr answered `HTTP 403` (a row in the table "If something goes wrong"), that is the site's bot
protection, not a setup error. Do not repeat `run.py one habr` again and again: that will not lift the
limit. Leave Habr enabled, go on to the next source (it will test the pipeline) and repeat `run.py one
habr` once at the end of the setup. If it fails then too, tell the person that Habr will start collecting
on schedule once the site lifts the limit, and until then its health row will show an error.

For each source:

1. Read its document in full: it has the steps to get the keys, the file format, the settings and the
   errors.
2. Enable the source's table in `config.toml` and fill in the settings.
3. Create the key file from the template in the document's "Key file" section, with placeholders instead
   of values. Ask the person to open the file in their editor (give the full path) and paste their values,
   following the document's steps. Files that scripts create (`youtube.json`, `telegram.session`) the
   person creates by running the script in their own terminal.
4. Check the file format without printing the values (the file is read as bytes, as the collectors read
   it: UTF-8 with or without a BOM and UTF-16 work; `UnicodeDecodeError` means the file is in another
   encoding, save it as UTF-8):

   ```bash
   .venv/bin/python -c "import json,sys; print(sorted(json.load(open(sys.argv[1], 'rb'))))" secrets/<file>.json
   ```

5. `.venv/bin/python run.py check`: the source's jobs have no "missing".
6. The check commands from the table. Success is the line `<time> <key>: ok` and exit code 0. Then run
   `.venv/bin/python render.py`; in `out/health.json` the source's rows have `"status": "ok"` and
   `"last_error": null`. `"partial"` means a part of the data did not arrive, but the snapshot is usable:
   look into it with the source's document, but it is not a failure. For an error, see the table "If
   something goes wrong" and the errors section of the document.

| Source | Document | File in `secrets/` | Settings | Check |
|---|---|---|---|---|
| Bluesky | [docs/sources/bluesky.md](docs/sources/bluesky.md) | — | `handle` | `run.py one bluesky` |
| Habr | [docs/sources/habr.md](docs/sources/habr.md) | — | `login` | `run.py one habr` |
| Site (GA4) | [docs/sources/site.md](docs/sources/site.md) | `ga4.json` | `property`, `url` | `run.py one ga4` |
| YouTube | [docs/sources/youtube.md](docs/sources/youtube.md) | `youtube.json`, created by `scripts/youtube_login.py` | — | `run.py one youtube` |
| Telegram | [docs/sources/telegram.md](docs/sources/telegram.md) | `telegram.json`; `telegram.session`, created by `collectors/tg_login.py` | `channel` | `run.py one telegram`, `run.py one telegram-stats` |
| Threads | [docs/sources/threads.md](docs/sources/threads.md) | `threads.json` | — | `run.py one threads`, `run.py one threads-posts` |
| Instagram | [docs/sources/instagram.md](docs/sources/instagram.md) | `instagram.json` | — | `run.py one instagram`, `run.py one instagram-daily` |
| LinkedIn | [docs/sources/linkedin.md](docs/sources/linkedin.md) | `apify.json` | `profile_url` | `run.py one apify` (free); with consent: `run.py one linkedin`, `run.py one linkedin-posts` |
| Custom metric | [docs/metrics.md](docs/metrics.md) | the file from `secret`, if it is set | a `[[metrics]]` table | `run.py one metric-<key>` |

`run.py` in the table is short for the full command: `.venv/bin/python run.py one habr`.

Run the step-by-step Telegram sign-in (`send-code`, `sign-in`) yourself only if the person cannot run the
sign-in in their own terminal and agrees that the number and the code will pass through your command line
(docs/sources/telegram.md).

## Step 7. Overall check

```bash
.venv/bin/python run.py check
```

Check: exit code 0, no job has "missing", only the sources the person did not choose are disabled, and
there is no "warning: paths.…" line (a `[paths]` folder inside the repository).

## Step 8. The first full run

```bash
.venv/bin/python run.py hourly
.venv/bin/python run.py daily
.venv/bin/python run.py site        # only if the site is connected
```

Each command collects its plan and rebuilds the page. A manual `daily` or `site` marks the plan done for
the local day it was started on, and `run.py auto` will not repeat the plan that day. Failed jobs of the
plan `auto` retries in the next runs of the same day (after `daily_at` or `site_at`), up to 3 runs in all.

Optional, if the person wants:

- `.venv/bin/python run.py one ga4 --days 400`: the site's daily history up to 400 days back;
- `.venv/bin/python run.py one linkedin-posts --max-posts 40`: seeding the LinkedIn post history (about
  $0.08, only with consent).

Check: all three commands exit with code 0; `out/` has `index.html`, `data.json` and `health.json`.

## Step 9. Schedule

One task: once an hour, `<Python from .venv> <root>/run.py auto`. `auto` decides itself what is due: the
hourly plan every time, the daily ones (`daily`, `site`) once per local day after `[schedule] daily_at` and
`site_at`. A missed time is caught up on the first run after it: a plan with no mark for that time in
`data/schedule.json` (step 8 and every daily run set the mark) goes out at once. If the machine was off
yesterday after `site_at`, the site is collected in the morning for yesterday's time and once more after
today's `site_at`. Failed jobs of a daily plan `auto` retries in the next runs of the same day, up to 3
runs in all. Two runs never go at the same time (the lock `data/.run.lock`).

Find the absolute path of the root (`pwd` on macOS and Linux, `(Get-Location).Path` in PowerShell) and put
it in place of `/home/you/social-dashboard`, `/Users/you/social-dashboard` or
`C:\Users\you\social-dashboard`. Show the person what you are setting up, and set up one variant for their
system. Details and how to remove the task: [docs/setup.md](docs/setup.md#schedule).

**Linux, cron:**

```bash
(crontab -l 2>/dev/null; echo '50 * * * * /home/you/social-dashboard/.venv/bin/python /home/you/social-dashboard/run.py auto >> /home/you/social-dashboard/data/cron.log 2>&1') | crontab -
crontab -l
```

**Linux, a systemd timer** (instead of cron): create two files.

`~/.config/systemd/user/social-dashboard.service`:

```ini
[Unit]
Description=social-dashboard hourly run

[Service]
Type=oneshot
ExecStart=/home/you/social-dashboard/.venv/bin/python /home/you/social-dashboard/run.py auto
```

`~/.config/systemd/user/social-dashboard.timer`:

```ini
[Unit]
Description=social-dashboard hourly timer

[Timer]
OnCalendar=*-*-* *:50:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now social-dashboard.timer
systemctl --user list-timers social-dashboard.timer
loginctl enable-linger "$USER"        # on a server, so that the timer runs without a login
```

**macOS, launchd:** the file `~/Library/LaunchAgents/local.social-dashboard.plist`, with the content from
[docs/setup.md](docs/setup.md#macos-launchd) and the person's paths, then:

```bash
plutil -lint ~/Library/LaunchAgents/local.social-dashboard.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.social-dashboard.plist
launchctl kickstart gui/$(id -u)/local.social-dashboard
```

If the repository is in Documents, Desktop or Downloads, macOS may not let a background task in there:
suggest that the person moves the folder (for example, to `~/social-dashboard`).

**Windows, Task Scheduler**, in PowerShell (an agent with bash: write the lines to a `.ps1` file outside the
repository and run `powershell -NoProfile -ExecutionPolicy Bypass -File <file>`):

```powershell
$repo = "C:\Users\you\social-dashboard"
$action = New-ScheduledTaskAction -Execute "$repo\.venv\Scripts\pythonw.exe" -Argument "`"$repo\run.py`" auto" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(50) -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "social-dashboard" -Action $action -Trigger $trigger -Settings $settings
Start-ScheduledTask -TaskName "social-dashboard"
Start-Sleep -Seconds 5
while ((Get-ScheduledTask -TaskName "social-dashboard").State -in "Queued", "Running") { Start-Sleep -Seconds 10 }
(Get-ScheduledTaskInfo -TaskName "social-dashboard").LastTaskResult
```

`pythonw.exe` is the Python from `.venv` without a console window. A run takes from tens of seconds to a
few minutes, so the loop waits until the task finishes. `LastTaskResult` is the exit code of
`run.py auto`:

- `0`: the run succeeded (or was skipped: another run was going);
- `1`: some job failed or the page was not built: see "last error" in `run.py check`; a run whose lock
  another run took over exits the same way (for example, the machine slept in the middle of a run for more
  than 2 h);
- `2`: a config error: `pythonw.exe` does not show its text, `run.py check` prints it;
- `267009` (0x41301): the task is still running: wait and ask again;
- `267011` (0x41303): the task has never run yet.

To start the task now without waiting for :50: systemd, `systemctl --user start social-dashboard.service`;
launchd, `launchctl kickstart …` (above); Windows, `Start-ScheduledTask` (above). cron has no such command:
wait for :50.

Check: after the task runs, `generated_at` in `out/health.json` is updated (the render runs on every start,
even if there is nothing to collect); if there are hourly sources, their "last snapshot" in
`.venv/bin/python run.py check` is updated.

## Step 10. Where to view the page

On your own computer:

```bash
.venv/bin/python -m http.server -d out 8765 --bind 127.0.0.1
```

The address is http://127.0.0.1:8765/. The page opens only over HTTP: double-clicking `out/index.html`
does not work. The server is needed only while you look; the page does not reload by itself.

On a server: an SSH tunnel (no open ports) or a web server with a password: commands and examples for
Caddy and nginx are in [docs/setup.md](docs/setup.md#where-to-view-the-page). Open the page to the internet
only with the person's consent and with a password.

## Step 11. How to tell that everything works

- `.venv/bin/python run.py check`: exit code 0; the "last snapshot" of hourly jobs is at most an hour old,
  of daily ones at most a day; no "last error".
- `out/health.json`: every row has `"status": "ok"` (`stale` means the snapshot is older than the
  threshold, usually 26 h; `missing` means there are no snapshots); `last_error` is the text of the last
  error, `partial` lists the parts that did not arrive, `token_days_left` is the days until the token
  expires (Threads, Instagram; for Instagram, until the earlier of two dates: the token itself and its data
  access). On the page this is "token: N days", "token expires today" or "token expired".
- On the page: "Source health" with "ok", "stale" or "no snapshot", and "Updated … ago" in the header. It
  is orange when the page has not been updated for more than 2 h: the scheduler is not running.
- `data/status.json`: the result of the last run of each job (`last_ok`, `last_error`, `last_error_at`).

## Summary for the person

At the end, tell the person briefly:

- which sources are connected and which of their jobs are on the schedule;
- what will not appear right away: follower growth over 7, 30 and 90 days builds up from the dashboard's
  own snapshots for most platforms, so it appears after 7, 30 and 90 days; Habr views and comments build up
  the same way; until then the window shows "—" with a hint on the day the history starts (details in the
  section "The 90-day window" of each source's document);
- where the keys (`secrets/`), the config (`config.toml`), the data (`data/`) and the page (`out/`) are, and
  how to open the page;
- what to renew by hand: the Instagram token has no auto-renewal; its expiry is the earlier of two dates:
  the token itself (a user token lives about 60 days) and its data access (about 90 days from the last
  login); it shows in source health, and the card gets a note 21 days before it. The Threads token renews
  itself as long as the dashboard runs at least once in 60 days and the scheduler can write to the keys
  folder;
- how to stop the schedule (docs/setup.md, section "Schedule");
- which of the connected sources have not yet been tested with live keys in this repository (the "Status"
  column in README): if something does not collect, the error will show in source health.

## If something goes wrong

A collector's error text is the last line of its stderr; you see it in the output of `run.py one`, in
`data/status.json` (`last_error`), in `run.py check` and in source health on the page.

| Symptom (text) | Cause | What to do |
|---|---|---|
| `run.py: no config file: … — copy config.example.toml to config.toml` | no `config.toml` | step 5 |
| `run.py: TOML error in …` | TOML syntax | fix the line named in the message (quotes, brackets) |
| `run.py: cannot read the config (…): UnicodeDecodeError — the file is not UTF-8, save it as UTF-8` | `config.toml` is saved in another encoding (ANSI); UTF-8 with or without a BOM and UTF-16 with a BOM are read | save the file as UTF-8 |
| `run.py: unknown sources: …; available: …` | a typo in `[sources.<name>]` | the names: `threads`, `telegram`, `linkedin`, `instagram`, `youtube`, `bluesky`, `habr`, `site` |
| `run.py: utc_offset_hours: expected a number, got '3'` | the number is in quotes | `utc_offset_hours = 3` without quotes |
| `run.py: language: unknown language 'xx'; available: en, ru` | no file for this language in `locales/` | a code from the list, or `language = "en"` |
| `run.py: metrics.<key>: …` | an error in a `[[metrics]]` table | the text names the field; docs/metrics.md |
| `no sources enabled — set enabled = true in the right [sources.<name>] table or add [[metrics]] to config.toml` | every source has `enabled = false`, and there are no custom metrics | normal before step 6 (step 5); after that, enable the chosen ones (step 6) |
| `run.py: source X is disabled — set enabled = true in [sources.X] of the config` | `run.py one` for a disabled source | set `enabled = true` in its table (step 6) |
| `not set in the config: sources.habr.login` (and other `sources.…`) | a required setting is missing | fill it in `config.toml` |
| `missing in the secrets folder: …` | the key file is not in `secrets/` (or in the `[paths] secrets` folder) | create it as the source's document says |
| `warning: paths.<key> = … is inside the repository, and .gitignore covers only data, out, secrets and demo at its root: …` (`run.py check`) | a `[paths]` folder with another name is inside the repository: `git add .` would put it into a commit | a full path outside the repository, or the default name; the warning does not change the exit code of `check` |
| `run.py: another run is in progress (…/.run.lock) — try again in a minute` (exit code 3) | a scheduled run is going | wait; a run refreshes the lock before every job, and a lock not refreshed for 2 h is released by itself |
| `… skipped: another run is in progress (…)` in the log | the same for `auto` and the plans | nothing: the next run will collect |
| `… stopped: another run took over the lock (…)` in the log, exit code 1 | the run stood still for more than 2 h (for example, the machine slept in the middle of it), and the next run took the lock | nothing: the run that holds the lock marks the daily plan and builds the page |
| `timeout 140s` and similar | the collector did not finish in time | a slow network or API; repeat; if it keeps happening, look into the source's document |
| `ModuleNotFoundError: No module named 'requests'`, `requests is not installed: run Python from .venv; …`, `telethon is not installed: run Python from .venv; …` | the Python that ran is not the one from `.venv` | the path to the Python from `.venv` in the scheduler and the commands; step 2 |
| `cannot read the key file: UnicodeDecodeError` and other key file read errors with `UnicodeDecodeError` | the key file is not saved in Unicode (ANSI); the collectors read UTF-8 with or without a BOM and UTF-16 | save the file as UTF-8 |
| `stdout is not a JSON object` | the collector printed something other than a snapshot | run the collector directly (each has `--help`) and look at the output |
| `the Telegram session is not authorized; sign in with … collectors/tg_login.py --creds … --session …` | the session was ended in "Devices", or the sign-in was not done | sign in again (docs/sources/telegram.md) |
| `the session file is in use by another process (database is locked); …` | two processes on one session | do not run `tg_login.py` or the collector directly while `run.py` is running; repeat |
| `creds: the key file needs "api_id" (a number) and "api_hash" (a string) from my.telegram.org` | `telegram.json` has the wrong format | the template in docs/sources/telegram.md |
| `partial: stats — statistics unavailable (can_view_stats = false): …` | the account is not an admin with statistics, or the channel does not get them | normal for such a channel: subscribers and posts still come |
| `token: refresh HTTP 400: invalid_grant (the token was revoked or has expired — sign in again: … scripts/youtube_login.py --client …)` | the Google app is in Testing (a token for 7 days), or access was revoked | switch the app to In production and sign in again |
| `channel: the account has no channel` | an account without a channel was chosen at the YouTube sign-in | sign in again and choose the channel's account |
| `partial: analytics — … HTTP 403 …` (YouTube) | the YouTube Analytics API is not enabled, or access was not granted | docs/sources/youtube.md, step 2 |
| `creds: missing fields: client_email, private_key, private_key_id, token_uri` (GA4) | `ga4.json` is not a service account key: for example, the JSON of an OAuth client (`{"installed": …}`) | docs/sources/site.md, steps 3–4 |
| `creds: field type: not service_account` | the file downloaded for GA4 is not a service account key | docs/sources/site.md, steps 3–4 |
| `argument --property: the GA4 property number (Property ID) — digits only, e.g. 123456789` | `property` holds a `G-…` ID | the Property ID from the property settings |
| HTTP 403 "User does not have sufficient permissions for this property" (GA4) | the service account was not added to the property, or the number is wrong | docs/sources/site.md, step 5 |
| `token: HTTP 400: invalid_grant` (GA4) | the key was deleted, or the computer's clock is wrong | a new key; sync the clock |
| `key file …: ig_user_id must be the numeric account id in the Graph API, not a username` | `ig_user_id` holds a username | the id from `me/accounts` (docs/sources/instagram.md) |
| "token expired" on the Instagram card or in source health, HTTP 400 errors from Meta | the Instagram token has expired (a user token lives about 60 days), or its data access has (about 90 days) | a new token (docs/sources/instagram.md, steps 2 and 4), replace `access_token` |
| `key file …: no access_token` / `no user_id` (Threads) | `threads.json` has the wrong format | the template in docs/sources/threads.md |
| `partial: token — renewed token not saved to the key file (needs write access to the keys folder): …` (Threads) | the scheduler cannot write to the keys folder: the new token is written there as a tmp file that replaces the old one | give the user the scheduler runs as write access to the keys folder; until then, source health shows the expiry of the token in the file |
| `partial: token — …` (Threads) | the token renewal failed | it works on the old token; if that has expired ("token expired" in source health), steps 5–8 of docs/sources/threads.md |
| `linkedin.py: error: --max-usd 0.1 is below the expected run price (~$0.2): …` | the spend cap is below the run price | raise `max_usd` or `--max-usd` (with consent) |
| HTTP 402 (LinkedIn) | Apify is out of money | the "Apify limit" section; wait for the cycle to reset or top up |
| `profile: no such account: …` (Bluesky) | a typo in the handle, or the account changed it | the full handle from the profile address `bsky.app/profile/…` |
| `argument --handle: expected the full handle from the profile address` (Bluesky) | the handle has no domain: `name` instead of `name.bsky.social` | the full handle |
| `profile: HTTP 404: no such user …` (Habr) | wrong login | the login from the profile address |
| `profile: HTTP 403: Habr is temporarily limiting requests from this address (bot protection) — try again in a few hours; publications: HTTP 403: …` (Habr), or `partial: publications — HTTP 403: Habr is temporarily limiting requests …` | Habr's bot protection temporarily blocks requests from this address; the login and the settings have nothing to do with it | do not repeat again and again; go on with the other sources and run `run.py one habr` once later (step 6, docs/sources/habr.md) |
| `Could not load data.json: Failed to fetch — open the page through an HTTP server …` | the page was opened as a file | step 10 |
| `no snapshots yet: the first one appears after the next run of run.py` on a card | the source's jobs have not run yet | `run.py one <key>` (step 6) or wait for the schedule; `no snapshots yet: …` names what is missing (settings, a key file) |
| "Connect your first source" instead of cards | nothing is connected yet | step 5; the cards of that section hold a phrase per source that the person may send you |
| `set up is not finished: …` on the page | the source is on, but a setting or a key file is missing | step 6 for that source |
| "stale" in source health | the scheduler does not start, or the collector fails | `last_error` in the row; step 9 and the scheduler's log |
| "Updated …" in orange | the page has not been rebuilt for more than 2 h | the schedule is not working: step 9 |
| `i18n: …; the page stays in English` (from `render.py`) | the catalog `locales/<code>.json` of the page language is broken | fix the file as the reason says, or set `language = "en"`; README.md, "Add a language" |
| LastTaskResult 267009, 267011, 1 or 2 (Windows Task Scheduler) | the task is still running, has never run, a job failed (or another run took over the lock), or a config error | step 9, the list of codes under the Windows commands |
| `Python was not found…` or the Microsoft Store opens (Windows) | Python is not installed | install it from python.org; `py -3` |
| `ensurepip is not available` (Debian, Ubuntu) | no `python3-venv` package | `sudo apt install python3-venv` with consent |
| Garbled characters in the output, for example in place of dashes, "…" or post texts (Windows PowerShell) | the output is read in the console encoding | in this window, `[Console]::OutputEncoding = [Text.Encoding]::UTF8`, or Git Bash |

## Changing the code

If the person asks to change the dashboard, not just to set it up:

- How it works: [docs/architecture.md](docs/architecture.md); a new source:
  [docs/new-source.md](docs/new-source.md); if one number is enough, a custom metric:
  [docs/metrics.md](docs/metrics.md).
- Tests and the secret scanner:

  ```bash
  .venv/bin/python -m pip install -r requirements-dev.txt
  .venv/bin/python -m pytest -q -W error -p no:cacheprovider tests
  .venv/bin/python scripts/secret_scan.py          # --staged: the index, --history: the whole git history
  git config core.hooksPath .githooks              # once: the scanner before every commit
  ```

  The page tests run `web/app.js` in node; without node they are skipped. The hook checks the index
  (`secret_scan.py --staged`: exactly what goes into the commit) and stops the commit on a hit (scanner
  exit code 1) and on a scanner failure (exit code 2); it needs Python 3.11+ under the name `python`,
  `python3` or `py -3`.
- A collector in `collectors/` is a self-contained file: it imports none of its neighbours, prints one JSON
  line of the snapshot to stdout, has `scrub_error`/`emit`/`redact` copied verbatim from
  `collectors/common_snippet.md`, never puts `str(e)` into an error text, and imports third-party
  libraries inside functions.
- `run.py`, `render.py` and `socialdash/`: the standard library only, compatible with Python 3.11.
- Page texts are English in the code and go through `t()` / `tn()` (`socialdash/i18n.py`, `web/app.js`);
  their Russian is in `locales/ru.json`, and `tests/test_i18n.py` checks that every key is there. Error
  messages, logs and `run.py` output are English only and never go through `t()`.
- If you change the text of a message that the table "If something goes wrong" quotes, fix the table row
  too: `tests/test_docs.py` compares the quotes with the code.
- The page: other people's text only through `textContent`, links only https, no external requests.
- Fixtures in `tests/fixtures` hold invented data only.
- Forecasts, models, ratings and recommendations are not added to this version: the unknown stays "—" with
  an explanation.
