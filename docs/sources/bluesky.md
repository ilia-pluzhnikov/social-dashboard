# Bluesky

> **Status.** The collector, `run.py one bluesky` and the render have run on live data in this repository, on
> a public account. Not tested: how follower growth builds up over many days in a row, and an account with
> more than 5000 posts and reposts in 13 weeks.

The commands below are for macOS and Linux, from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same.

The simplest source: Bluesky lets anyone read public accounts through its official API without keys and
without a sign-in. It makes a good first source: it tests the whole pipeline (collector →
`data/bluesky.jsonl` → render → page).

## What appears on the page

A "Bluesky" card with the handle `@handle`:

- followers, their growth over 7, 30 and 90 days, "day before" and "last day" (Bluesky is collected once a
  day: these are the difference between the two latest daily snapshots and the same difference a day
  earlier);
- the period block: growth, the number of posts, and the likes, replies and reposts **of the posts published
  in the period**. Bluesky gives no reactions by day, so a like put today on a post from three weeks ago
  counts in the 30- and 90-day windows, not in the last 7 days. Reposts include quotes, as under a post in
  the Bluesky app;
- the 🔥 streak of days with posts and "days without a post";
- the five latest posts with links.

Posts also count towards the shared "Posting activity by week" chart. Replies and reposts of other people's
posts are not own posts: they are nowhere on the page. The posts of your own thread after the first one are
replies too.

**Views:** the public API does not give them, so the card has no "followers | views" switch.

## What you need

Only the full handle: the part of the profile address after `https://bsky.app/profile/`, for example
`name.bsky.social`, or your own domain if you use one as the handle. A leading `@` is fine. No keys, no
sign-in and no file in `secrets/`. The collector needs `requests` from `requirements.txt`.

## Settings in config.toml

```toml
[sources.bluesky]
enabled = true
handle = "you.example.org"
```

There is one job, `bluesky`, in the plan `daily`: once per local day, on the first `run.py auto` after
`[schedule] daily_at` (00:45 by default). The health row turns "stale" when the snapshot is older than 26 h.

## Check

```bash
.venv/bin/python collectors/bluesky.py --handle you.example.org   # one JSON line on stdout, exit 0; writes nothing
.venv/bin/python run.py check                                     # bluesky in the list, nothing "missing"
.venv/bin/python run.py one bluesky                               # the line "… bluesky: ok"
.venv/bin/python render.py                                        # the page in out/
```

Success: `run.py one bluesky` prints `bluesky: ok` and exits with code 0; in `out/health.json` the `bluesky`
row has `"status": "ok"`, `"last_error": null`, `"partial": null`.

## The 90-day window

**Right away, from the first snapshot:** the posts of the last 13 weeks with their likes, replies and
reposts, so the period block is full for 7, 30 and 90 days; posting activity by week; 🔥 and "days without a
post". The 10 latest posts come at any age: after a long pause the page still shows them.

**Builds up from your own snapshots:** follower growth. The API gives only the current number, so growth over
N days appears N days after the first snapshot; until then there is "—" with the hint "follower history
builds up from snapshots, the API does not return it — growth appears in N days". Growth covers exactly the
window: no snapshot on the window's first day gives "no snapshot on {day}", a stale series gives "last
snapshot: {day}".

**Never:** followers by day before you connected, and views.

## Limits and common errors

- **Unknown handle**: `profile: no such account: you.example.org; posts: no such account: you.example.org`.
  Check the handle in the profile address; after a change of handle, write the new one in `config.toml`.
- **A handle without a dot** (`name` instead of `name.bsky.social`): exit 2 and `argument --handle: expected
  the full handle from the profile address bsky.app/profile/HANDLE, like name.bsky.social`.
- **No handle set**: `not set in the config: sources.bluesky.handle`.
- **More than 5000 posts and reposts in 13 weeks** (about 55 a day): the posts are not collected, with the
  error "more than 5000 posts and reposts in 91 days: the list is not collected; raise MAX_PAGES in
  collectors/bluesky.py"; followers are collected as usual.
- `posts: out of time (budget 90 s)`: a slow network or a very active account; the next run repeats it. The
  page takes the posts of an earlier snapshot for up to 48 h.
- `missing field …`: Bluesky changed the format of its answer. The collector does not turn a missing number
  into zero: it reports the error.
- A post's date is the earlier of the date its app wrote and the date Bluesky saw it, as in the Bluesky feed.
- Only the first 80 characters of a post are stored.
