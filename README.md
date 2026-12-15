# social-dashboard

One page that shows how your social media and your website grow over 7, 30 and 90 days: followers, views,
posts and site traffic. Collection runs on your own machine once an hour, and the data stays in your
folder. The project has no server. Requests go only to these places: the platforms' own APIs; Apify, if
LinkedIn is on (its scrapers get the profile address and your Apify token, see
[linkedin.md](docs/sources/linkedin.md)); the addresses you set in your custom metrics.

> **Status.** The collection logic comes from the author's working personal dashboard. In this repository
> Bluesky, Habr, Instagram, YouTube, the site (Google Analytics 4) and the custom metric have collected
> live data; for Instagram, YouTube and the site that includes the 90-day window. Not tested live yet:
> Telegram, LinkedIn, Threads (except posts with their metrics), and both new sign-ins, YouTube
> (`scripts/youtube_login.py`) and Telegram. Each source's document says what exactly is untested.

## What the page shows

- **Summary:** total audience (the followers of all platforms added up) with its growth over the period,
  and posting activity by week.
- **A card for each platform:** followers and their growth, "yesterday" and "today" (for platforms that
  are collected once a day, "day before" and "last day": the difference between the two latest daily
  snapshots), a line over the chosen period, a "followers | views" switch, a period block (views,
  reactions, publications: each platform has its own) and a streak of days with posts.
- **Site** (Google Analytics 4): visitors, sessions, engagement, page views, your own events, traffic
  sources and top pages.
- **Charts:** followers day by day across platforms, Threads views by week, Telegram "joined and left",
  Instagram reach by day, posting activity by week.
- **Latest posts** of each platform, with links.
- **Source health:** when the last snapshot was taken, errors, how long the tokens have left.
- **What else you can connect:** the sources that are off or not finished, how hard each one is, what it
  costs, and a phrase to send to your coding agent.

The period switches between 7, 30 and 90 days. Where a platform has no data for the whole period (its
history starts later than the window, or a day inside the window has no snapshot), the page shows "—"
with a note: the day the history starts, or the day without a snapshot. Nothing is filled in by guesswork.

## Sources

| Source | What it shows | What you need | Cost | Status |
|---|---|---|---|---|
| [Bluesky](docs/sources/bluesky.md) | followers, posts with likes, replies and reposts | your handle | free | new; tested live in this repository |
| [Habr](docs/sources/habr.md), a Russian-language tech publishing platform | followers, karma, publications, views and comments per day (they build up from the day you connect it) | the login | free | tested live in this repository |
| [Telegram](docs/sources/telegram.md) | subscribers, posts; for an admin with statistics: views, forwards, joined and left, new subscribers by source | keys from my.telegram.org, a sign-in with your account | free | from the author's dashboard; the local sign-in is new; not tested live here |
| [Threads](docs/sources/threads.md) | followers, views by day, reactions, link clicks, posts | a Meta app, a Threads token | free | from the author's dashboard; post collection and token renewal are new; posts with their metrics are tested live here, the rest is not |
| [Instagram](docs/sources/instagram.md) | followers, reach by day, views, interactions, publications, stories | a professional account linked to a Facebook Page, a Meta app, a token | free | tested live in this repository |
| [YouTube](docs/sources/youtube.md) | subscribers, views and minutes watched by day, subscribers gained − lost from Analytics, videos | a Google Cloud project, a sign-in in the browser | free | from the author's dashboard; collection is tested live here; the sign-in is new and not tested live |
| [LinkedIn](docs/sources/linkedin.md) | followers or connections, posts with reactions and comments | an Apify account and its token | about $0.72 a month | experimental: a third-party scraper whose format may break; not tested live here |
| [Site: Google Analytics 4](docs/sources/site.md) | visitors, sessions, engagement, events, traffic sources, pages | a Google service account with access to the GA4 property | free | tested live in this repository |
| [Custom metric](docs/metrics.md) | one number from any service of yours | an address that returns JSON, or a command of your own | depends on the service | new; tested on a local server and a public API |

## Quick start: the demo

You need Python 3.11 or newer. The demo works with no network and no keys, on invented data:

```bash
git clone https://github.com/ilia-pluzhnikov/social-dashboard.git
cd social-dashboard
python3 scripts/demo.py                                        # Windows: py -3 scripts/demo.py
python3 -m http.server -d demo/out 8765 --bind 127.0.0.1       # Windows: py -3 -m http.server …
```

