# YouTube

> **Status.** Collection comes from the author's working personal dashboard, but in this repository it has
> not been run with live keys. **New and not tested live:** the sign-in `scripts/youtube_login.py` and the
> 90-day window (a 186-day Analytics report, paging uploads 97 days back). The sign-in is covered only by
> tests with a fake Google and a local server on 127.0.0.1.

The commands below are for macOS and Linux, from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same.

## What appears on the page

A "YouTube" card with the channel handle `@name`:

- subscribers and their change over 7, 30 and 90 days (it builds up from your own snapshots, see below);
- the "views" mode (the default): views over the window, the change against the same previous window and
  a line by day;
- the period block: "subscribers gained − lost (Analytics)", how many subscribed minus how many
  unsubscribed according to YouTube Analytics, with the hint "data through {day}"; views, minutes watched.
  This is not the subscriber change on top of the card: that one comes from your snapshots of the counter
  up to today, while Analytics runs to its last day with data, so two "last 7 days" figures may differ;
- views over 7 days, 🔥 and "days without a post";
- the latest public videos with views.

YouTube Analytics lags 2–3 days, so the windows end on the last day with data, and the card says "data
through {day}". Videos count towards "Posting activity by week".

## What you need

- The Google account that owns the channel (or the channel's brand account).
- A Google Cloud Console project with **YouTube Data API v3** and **YouTube Analytics API** enabled.
- An OAuth client of the **Desktop app** type.
- A browser on the same machine where you run the sign-in: Google sends the browser back to `127.0.0.1`.
  On a server without a browser, sign in on your laptop and copy the resulting `secrets/youtube.json` to
  the server.

Read-only scopes: `youtube.readonly` and `yt-analytics.readonly`. The Data API quota use is about 3 units
per run (up to 9 when uploads are paged) out of 10,000 a day by default; nothing to pay.

## Keys step by step

Menu names are as in Google's interface at the time the collector moved here; **they may have changed**
and have not been checked live.

1. https://console.cloud.google.com: create a project (any name).
2. APIs & Services → Library: enable "YouTube Data API v3" and "YouTube Analytics API". Without the second
   there are no daily views, minutes or gained − lost: health shows the partial failure `analytics` with
   HTTP 403.
3. Google Auth Platform (formerly OAuth consent screen) → Get started: app name, support e-mail,
   Audience: External, contact e-mail.
4. While the app is in Testing: Audience → Test users → add your Google address. Otherwise sign-in ends
   with `access_denied`.
5. Clients → Create client → Application type "Desktop app" → Create → Download JSON. Put the file into
   `secrets/` (for example, `secrets/client_secret.json`): the folder is in `.gitignore`, and `.gitignore`
   also covers `client_secret*.json` files in any other folder. A "Web application" client will not do: the
   sign-in script says it needs a "Desktop app" one. The script reads the file even if an editor re-saved
   it with a BOM or as UTF-16.
6. **Important:** Audience → Publish app → status In production. According to Google's documentation, an
   app in Testing gets a refresh token that lives 7 days: collection fails with `invalid_grant` after a
   week. For personal use Google's verification is not needed: sign-in shows the screen "Google hasn't
   verified this app" → Advanced → Go to … (unsafe).

## Sign-in (once)

```bash
.venv/bin/python scripts/youtube_login.py --client secrets/client_secret.json
```

(on Windows: `.venv\Scripts\python.exe scripts\youtube_login.py --client secrets\client_secret.json`).

The script prints a link and opens the browser. Choose the account that owns the channel, tick **both**
access boxes, and close the tab on the "Done" page. The terminal shows "Done: keys written to
…/secrets/youtube.json" and the check command, "Check: .venv/bin/python collectors/youtube.py --creds
"<file>"" (on Windows, `.venv\Scripts\python.exe`).

- `--no-browser`: only print the link (open it on this same computer).
- `--out PATH`: where to write the keys; by default `secrets/youtube.json` in the repository root. If
  `[paths]` in the config names another secrets folder, pass `--out <secrets folder>/youtube.json`.
- The script needs only Python 3.11+, no third-party libraries.
- Signing in again overwrites the file: that is how a revoked or expired token is replaced.

## Key file

`secrets/youtube.json` is written by the sign-in script; it is not edited by hand. The format (the values
are made up):

```json
{"refresh_token": "<refresh token>", "client_id": "<client id>.apps.googleusercontent.com",
 "client_secret": "<client secret>", "token_uri": "https://oauth2.googleapis.com/token"}
```

The collector does not need the client JSON (`client_secret.json`) after sign-in; keep it in `secrets/` or
delete it.

## Settings in config.toml

```toml
[sources.youtube]
enabled = true
# handle = "@example_channel"   # optional: the name on the card if YouTube did not return it
```

There is one job, `youtube`, plan `daily`.

## Check

```bash
.venv/bin/python run.py check          # youtube without "missing"
.venv/bin/python run.py one youtube    # "youtube: ok"
.venv/bin/python render.py
```

Success means `youtube: ok` and `"partial": null` on the `youtube` row of `out/health.json`. The channel
title on the card is yours: so the right account was chosen at sign-in.

## The 90-day window

**At once, from the first daily snapshot** (Analytics returns 186 days in one report): gained − lost from
Analytics, views and minutes over 90 days; the "views" mode over 90 days, the change against the previous
90 days and the daily line; videos of 97 days (up to 200 uploads) for posting activity.

**Builds up:** the subscriber change over a window and the subscriber line: the Data API gives only the
current count, so the change over 7, 30 and 90 days appears 7, 30 and 90 days after the first snapshot
(until then "—" and the note "subscriber change over 90 days is unknown (history starts {day})"). The
change over a window is the difference of two of your snapshots exactly 7, 30 or 90 days apart. If there
is no snapshot on the window's first day (collection failed that day) or the series is stale (no snapshot
today or yesterday), the top shows "—", and the card's notes give the reason: "subscriber change over 7
days is unknown (no snapshot on {day})" or "subscriber change over 7, 30 and 90 days is unknown (last
snapshot: {day})".

