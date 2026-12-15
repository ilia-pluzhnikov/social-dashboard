# Threads

> **Status.** Collecting followers, views and reactions comes from the author's working personal
> dashboard, but in this repository it has not been run with a live token. The new post collector
> (`collectors/threads_posts.py`) has run live: the list of posts over 13 weeks and the metrics of the latest
> ones. **New and not tested live:** automatic token renewal and the 90-day window (the views series over 182
> days in pieces of 90 days, sums over 90 days). These are covered only by tests with invented answers based on Meta's
> documentation.

The commands below are for macOS and Linux, from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same. The `curl` commands in steps 6 and 7 have their own Windows variant.

## What appears on the page

A "Threads" card:

- followers and their growth over 7, 30 and 90 days;
- the "views" mode (the default): views over the window, the change vs the same previous window and a
  line by day;
- the period block: growth, views, reactions (likes, replies, reposts, quotes), link clicks;
- the 🔥 streak of days with posts and "days without a post";
- the latest posts with views, interactions and "per 1,000 views".

Under "Platform charts": "Threads: views by week" and "Posts per week" over 13 weeks; Threads posts count
towards "Posting activity by week". Views are the `views` metric of the Threads API: Meta calls it
"profile views", but these are views of all your posts.

## What you need

- A Threads account.
- A Meta developer account (developers.facebook.com) and your own app with the "Access the Threads API"
  use case.
- The app permissions `threads_basic` and `threads_manage_insights`.

Without `threads_manage_insights` the `threads` job fails entirely, and `threads-posts` collects posts
without metrics (an `insights` entry in health).

## Keys step by step

The steps follow Meta's documentation at the time of writing; **menu names and addresses may have
changed**. Enter the app secret and the tokens in your own terminal and your own editor, not in a chat
with an agent.

1. developers.facebook.com → Apps → create an app with the "Access the Threads API" use case. The app has
   a separate **Threads app ID** and **Threads app secret**: you need these, not the Facebook ones.
2. In the use case settings, add the permissions `threads_basic` and `threads_manage_insights`.
3. App roles → Roles → Add People → Threads Tester → your Threads account. Accept the invitation in
   Threads: Settings → Account → Website permissions → Invites (the menu follows your Threads language).
   A tester gets the permissions without Meta's app review; the app can stay in development mode.
4. In the use case settings, add a redirect URI: any https page of yours. You will copy the code from the
   browser's address bar later.
5. Open in the browser (with your values):

   ```
   https://threads.net/oauth/authorize?client_id=<THREADS_APP_ID>&redirect_uri=<REDIRECT_URI>&scope=threads_basic,threads_manage_insights&response_type=code
   ```

   Allow access and copy the `code=` value from the redirect address, without the trailing `#_`. The code
   lives an hour and works once.
6. The short-lived token, in your own terminal. Replace each `<…>` entirely, angle brackets included; keep
   the quotes.

   macOS, Linux (and Git Bash on Windows):

   ```bash
   curl -X POST https://graph.threads.net/oauth/access_token \
     -F "client_id=<THREADS_APP_ID>" -F "client_secret=<THREADS_APP_SECRET>" \
     -F "grant_type=authorization_code" -F "redirect_uri=<REDIRECT_URI>" -F "code=<CODE>"
   ```

   Windows, PowerShell or cmd: one line and `curl.exe`. The `\` line break does not work there, and
   `curl` in Windows PowerShell is a different command (Invoke-WebRequest):

   ```powershell
   curl.exe -X POST https://graph.threads.net/oauth/access_token -F "client_id=<THREADS_APP_ID>" -F "client_secret=<THREADS_APP_SECRET>" -F "grant_type=authorization_code" -F "redirect_uri=<REDIRECT_URI>" -F "code=<CODE>"
   ```

   The answer holds `access_token` (lives an hour) and `user_id`. `user_id` is a big number: save it
   exactly, preferably as a string.
7. The long-lived token (60 days):

   macOS, Linux (and Git Bash on Windows):

   ```bash
   curl "https://graph.threads.net/access_token?grant_type=th_exchange_token&client_secret=<THREADS_APP_SECRET>&access_token=<SHORT_TOKEN>"
   ```

   Windows, PowerShell or cmd:

   ```powershell
   curl.exe "https://graph.threads.net/access_token?grant_type=th_exchange_token&client_secret=<THREADS_APP_SECRET>&access_token=<SHORT_TOKEN>"
   ```

   The answer holds `access_token` and `expires_in` (about 5,184,000 seconds).
8. The current time in seconds for `obtained_at`: `python -c "import time; print(int(time.time()))"`.

`curl` commands with the secret and the tokens stay in the shell history; clean it once you have the keys:
in bash and zsh, the files `~/.bash_history` and `~/.zsh_history`; in PowerShell, the file that
`(Get-PSReadLineOption).HistorySavePath` prints. Do not paste the address from step 7 into the browser's
address bar: the app secret would stay in the browser history.

You can also look up `user_id` with `GET https://graph.threads.net/v1.0/me?fields=id,username` and the
header `Authorization: Bearer <token>`.

## Key file

`secrets/threads.json`, one for both jobs (the values are made up):

```json
{
  "access_token": "<long-lived token from step 7>",
  "user_id": "1234567890123456",
  "obtained_at": 1765800000,
  "expires_in": 5184000
}
```

