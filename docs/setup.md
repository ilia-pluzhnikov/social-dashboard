# Manual setup

This document is for people who set up the dashboard themselves, without an agent. For an agent, see
[AGENTS.md](../AGENTS.md): the same steps as instructions, plus a "symptom → cause → what to do" table.

Everything runs on your machine: a scheduler starts `run.py auto` once an hour, the collectors put
snapshots into `data/`, and the render builds the page in `out/`. The project has no server. Requests
go only to these places: the platforms' own APIs; Apify, if LinkedIn is on (its scrapers get the profile
address and your Apify token, see [linkedin.md](sources/linkedin.md)); the addresses you set in your
custom metrics.

## What you need

- Windows, macOS or Linux.
- Python 3.11 or newer. Check: `python3 --version` (macOS, Linux), `py -3 --version` or
  `python --version` (Windows).
- git, to clone the repository and to update.
- Accounts on the platforms you want to connect, and their keys: see the document of each source in
  [docs/sources/](sources/).

## Installing

From the folder where you want the dashboard:

**macOS, Linux:**

```bash
git clone https://github.com/ilia-pluzhnikov/social-dashboard.git
cd social-dashboard
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

**Windows (PowerShell):**

```powershell
git clone https://github.com/ilia-pluzhnikov/social-dashboard.git
cd social-dashboard
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

If there is no `py`, use `python`. If `python` opens the Microsoft Store or says "Python was not found",
Python is not installed: install it from python.org.

On Debian and Ubuntu, `python3 -m venv` may answer "ensurepip is not available": install the
`python3-venv` package (`sudo apt install python3-venv`) and repeat.

From here on, the commands use `.venv/bin/python` (macOS, Linux). On Windows, write
`.venv\Scripts\python.exe`; the rest of the command stays the same: Python on Windows understands paths
with `/`.

## Demo

To see the page on invented data, with no keys and no network:

```bash
.venv/bin/python scripts/demo.py
.venv/bin/python -m http.server -d demo/out 8765 --bind 127.0.0.1
```

Open http://127.0.0.1:8765/; stop the server with Ctrl+C. The demo data is in `demo/` (it is in
`.gitignore`) and does not affect your dashboard. `scripts/demo.py --days N` sets the length of the
invented history (2–730 days, 200 by default), `--out FOLDER` a folder other than `demo/`, and
`--language ru` the page language (the invented content stays English). The demo needs no dependencies:
Python 3.11+ is enough.

## Config

Copy the example and open `config.toml` in an editor:

```bash
cp config.example.toml config.toml            # Windows (PowerShell): Copy-Item config.example.toml config.toml
```

The file is read as UTF-8 with or without a BOM, and as UTF-16 with a BOM: a file from Notepad works, and
so does one written with `Set-Content -Encoding UTF8` or `>` in PowerShell 5.1. A file in another encoding
(ANSI) gives the error "run.py: cannot read the config (…): UnicodeDecodeError — the file is not UTF-8,
save it as UTF-8".

- `title`: the title of the page and of the browser tab.
- `language`: the page language, `en` by default. `ru` gives the page in Russian; another language is a
  file in `locales/` (README.md, "Add a language"). Error messages, logs and `run.py` output stay in
  English in every language.
- `utc_offset_hours`: **the local day**, the offset from UTC in hours; it may be fractional (`5.5`). It
  sets what counts as "today", the daily series and the weeks. There is no daylight saving time: pick one
  value. If you connect the site, better take the reporting time zone of your GA4 property.
- `order`: the order of the cards (optional).
- `[schedule]`: when the daily plans run: `daily_at` (`00:45` by default) and `site_at` (`12:45`), in your
  local day.
- `[paths]`: the folders for data, the page and the keys; by default `data`, `out` and `secrets` next to
  `config.toml`. `.gitignore` covers only these names at the repository root. Keep a folder with any other
  name outside the repository (a full path): inside it, `git add .` would add the folder to a commit, with
  the keys if it is the keys folder. `run.py check` warns about such a folder with the line "warning:
  paths.<key> = … is inside the repository, …" (the exit code does not change).
- `[sources.<source>]`: a source is enabled if its table exists and has no `enabled = false`. In the
  example every source is off: set `enabled = true` for the ones you connect and fill in their settings.
