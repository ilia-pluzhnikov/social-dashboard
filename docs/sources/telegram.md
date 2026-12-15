# Telegram

> **Status.** Collecting subscribers and channel statistics comes from the author's working personal
> dashboard, but in this repository it has not been run with live keys and a session. **New and not
> tested live:** the local sign-in `collectors/tg_login.py`, the snapshot without statistics for channels
> where they are unavailable (`can_view_stats = false`), and the 90-day window (posts of 91 days, graphs
> stitched from earlier snapshots). All of it is covered only by tests with a fake Telethon client.

The commands below are for macOS and Linux, from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same.

## What appears on the page

A "Telegram" card with the `@channel` handle:

- subscribers, their growth over 7, 30 and 90 days, "yesterday" and "today": growth over your local
  yesterday and today (by default the card shows subscribers);
- the "views" mode: channel views over the window and a line by day;
- the period block: growth, channel views, forwards, the number of posts, the best post;
- post reach (the average Telegram computes itself) and the note "new subscribers by source";
- the 🔥 streak of days with posts and "days without a post";
- the latest posts with links `https://t.me/<channel>/<id>`, views, forwards and reactions.

Under "Platform charts": "Telegram: joined and left" by day; posts count towards "Posting activity by week".

Views, forwards, "joined and left", "new subscribers by source" and post reach come from the channel's
statistics. Telegram gives them only to an admin with access to statistics, and not to every channel (the
channel size threshold is unknown). Without them you still get subscribers, posts, 🔥 and "days without a
post".

## What you need

- A public channel: it has a name, `t.me/name`. Private channels without a public name and invite links
  `t.me/+…` are not supported.
- Your Telegram account; for statistics, a channel admin with access to them. The collector works as your
  account, not as a bot: that is the only way Telegram gives statistics.
- The app keys `api_id` and `api_hash` from my.telegram.org.
- `telethon==1.44.0` from `requirements.txt`: the collector calls Telethon internals, so the version is
  pinned.

## Keys step by step

Menu names may have changed.

1. Open https://my.telegram.org and sign in with your phone number; the code arrives in Telegram.
2. "API development tools" → create an app: any title and short name, any platform.
3. Copy **App api_id** (a number) and **App api_hash** (a string) into the key file (below). In our
   experience, one phone number can have one app: if it already exists, take its keys.

## Key file

`secrets/telegram.json` (the values are made up):

```json
{"api_id": 1234567, "api_hash": "<api_hash from my.telegram.org>"}
```

`api_id` is a number; a string of digits in quotes is accepted too.

The second file, `secrets/telegram.session`, is created by the sign-in; you never write it by hand.

## Sign-in (once)

Best done in your own terminal, from the repository folder:

```bash
.venv/bin/python collectors/tg_login.py --creds secrets/telegram.json --session secrets/telegram
```

(on Windows: `.venv\Scripts\python.exe collectors\tg_login.py --creds secrets\telegram.json --session secrets\telegram`).

The script asks for your number in international format (`+<country code><number>`), the code from
Telegram and your cloud password if you have one (password input is hidden). At the end: "signed in as
@username; session: secrets/telegram.session". If the session already exists: "the session is already
authorized; no sign-in needed".

**Step-by-step sign-in**, for an agent without an interactive terminal. The number and the code then go
through the agent's command line, so do it only with the person's consent:

```bash
.venv/bin/python collectors/tg_login.py --creds secrets/telegram.json --session secrets/telegram send-code --phone +10000000000
.venv/bin/python collectors/tg_login.py --creds secrets/telegram.json --session secrets/telegram sign-in --phone +10000000000 --code 12345
```

Exit code 2 after `sign-in` means "cloud password needed". The person enters the password themselves, as
the first line of stdin (macOS, Linux, Git Bash):

```bash
read -rs P && printf '%s\n' "$P" | .venv/bin/python collectors/tg_login.py --creds secrets/telegram.json --session secrets/telegram sign-in --password-stdin; unset P
```

Between the steps the state is kept in `secrets/telegram.login.json`; the file is removed after sign-in.

**What the session file is.** `secrets/telegram.session` gives the same access to the account as the app
on your phone: reading chats and writing on your behalf. Never send it to anyone, never put it in git,
never use it on two machines at once. Telegram lists the session under "Settings → Devices"; if you end it
there, the collector reports "the Telegram session is not authorized; sign in with .venv/bin/python
collectors/tg_login.py --creds … --session …" (on Windows `.venv\Scripts\python.exe`), and you need to sign
in again. On Linux and macOS the file is created with mode 0600.

## Settings in config.toml

