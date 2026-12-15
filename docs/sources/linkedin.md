# LinkedIn (via Apify): paid, experimental

> **Status.** The collector comes from a dashboard that has been running in production, but in this
> repository it has not run on a live token. **New and not tested live:** the 90-day window (accumulated
> posts, window hints).
> **Known issue, not fixed:** shortly before the collector moved here, its posts snapshots started
> arriving with the partial failure "missing fields: engagement.likes, engagement.comments"; the scraper
> has probably changed its response format. Your post reactions and comments may be "unknown" from the start.

The commands below are for macOS and Linux, run from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same.

**The source is paid.** Every scraper run charges the Apify account. Do not enable it, and do not run
`run.py one linkedin` / `linkedin-posts`, without the account owner's consent.

## Why Apify

LinkedIn does have an official API for a personal profile: `memberFollowersCount` (followers) and
`memberCreatorPostAnalytics` (post analytics), with the scopes `r_member_profileAnalytics` and
`r_member_postAnalytics`. But it is part of the Community Management API, and LinkedIn grants that API
only to registered legal organizations with a commercial use case
([Community Management App Review](https://learn.microsoft.com/en-us/linkedin/marketing/community-management-app-review)).
A person without a registered company cannot get access. So third-party scrapers on Apify
(`harvestapi~linkedin-profile-scraper` and `harvestapi~linkedin-profile-posts`) read the numbers. Their
response format may change without notice, so the card always carries a note about that.

## What it costs

At the prices when the collector was written (from a trial run; the scraper may get pricier):

| Job | Plan | Price per run | Per month |
|---|---|---|---|
| `linkedin`: profile | `daily` | about $0.004 | about $0.12 |
| `linkedin-posts`: the 10 latest posts | `daily` | about $0.02 | about $0.60 |
| `apify`: how much is spent | `hourly` | free (one request to the account) | $0 |

About $0.72 a month in total. At that time Apify's free plan gave $5 a month: plenty, unless the
account is spent on something else. Apify's billing cycle is not a calendar month: the page shows the
reset date.

The spend cap per run is the `max_usd` setting ($0.10 by default, at most $5). The collector refuses a
cap below the expected run price, before any request.

## What appears on the page

The "LinkedIn" card with the caption `in/<slug>`:

- followers and their growth over 7, 30 and 90 days; if the scrape returns no followers, connections
  with a note (LinkedIn then stays out of the "Total audience");
- the period: growth, the number of posts, reactions, comments;
- the latest posts (your own text up to 80 characters, reactions, comments; no links).

The scrape returns no views or impressions, so the card has no "views" switch. LinkedIn posts count in
"Posting activity by week". A separate "Apify limit" section shows the amount spent, the share of the
limit, the reset date and a warning from 80% of the limit.

## What you need

- An account on apify.com (the free plan is enough) and its API token.
- Your profile address, like `https://www.linkedin.com/in/<slug>/`.

## Keys step by step

Where the token sits in the Apify console is described from memory; **the menu names may have changed**.

1. Sign up at apify.com.
2. Console → Settings → API & Integrations (may be called Integrations) → Personal API tokens → copy the
   token.
3. Paste it into the key file in your editor.

## Key file

`secrets/apify.json`, one file for the jobs `linkedin`, `linkedin-posts` and `apify`:

```json
{"api_token": "<Apify token, starts with apify_api_>"}
```

The token goes only in the `Authorization: Bearer` header and never reaches the logs.

## Settings in config.toml

```toml
[sources.linkedin]
enabled = true
profile_url = "https://www.linkedin.com/in/example-person/"   # required
# max_usd = 0.10                 # optional: Apify spend cap per run, $
# handle = "in/example-person"   # optional: the card caption; by default it comes from profile_url
```

The "Apify limit" section appears only while LinkedIn is enabled; Apify has no table of its own.
An address like `/in/ACoAA…` (not human-readable) works, but then the filter for other authors' posts
turns off, and health shows an entry about it.

## Check

First the free token check:

```bash
.venv/bin/python run.py check        # linkedin, linkedin-posts, apify with nothing "missing"
.venv/bin/python run.py one apify    # free: "apify: ok", data/apify.jsonl holds the amount spent and the limit
```

Then, **with the account owner's consent** (about $0.02 for both):

```bash
.venv/bin/python run.py one linkedin
.venv/bin/python run.py one linkedin-posts
.venv/bin/python render.py
```

Success means `ok` lines, and in `out/health.json` `linkedin-posts` has `"partial": null`.

**Seeding the post history** (one-off, optional, also paid):

```bash
.venv/bin/python run.py one linkedin-posts --max-posts 40                    # about $0.08, within the $0.10 cap
.venv/bin/python run.py one linkedin-posts --max-posts 100 --max-usd 0.25    # about $0.20: needs a higher cap
```

## The 90-day window

**At once**, if the first posts snapshot reaches 90 days back (the feed has fewer than 10 posts, or the
10 latest span more than 90 days), or after a seed: the number of posts, reactions and comments over 90
days. If a seed returned fewer posts than requested, that is the whole feed, and every window is exact.

**Builds up:** follower growth over 90 days, after 90 days of daily snapshots; without a seed, posts
over 90 days, in about 90 days. Until then the window shows "—" with a hint like "history starts 12 Oct,
the window is longer". Missed daily snapshots leave a hole: the post count of such a window has the hint
"at least: the post history has gaps".

Growth covers exactly 7, 30 or 90 days. If there is no profile snapshot on the window's first day, there
is no growth, and the hint is "no snapshot on 12 Oct"; if the series is stale (neither today's nor
yesterday's snapshot), it is "last snapshot: 9 Oct". Until today's snapshot arrives, the windows end
yesterday, and "history starts" counts from yesterday.

**Never:** followers before the first snapshot, posts older than the deepest snapshot or seed, views and
impressions.

## Limits and common errors

- `not set in the config: sources.linkedin.profile_url`: no profile address (the `apify` job still
  works).
- `missing in the secrets folder: apify.json`.
- `linkedin.py: error: --max-usd 0.1 is below the expected run price (~$0.2): Apify would cut the snapshot
  short; raise the cap`: raise `max_usd` or pass `--max-usd`.
- HTTP 402: the Apify account ran out of money. There is no snapshot, the health row turns "stale" after
  26 h, and the "Apify limit" section shows the usage.
- HTTP 408: the scraper did not finish within 300 s.
- The partial failure "missing fields: engagement.likes, engagement.comments": see "Status" above.
- Reposts do not count; only your own post text goes into the snapshot, up to 80 characters.

## Not tested live

- How Apify behaves at the `max_usd` cap: whether it stops the run with an error or returns a partial
  response.
- The scraper prices ($0.004 per profile, $0.002 per post) come from a trial run; if they have gone up,
  the default cap may cut the posts snapshot short.
- Whether the scrapers work on a new free account without a rental.
- Whether `--max-posts 40` returns exactly the 40 latest posts, newest first.
- Authorization with the `Authorization: Bearer` header in this repository on a live token.