- `obtained_at` (seconds since 1970 or an ISO time) and `expires_in` are optional. Without them the token
  expiry is unknown, and the very first daily run renews the token. A token can be renewed once it is
  older than a day: if it is younger, the renewal fails that day (a `token` entry in health) and succeeds
  the next.
- The app secret does not go into the file: the dashboard does not need it.
- The user the scheduler runs as needs write access to the keys folder: on renewal the collector writes a
  new file next to the old one (a tmp file) and replaces the old one with it entirely, keeping the other
  fields. Without write access, health shows the partial failure `token` "renewed token not saved to the
  key file (needs write access to the keys folder): <error type>", and "token: N days" shows the expiry of
  the token left in the file.

**Renewal.** Once a day `threads_insights.py` renews the token if fewer than 30 days are left or the expiry
is unknown, and writes the new token to the same file. As long as the dashboard runs at least once in 60
days, the token never expires. The time left shows in health on the row "Threads — followers and
reactions": "token: N days", on the last day "token expires today", after that "token expired". If the
machine was off for longer than 60 days, repeat steps 5–8.

To check the file format without printing the values:

```bash
.venv/bin/python -c "import json,sys; print(sorted(json.load(open(sys.argv[1], 'rb'))))" secrets/threads.json
```

## Settings in config.toml

```toml
[sources.threads]
enabled = true
# posts_per_week_target = 10    # optional: a target line on the "Posts per week" and posting activity charts
# handle = "example_user"       # optional: the name on the card until the collector learns it itself
```

Jobs (both on the `daily` plan, once per local day after `daily_at`):

| Key | Collector | What |
|---|---|---|
| `threads` | `collectors/threads_insights.py` | followers, views by day, reactions and clicks over the windows, the name, token renewal |
| `threads-posts` | `collectors/threads_posts.py` | own posts of 91 days, metrics of the 10 latest posts and of the others not older than 30 days |

## Check

```bash
.venv/bin/python run.py check              # threads and threads-posts without "missing"
.venv/bin/python run.py one threads        # "threads: ok"
.venv/bin/python run.py one threads-posts  # "threads-posts: ok"
.venv/bin/python render.py
```

Success: both commands print `ok`, and in `out/health.json` the `threads` and `threads-posts` rows have
`"status": "ok"` and `"partial": null`, and `threads` has `token_days_left`.

## The 90-day window

**At once:** reactions and clicks over 90 days; views over 90 days and the change vs the previous 90 (the
collector takes the series over 182 days in three requests of at most 90 days each); a views line of 90
points; 13 weeks of views and posts on the charts (the first posts snapshot covers 91 days).

Views over a window and over a week on the chart appear only when the daily series has every day. If a
piece of the series did not arrive or the series has holes (older collector snapshots), the window shows
"—" with the hint "no data for {day} and N more days" (if the series does not reach the start of the
window: "the daily series does not reach the start of the window yet"), and the week on the chart is a
gap. The current week needs the days from Monday to yesterday; it is still in progress, and its bar on the
chart is pale.

**Builds up:** follower growth. The API returns only the current follower count, without history, so
growth over 7, 30 and 90 days appears 7, 30 and 90 days after the first snapshot; until then "—" with the
hint "follower history builds up from snapshots, the API does not return it — growth appears in N days".
A window that lacks only today's snapshot (before the daily run) says "… growth appears after today's
snapshot". Growth covers exactly the window: no snapshot on the window's first day gives the hint "no
snapshot on {day}"; a stale series (no snapshot for today or yesterday) gives "last snapshot: {day}".

**Never:** followers before you connected; metrics of posts that were already older than 30 days at the
first snapshot, except the 10 latest (the window totals do not depend on them: they come from the account's insights).

## Limits and common errors

- `key file …: no access_token` / `no user_id` / `FileNotFoundError`: the file is missing or has the wrong
  format; `UnicodeDecodeError`: the file is not saved in Unicode (ANSI), save it as UTF-8 (the collector
  reads UTF-8 with and without BOM and UTF-16).
- A `token` entry in health: the renewal failed; the run goes on with the old token. If the token has
  already expired, repeat steps 5–8.
- Insights API requests do not accept times before 13 Apr 2024: the series has no earlier days.
- Meta's days are Pacific days. A day's views value covers a Pacific day, and the day key is the local date
  that holds most of that day: with `utc_offset_hours` from +4.5 up, the date after the Pacific one; with
  smaller offsets, the same date. Two days never get one date, also when Pacific time switches to summer
  time.
- Meta's documentation marks the post views metric as in development: it may come empty.

## Not tested live

- Token renewal (`refresh_access_token`) and writing the new token to the file.
- Paging `/me/threads` by the `after` cursor: if the API returns no cursor, the collector reads only the
  first 100 posts.
- The Threads Insights API documentation names no limit for `since..until`; the collector asks for at most
  90 days per request (as in Graph API Insights) and takes the 182-day series in pieces. That the pieces
  arrive whole and that the reaction and click sums cover 90 days has not been tested live. A day's views
  in the snapshot are all days from all successful requests (windows and series pieces), each day with the
  largest value received.
- That the permissions last 90 days and a renewal extends them only for public profiles: a private profile
  may have to repeat steps 5–8 every 90 days.
