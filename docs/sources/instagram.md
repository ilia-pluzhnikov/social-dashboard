# Instagram

> **Status.** Collection has run on a live account, the 90-day window included (sums of three 30-day
> requests, 90 days of daily reach from the first run). The steps to get the token come from Meta's
> documentation and were not repeated for this repository.

The commands below are for macOS and Linux, from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same. The `curl` command in step 4 has its own Windows version.

## What appears on the page

An "Instagram" card:

- followers and their growth over 7, 30 and 90 days;
- the "reach" mode (the default): reach over the window and a daily reach line. Reach is labelled "organic +
  paid": as Meta describes it, it includes ad impressions. The API gives no daily views, so the "views" mode
  here is reach;
- the period block: growth, views, interactions, the number of stories;
- reach over 7 days, 🔥 and "days without a post";
- the latest posts with likes and comments;
- the note "token: N days left" 21 days before the token expires and "token expired" after that. The
  expiry is the earlier of the two Meta gives for a token: `expires_at` (the token itself: about 60 days
  for a long-lived user token; for a page token Meta gives 0, meaning it never expires) and
  `data_access_expires_at` (data access, about 90 days since the last sign-in). If a date has passed and the
  data still comes, the page skips that date: in our live check Instagram went on returning data more than
  a week after `data_access_expires_at`. Health counts the expiry the same way.

Under "Platform charts": "Instagram: reach (organic + paid)" by day; posts and stories (dashed) count
towards "Posting activity by week".

## What you need

- A **professional Instagram account** (Business or Creator) **linked to a Facebook page**. A personal
  account gives no statistics through this API.
- A Facebook user with access to that page.
- Your own Meta app (developers.facebook.com) where you are an admin or developer. In development mode it
  works for accounts with a role in the app without Meta's review: that covers "I look at my own
  statistics".
- A **Facebook** token (it starts with `EAA`) with the permissions `instagram_basic`,
  `instagram_manage_insights`, `pages_show_list`, `pages_read_engagement`; if the page is in Business
  Manager, also `business_management`. The collector calls `graph.facebook.com` ("Instagram API with
  Facebook Login"). It does not support "Instagram API with Instagram Login" tokens (`IGAA…`,
  `graph.instagram.com`): without a Facebook page this source cannot be connected.

## Keys step by step

The steps follow Meta's documentation at the time the collector moved here; **menu names may have
changed**. Paste the token into the file in your own editor, not into a chat with an agent.

1. developers.facebook.com → create an app of the Business type.
2. Graph API Explorer → choose your app → User Token with the permissions listed above → Generate
   Access Token.
3. In the same place, run the request `me/accounts?fields=name,instagram_business_account{id,username}`.
   `instagram_business_account.id` is the `ig_user_id` (a number, usually starting with 1784).
4. A short-lived token lives for hours. Extend it to a long-lived one in the Access Token Debugger
   (developers.facebook.com/tools/debug/accesstoken): paste the token → Debug → Extend Access Token.
   No app secret is needed there: this is the main path. A long-lived user token lives about 60 days:
   the page warns you by its expiry (`expires_at`), 21 days before the end.

   The fallback path is an exchange with the app secret (App Secret). Run it yourself in your own
   terminal, not through an agent and not in the browser's address bar: an address with the secret would
   stay in the browser history and go out with its sync. Replace each `<…>` with your value entirely, keep
   the quotes.

   macOS, Linux (and Git Bash on Windows):

   ```bash
   curl "https://graph.facebook.com/oauth/access_token?grant_type=fb_exchange_token&client_id=<APP_ID>&client_secret=<APP_SECRET>&fb_exchange_token=<SHORT_TOKEN>"
   ```

   Windows, PowerShell or cmd (`curl` in Windows PowerShell is a different command):

   ```powershell
   curl.exe "https://graph.facebook.com/oauth/access_token?grant_type=fb_exchange_token&client_id=<APP_ID>&client_secret=<APP_SECRET>&fb_exchange_token=<SHORT_TOKEN>"
   ```

   The answer holds `access_token`. The command with the secret stays in the shell history; clean it once
   you have the token: in bash and zsh, the files `~/.bash_history` and `~/.zsh_history`; in PowerShell,
   the file that `(Get-PSReadLineOption).HistorySavePath` prints.
5. Optional: a page token. If you run `me/accounts?fields=name,access_token` in Graph API Explorer with
   the long-lived user token, the page gets its own `access_token`. According to Meta's documentation it
   does not expire (its `expires_at` is 0), but it still has a data access expiry
   (`data_access_expires_at`), about 90 days since the last sign-in; the warning then follows that one.

**When the expiry gets close.** There is no automatic renewal. Get a new token (steps 2 and 4) and replace
`access_token` in the key file; `ig_user_id` stays the same.

## Key file

`secrets/instagram.json` (the values are made up):