- `[[metrics]]`: custom metrics, see [metrics.md](metrics.md).

The config can live elsewhere too: `run.py --config PATH …`, `render.py --config PATH` or the environment
variable `SOCIALDASH_CONFIG`.

The keys live in the `secrets/` folder, one file per source. Create it (on macOS and Linux, closed to
other users):

```bash
mkdir -p secrets && chmod 700 secrets       # Windows (PowerShell): New-Item -ItemType Directory secrets
```

`secrets/`, `config.toml`, `data/`, `out/` and `demo/` at the repository root are covered by `.gitignore`:
do not force them into git, and do not send key files by email or in chats. Besides them, `.gitignore`
covers only key files by pattern, anywhere (`*.session`, `*.session-journal`, `*.login.json`,
`client_secret*.json`): keep your own files (the scripts and data of custom metrics, `[paths]` folders
with other names) outside the repository.

To check the config and the keys (the key files are not read, only checked to exist):

```bash
.venv/bin/python run.py check
```

Exit code 0 means the enabled sources have everything. Otherwise the job's line says "missing: …".

## Sources

Connect them one at a time and check each one. Start with Bluesky or Habr: they need no keys and test the
whole path from the collector to the page.

| Source | Document | File in `secrets/` |
|---|---|---|
| Bluesky | [bluesky.md](sources/bluesky.md) | — |
| Habr | [habr.md](sources/habr.md) | — |
| Site (Google Analytics 4) | [site.md](sources/site.md) | `ga4.json` |
| YouTube | [youtube.md](sources/youtube.md) | `youtube.json` (created by `scripts/youtube_login.py`) |
| Telegram | [telegram.md](sources/telegram.md) | `telegram.json`, `telegram.session` (created by `collectors/tg_login.py`) |
| Threads | [threads.md](sources/threads.md) | `threads.json` |
| Instagram | [instagram.md](sources/instagram.md) | `instagram.json` |
| LinkedIn (paid) | [linkedin.md](sources/linkedin.md) | `apify.json` |
| Custom metric | [metrics.md](metrics.md) | the file from `secret`, if needed |

One source takes one or two `run.py one <key>` commands; the answer is the line `<time> <key>: ok` or the
error text.

## First run

```bash
.venv/bin/python run.py hourly     # everything hourly, then the page
.venv/bin/python run.py daily      # everything daily, then the page
.venv/bin/python run.py site       # the site, if it is connected
```

After this the page is in `out/`. `run.py auto` decides itself what is due: the hourly plan every time,
the daily ones once per local day after `daily_at` and `site_at`. A manual `run.py daily` or `site` marks
the plan done for the local day it was started on, and `auto` will not repeat the plan that day; failed
jobs of the plan `auto` retries in the next runs of the same day, up to 3 runs in all.

## Schedule

You need one task: once an hour, `<Python from .venv> <folder>/run.py auto`. The paths are absolute: find
the folder with `pwd` (macOS, Linux) or `(Get-Location).Path` (PowerShell) in the dashboard folder and put
it in place of `/home/you/social-dashboard`, `/Users/you/social-dashboard` or
`C:\Users\you\social-dashboard`.

If the machine was off or asleep at the set hour, the daily plan goes out on the first run after it wakes
up: both today's, after its hour, and yesterday's. A laptop that was off yesterday after `site_at` collects
the site in the morning for yesterday's time, and once more after today's `site_at`. The days when the
machine was off stay gaps for the sources whose API has no history (followers, Habr, custom metrics).
Failed jobs of a daily plan (for example, the network was not up yet after waking) `auto` retries in the
next runs of the same day, up to 3 runs in all. Two runs never go at the same time: the second one sees
the lock `data/.run.lock` and skips its turn.
Set up the task after the first run: by then the `data/` folder exists, and the log is written there.

### Linux: cron

```bash
(crontab -l 2>/dev/null; echo '50 * * * * /home/you/social-dashboard/.venv/bin/python /home/you/social-dashboard/run.py auto >> /home/you/social-dashboard/data/cron.log 2>&1') | crontab -
crontab -l
```

It runs at :50 every hour; the log is `data/cron.log` (a line for every job of a run, 1–2 MB a year). To
remove it: `crontab -e` and delete the line.