Open http://127.0.0.1:8765/. The page opens only through an HTTP server: double-clicking the file will
not work. `scripts/demo.py --language ru` builds the same page in Russian.

## Connect your own sources

**With a coding agent.** Open the folder in Claude Code, Codex or another coding agent and give it
[AGENTS.md](AGENTS.md): "read AGENTS.md and set up the dashboard". The file is a step-by-step guide for the
agent: the environment, the questions to ask you, the keys one source at a time, the schedule, the checks.
You put the keys into files yourself: there is no need to send them in the chat.

**By hand.** [docs/setup.md](docs/setup.md): installing, the config, the schedule on Windows, macOS and
Linux, serving the page, updating and moving to another machine. The keys of each source are described in
[docs/sources/](docs/sources/).

## Custom metric

One number from any service of yours, without code: newsletter subscribers, chat members, repository
stars, revenue. A `[[metrics]]` table in `config.toml` holds an address that returns JSON and the path to
the number in it, or a command of your own that prints the number. Each metric is its own card with growth
over 7, 30 and 90 days, which builds up from the first snapshot. Details: [docs/metrics.md](docs/metrics.md).

## Privacy

- Everything runs on your machine. The project has no server and no telemetry: requests go only to the
  places listed at the top of this page.
- Keys and tokens live in `secrets/`, one file per source. `.gitignore` covers `secrets/`, `config.toml`,
  `data/`, `out/` and `demo/` at the repository root. Anywhere else it covers only a few key-file patterns
  (`*.session`, `*.login.json`, `client_secret*.json`), so keep every key file in `secrets/`.
- The page loads nothing from outside: no fonts, no CDN, no trackers. Text from posts is shown only as
  text, and links only as https.
- The page holds your personal statistics. Do not publish it without a password: for access from the
  internet, use a password over HTTPS ([docs/setup.md](docs/setup.md#where-to-view-the-page)).

## Language

The page is in English by default. For another language, set it at the top of `config.toml`:

```toml
language = "ru"
```

The page texts, numbers and dates follow the language (Russian: `17 081`, `14.12`). Error messages, logs,
`run.py` output and the documents stay in English in every language, so that you can search for them and
paste them. A title you set yourself in `title` is shown as is. Russian is the one language that comes
with the project; there is a short Russian README: [README.ru.md](README.ru.md).

### Add a language

A language is one file, `locales/<code>.json`, where `<code>` is a language code such as `de` or
`pt-BR`. Copy `locales/ru.json` and change it:

```json
{"language": "de", "name": "Deutsch",
 "strings": {"no snapshot on {day}": "kein Snapshot am {day}"},
 "plurals": {"{n} day": ["{n} Tag", "{n} Tage"]}}
```

- The keys are the English texts of the code and stay as they are; translate only the values. Keep every
  `{placeholder}` of the key in its translation.
- A plural has as many forms as the language's rule in `PLURAL_RULES` of `socialdash/i18n.py`. A language
  without a rule there uses the English one: two forms, for 1 and for everything else. Numbers and dates
  follow `FORMATS` in the same file, English by default. A language that needs its own rule or format
  gets an entry in both `socialdash/i18n.py` and `web/app.js`.
- A text you leave out is shown in English, so a partial file already works.
- Set `language = "<code>"` in `config.toml` and run `render.py`. A broken file does not take the page
  down: the page stays in English and `render.py` prints the reason (`i18n: …; the page stays in
  English`).

## What it deliberately does not do

The dashboard only shows data. There are deliberately no:

- goals or forecasts. One setting looks like a goal: the optional Threads `posts_per_week_target`, your
  number of posts per week. It is drawn as a dashed "target" line on the "Posts per week" and "Posting
  activity by week" charts; the number is drawn as is, and nothing is computed or rated from it. Without
  it, there is no line;
- recommendations;
- a feed of other people's posts;
- several accounts on one platform;
- alerts.

## Questions and problems

Open an [issue](https://github.com/ilia-pluzhnikov/social-dashboard/issues): what you were connecting, your system, and the error
text from `run.py check` or "Source health". Do not attach files from `secrets/`, tokens or session files,
and look through a screenshot of your page before posting it: it shows your statistics.

## For developers

How it works: [docs/architecture.md](docs/architecture.md); adding a source:
[docs/new-source.md](docs/new-source.md). Tests: `python -m pytest -q -W error -p no:cacheprovider tests`
(dependencies in `requirements-dev.txt`); the secret scanner: `python scripts/secret_scan.py`.

## License

MIT, see [LICENSE](LICENSE). Author: Ilia Pluzhnikov.