**Never:** subscribers before the first snapshot; the series is not rebuilt backwards from Analytics
growth: the public counter is rounded and does not match it. If Analytics lags more than 6 days, there is
no comparison with the previous 90 days ("nothing to compare with the previous 90 days: …").

## Limits and common errors

- `missing in the secrets folder: youtube.json`: the sign-in was not done, or the file is in another
  folder.
- `token: refresh HTTP 400: invalid_grant (the token was revoked or has expired — sign in again:
  .venv/bin/python scripts/youtube_login.py --client …)` (on Windows, `.venv\Scripts\python.exe`): the app
  is in Testing (a 7-day token), access was revoked in the Google account, or the password was changed.
  Switch the app to In production and sign in again.
- `channel: the account has no channel`: the account chosen at sign-in has no channel.
- The partial failure `analytics` with HTTP 403: YouTube Analytics API is not enabled or access to
  Analytics was not granted: the page shows subscribers and videos, but no daily views.
- Sign-in errors: `Google returned error access_denied` (add yourself to Test users); `you need the JSON
  of a "Desktop app" client`; `not all access was granted, missing: … — sign in again` (tick both boxes);
  `the browser did not come back within 300 s — run the sign-in again`.
- Posts show only public videos: private, scheduled and unlisted ones are dropped.
- Analytics report dates are as YouTube gives them, not by `utc_offset_hours`.
- The Data API rounds the subscriber count (above 1,000, to three significant digits): the line of a big
  channel goes in steps.

## Not tested live

- The whole sign-in: the return to `127.0.0.1`, PKCE, getting a `refresh_token`, the refusal when the
  Analytics box is unticked.
- The token lifetime in Testing and In production: from Google's documentation.
- The 186-day Analytics report in one response; whether it has zero rows for days without views (if not,
  the change against the previous window of a quiet channel will be "—").
- A hidden subscriber count: probably a daily partial failure `channel`.
- Machines where a policy or an antivirus does not let a program listen on `127.0.0.1`: sign-in will not
  work there.