```json
{"access_token": "<Facebook token, starts with EAA>", "ig_user_id": "17841400000000000"}
```

`ig_user_id` is digits only, as a string or a number; the collector rejects an account name.

To check the file format without printing the values:

```bash
.venv/bin/python -c "import json,sys; print(sorted(json.load(open(sys.argv[1], 'rb'))))" secrets/instagram.json
```

## Settings in config.toml

```toml
[sources.instagram]
enabled = true
# handle = "example_user"    # optional: the name on the card until the collector learns it itself
```

Jobs:

| Key | Plan | What |
|---|---|---|
| `instagram` | `hourly` | followers, the number of posts, the name (`profile` mode) |
| `instagram-daily` | `daily` | daily reach, window totals, follows and unfollows over 30 days, the last 50 posts, active stories, the token expiry (`daily` mode) |

## Check

```bash
.venv/bin/python run.py check                  # instagram and instagram-daily without "missing"
.venv/bin/python run.py one instagram          # "instagram: ok"
.venv/bin/python run.py one instagram-daily    # "instagram-daily: ok"
.venv/bin/python render.py
```

Success means both lines say `ok`; in `out/health.json`, `instagram-daily` has `token_days_left` and
`"partial": null`. All the collector's flags: `.venv/bin/python collectors/instagram.py --help`.

## The 90-day window

**At once, from the first daily snapshot:** 90 days of daily reach (Meta keeps 90) for the chart and the
card's line; views and interactions over 90 days, the sum of three 30-day requests.

**Builds up:**

- follower growth comes from your own hourly snapshots and covers exactly the window: over 7, 30 and 90
  days it appears after 7, 30 and 90 days. While there is no own growth over 30 days, it comes from
  Instagram's follows and unfollows (labelled "according to Instagram"). Where there is no growth, the
  hint names the reason: "history starts {day}, the N-day window fills up on {day}" (the series is younger
  than the window; the windows end today, or yesterday while there is no snapshot for today), "no snapshot
  on {day}" (no snapshot on the window's first day) or "last snapshot: {day}" (the series is stale). For
  the 90-day window it is preceded by "Instagram reports follows for the last 30 days only; ";
- stories over a window come from your own snapshots (a story lives one day and cannot be fetched later).
  While the first snapshot with stories is younger than the window, the window shows "—" with the hint
  "counted since {day}, the window is longer; the N-day window fills up on {day}": a figure for a shorter
  period under the window's label would mislead.

**Never:** reach over 90 days and its change: reach counts unique accounts, Meta gives it for at most 30
days, and pieces do not add up (the page shows "—" with the reason); comparison with the previous 90 days:
Meta keeps only 90 days.

## Limits and common errors

- `key file …: missing fields: access_token, ig_user_id`: the file has the wrong format.
- `key file …: ig_user_id must be the numeric account id in the Graph API, not a username`.
- A request error where Meta's text says the token expired: get a new token (above).
- "Not enough viewers" in a stories partial failure: Meta gives no reach for stories with few viewers; the
  list of stories is kept.
- Only stories active at the time of the daily run are collected: a missed run loses that day's stories.
- A snapshot holds the last 50 posts, so the 🔥 streak cannot reach further back than they do. If there
  are exactly 50 posts, the list counts as cut: in "Posting activity by week" the week of the oldest of them
  and earlier weeks show "—", not 0 (there could have been more posts).
- Meta days are Pacific. A daily reach value covers a Pacific day, and its key is the local date holding
  most of that day: with `utc_offset_hours` from +4.5, the date after the Pacific one; with smaller
  offsets, the same date. Two days never get one date, including when Pacific time switches to summer
  time.
- The Graph API version is pinned (`v26.0` in `collectors/instagram.py`). When Meta retires it, requests
  start failing, and the version has to be raised in the code.
- `requests is not installed: run Python from .venv; to install it there: …`: the collector was started by
  a Python other than the one in `.venv`. The command at the end of the message installs the dependencies
  into `.venv`; in the scheduler, use the Python from `.venv`.
- `key file …: cannot be read (UnicodeDecodeError)`: the key file is not saved in Unicode (ANSI): save it
  as UTF-8. The collector reads UTF-8 with and without BOM and UTF-16.

## Not tested live

- The set of permissions follows Meta's documentation, not a real run.
- The page token (step 5) and its expiry: from Meta's documentation only.
- Whether `debug_token` accepts every kind of token (the live run had one that never expires). If not, the
  `token` part gets a partial failure, the token expiry does not show on the page, and the token expires
  without a warning.
- `follows_and_unfollows` on small accounts: according to Meta's documentation the metric may be
  unavailable below 100 followers, and then there is no fallback growth over 30 days.
- How Meta rounds day boundaries. The latest day of reach keeps growing for about a day.
- Meta's changelog says the `profile_views` metric was removed from time series. The live run still got it as
  a total; if Meta starts rejecting a request with it, the 7- and 30-day totals will not be collected.