### Linux: systemd timer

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
journalctl --user -u social-dashboard.service -n 50      # the log of the runs
loginctl enable-linger "$USER"                            # on a server: the timer runs without a login
```

To remove it: `systemctl --user disable --now social-dashboard.timer`.

### macOS: launchd

Do not put the dashboard folder in Documents, Desktop or Downloads: macOS may not let a background task
into these folders. `~/social-dashboard`, for example, works.

`~/Library/LaunchAgents/local.social-dashboard.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>local.social-dashboard</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/social-dashboard/.venv/bin/python</string>
    <string>/Users/you/social-dashboard/run.py</string>
    <string>auto</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Minute</key>
    <integer>50</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>/Users/you/social-dashboard/data/launchd.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/you/social-dashboard/data/launchd.log</string>
</dict>
</plist>
```

```bash
plutil -lint ~/Library/LaunchAgents/local.social-dashboard.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.social-dashboard.plist
launchctl kickstart gui/$(id -u)/local.social-dashboard     # run now
launchctl print gui/$(id -u)/local.social-dashboard         # the state and the last exit code
```

To remove it: `launchctl bootout gui/$(id -u)/local.social-dashboard` and delete the file.

### Windows: Task Scheduler

In PowerShell (a normal one, not as administrator), with your folder in the first line:

```powershell
$repo = "C:\Users\you\social-dashboard"
$action = New-ScheduledTaskAction -Execute "$repo\.venv\Scripts\pythonw.exe" -Argument "`"$repo\run.py`" auto" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(50) -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "social-dashboard" -Action $action -Trigger $trigger -Settings $settings
```

- `pythonw.exe` is the same Python from `.venv`, but without a console window, which would otherwise flash
  every hour.
- Without `-AllowStartIfOnBatteries` and `-DontStopIfGoingOnBatteries`, the task does not start on a laptop
  running on battery; `-StartWhenAvailable` runs a missed turn after the machine wakes up.
- The task runs while you are signed in to Windows.

```powershell
Start-ScheduledTask -TaskName "social-dashboard"            # run now
Get-ScheduledTaskInfo -TaskName "social-dashboard"          # LastRunTime, LastTaskResult
Unregister-ScheduledTask -TaskName "social-dashboard" -Confirm:$false   # remove
```

A run takes from tens of seconds to a few minutes, so right after `Start-ScheduledTask` there is no result
yet. To wait for it:

```powershell
Start-Sleep -Seconds 5
while ((Get-ScheduledTask -TaskName "social-dashboard").State -in "Queued", "Running") { Start-Sleep -Seconds 10 }
(Get-ScheduledTaskInfo -TaskName "social-dashboard").LastTaskResult
```

`LastTaskResult` is the exit code of `run.py auto`:

- `0`: the run succeeded (or was skipped: another run was going);
- `1`: some job failed or the page was not built: the cause is the "last error" in
  `.venv\Scripts\python.exe run.py check` and in `data/status.json`; a run whose lock another run took over
  exits the same way (for example, the computer slept in the middle of a run for more than 2 h);
- `2`: a config error: `pythonw.exe` does not show its text, `.venv\Scripts\python.exe run.py check`
  prints it;
- `267009` (0x41301): the task is still running: wait and ask again;
- `267011` (0x41303): the task has never run yet.

The task has no log: the result of each run is in `data/status.json` and in source health on the page.

## Where to view the page

The page opens **only over HTTP**: double-clicking `out/index.html` will not work. The browser does not let
the page read `data.json` from disk, and the page says "Could not load data.json".

**On your own computer:**

```bash
.venv/bin/python -m http.server -d out 8765 --bind 127.0.0.1
```

Open http://127.0.0.1:8765/. The server runs while the command is open. `--bind 127.0.0.1` is required:
without it `http.server` listens on every network interface, and anyone on your network will see the page.
The page does not refresh by itself: reload it after a run.

**The dashboard on a server, viewed from a laptop, with no open ports:** an SSH tunnel.

```bash
ssh -L 8765:127.0.0.1:8765 you@server "cd ~/social-dashboard && .venv/bin/python -m http.server -d out 8765 --bind 127.0.0.1"
```

While the command is open, the page is at http://127.0.0.1:8765/ on the laptop.

**On the internet, only with a password.** The page shows your personal statistics: followers, views,
posts, site traffic, Apify spending. Anyone can see an open address: do not publish the page without a
password (it has `noindex`, but that is not protection). Basic auth passwords only over HTTPS.