```toml
[sources.telegram]
enabled = true
channel = "example_channel"     # the public name; "@name" or "https://t.me/name" work too
```

Jobs:

| Key | Plan | What |
|---|---|---|
| `telegram` | `hourly` | subscribers now (`count` mode) |
| `telegram-stats` | `daily` | statistics graphs, post reach, posts of 91 days (`stats` mode) |

## Check

```bash
.venv/bin/python run.py check                 # telegram and telegram-stats without "missing"
.venv/bin/python run.py one telegram          # "telegram: ok"
.venv/bin/python run.py one telegram-stats    # "telegram-stats: ok"
.venv/bin/python render.py
```

Run the collector through `run.py one`, not directly: `run.py` takes the same lock as the scheduled runs,
so two processes never open the session at once.

Success means both lines say `ok`. If `"partial"` of `telegram-stats` in `out/health.json` holds `stats`,
statistics are unavailable to this account or channel (see below); the rest works.

## The 90-day window

**At once** (if statistics are available and Telegram returns graphs about 92 days deep; Telegram chooses
the depth, the request cannot set it): growth over 90 days from the subscriber graph, the subscriber line,
the "views" mode over 90 days, channel views and forwards, "joined and left" over 90 days, "new subscribers
by source". Posts of 91 days show at once, even without statistics.

**Builds up:** comparing views with the previous 90 days needs 180 days, and Telegram returns about 91, so
it appears after roughly 3 months of daily snapshots: each snapshot extends the graph into the past with
days from earlier ones. The note "comparison with the previous N days appears around {day}: it needs 2N
days of views, K so far" counts only days in a row up to the end of the windows: days before a gap in the
graph do not count. For a young channel with a short graph, the windows the graph does not reach show "—"
with a note saying which day the graph starts.

Channel views and forwards over a window appear only when the graph has every day of the window. If the
machine was not collecting for longer than Telegram keeps (about 92 days), the stitched graph keeps a gap;
a window that touches it shows "—" and the hint "no data for {day} and N more days, the window fills up on
{day}"; forwards do not repeat the same hint.

Subscriber growth covers exactly the window: it ends today (yesterday while there is no point for today)
and starts exactly one window earlier. No point on the window's first day: the hint "no snapshot on {day}".
The subscriber series is stale (no point for today or yesterday): the hint "last snapshot: {day}", and then
there is no note "no growth over … yet: subscriber history starts …". While there is no point for today,
the short history note counts up to yesterday.

**Never**, if statistics are unavailable: views, forwards, "joined and left", "new subscribers by source",
post reach. Subscriber growth then builds up only from your own hourly snapshots: growth over 90 days
appears after 90 days.

## Limits and common errors

- `missing in the secrets folder: telegram.json, telegram.session`: no keys, or the sign-in was not done.
- `creds: the key file needs "api_id" (a number) and "api_hash" (a string) from my.telegram.org`.
- `the Telegram session is not authorized; sign in with …`: the session was ended under "Devices"; sign
  in again.
- `the session file is in use by another process (database is locked); try again when it finishes`: two
  processes opened the session at once. Do not run `tg_login.py` or `collectors/telegram.py` directly
  while `run.py` is running. Do not use this session file in other programs: sign them in to a separate
  session with another `--session`.
- The partial failure `stats`: "statistics unavailable (can_view_stats = false): needs an admin with stats
  access, and not every channel gets them". The snapshot is written, and the page shows what it can.
- `stats: <ErrorName>` and no snapshot: statistics are listed as available, but Telegram refused (for
  example, `ChatAdminRequiredError`).
- Telethon waits out a FloodWait of up to 5 s itself; a longer one goes into the error with "(wait N s)".
- `telethon is not installed: run Python from .venv; to install it there: …`: the collector was started by a
  Python other than the one in `.venv`. The command at the end of the message installs the dependencies
  into `.venv`; in the scheduler, use the Python from `.venv`.
- `creds: cannot read the key file: UnicodeDecodeError`: `telegram.json` is not saved in Unicode (ANSI):
  save it as UTF-8. The collector reads UTF-8 with and without BOM and UTF-16.

## Not tested live

- The whole network path: sign-in, cloud password, `GetFullChannel`, `GetBroadcastStats`, loading async
  graphs, statistics from another data center, reading posts.
- Whether Telegram gives the subscriber count to an account that is not a channel admin.
- The `can_view_stats = false` branch on a real channel.
- The real depth of the graphs (about 92 days is the author's experience; Telegram's documentation does not
  name it).
- Telethon on Windows (the Proactor event loop, console input, Ctrl+C during input): tests only.
- Mode 0600 of the session files is tested only on POSIX.