The web server must serve **only the page folder**, never the repository folder: otherwise `config.toml`,
`secrets/` and `data/` go public. It is handy to put the page into a separate folder that the web server
can read:

```toml
[paths]
out = "/var/www/social-dashboard"
```

```bash
sudo mkdir -p /var/www/social-dashboard && sudo chown "$USER" /var/www/social-dashboard
.venv/bin/python render.py
```

Caddy (it gets the HTTPS certificate itself; before version 2.8 the directive is called `basicauth`):

```
dashboard.example.com {
	root * /var/www/social-dashboard
	basic_auth {
		reader <hash from caddy hash-password>
	}
	header Cache-Control "no-store"
	file_server
}
```

The password hash comes from `caddy hash-password` (it asks for the password). To check and reload:
`caddy validate --config /etc/caddy/Caddyfile`, then `sudo systemctl reload caddy`.

nginx (the certificate, for example, from certbot):

```nginx
server {
    listen 443 ssl;
    server_name dashboard.example.com;
    ssl_certificate     /etc/letsencrypt/live/dashboard.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/dashboard.example.com/privkey.pem;

    root /var/www/social-dashboard;
    index index.html;
    auth_basic "dashboard";
    auth_basic_user_file /etc/nginx/social-dashboard.htpasswd;
    add_header Cache-Control "no-store";

    location / {
        try_files $uri =404;
    }
}
```

The password file: `sudo htpasswd -c /etc/nginx/social-dashboard.htpasswd reader` (the `apache2-utils`
package on Debian and Ubuntu). To check and reload: `sudo nginx -t`, then `sudo systemctl reload nginx`.

Both configurations are examples: they have not been run in this repository, so compare them with the
documentation of your Caddy or nginx version.

## How to tell that everything works

- `.venv/bin/python run.py check`: exit code 0, every job has a fresh "last snapshot" and no "last error".
- `out/health.json`: a row for every job: `status` (`ok` means the snapshot is fresh, `stale` older than
  the threshold, usually 26 h, `missing` no snapshots), `last_error`, `partial` (a part did not arrive, the
  snapshot is usable), `token_days_left` (Threads, Instagram).
- On the page: the "Source health" section ("ok", "stale", "no snapshot") and "Updated … ago" in the
  header. It turns orange if the page has not been updated for more than 2 h: the scheduler is not
  running.
- `data/status.json`: the result of the last run of each job: `last_ok`, `last_error`, `last_error_at`.

If something goes wrong, see the "symptom → cause → what to do" table in
[AGENTS.md](../AGENTS.md#if-something-goes-wrong).

## Updating

```bash
git pull
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python run.py check
.venv/bin/python render.py
```

Look at what changed in `config.example.toml`: new settings do not get into your `config.toml` by
themselves. The snapshots in `data/` stay: their format is the same for every version.

## Moving to another machine

1. Stop the schedule on the old machine. Two machines at once mean one Telegram session in two places, a
   Threads token renewed now by one and now by the other, and two histories that drift apart.
2. On the new one, install (above).
3. Move `config.toml`, the `secrets/` folder and the `data/` folder (or the folders from `[paths]`, if they
   are different). There is no need to move `out/`: the render builds it again. Move `secrets/` as carefully
   as passwords: not by email and not in chats.
4. Fix the absolute paths in `[paths]` and in the `command` of your custom metrics, if there are any.
5. `.venv/bin/python run.py check`, `.venv/bin/python render.py`, then the schedule.

## Data size

Snapshots are only appended; nothing is deleted. The estimate is based on the size of the demo snapshots
(`scripts/demo.py`), not on a year of measurements: about 40 MB a year for all sources together, more for
active accounts.

- Hourly snapshots (Telegram, Instagram, Apify usage, hourly metrics): 1–2 MB a year each.
- Daily snapshots that carry the whole history every time (site, YouTube, daily Instagram, Telegram
  statistics, Threads and Bluesky posts): 3–8 MB a year each. For Telegram, Threads and Bluesky the size
  grows with the number of posts: with several posts a day, up to 40 MB a year. Habr depends on the number
  of publications: about 13 MB a year with 170 publications.

The render reads all snapshots every hour; at these sizes it takes seconds.
