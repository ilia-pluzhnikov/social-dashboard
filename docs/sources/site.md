# Site: Google Analytics 4

> **Status.** Collection comes from the author's working personal dashboard, but in this repository it has
> not been run on a live GA4 property. **New and not tested live:** the 90-day window (windows in two
> requests, the previous 90 days, `first_day`, the first day with data). The steps in Google's consoles are
> described from memory and documentation, not checked in a browser.

The commands below are for macOS and Linux, from the repository root. On Windows, write `.venv\Scripts\python.exe` instead of `.venv/bin/python`; the rest of the command stays the same.

## What appears on the page

The "Site" section (not a platform card: it does not count towards "total audience" or posting activity):

- tiles for the chosen window: visitors (unique over the window), new visitors, sessions, engagement (the
  share of engaged sessions), page views and your events, each with the change vs the same previous window;
- a chart of visitors and sessions by day;
- "Traffic sources": 7 sources (source / medium) with their share of sessions;
- "Top pages": 7 pages with views and visitors.

The host in the section header and the links to pages come from the `url` setting.

## What you need

- A GA4 property with your site.
- A Google Cloud project with the **Google Analytics Data API** enabled (not the Admin API and not the old
  Reporting API v4).
- A Google service account with a JSON key and the **Viewer** role in the GA4 property.

Nothing to pay: a daily run uses a small share of the free Data API quota. `google-auth` and `cryptography`
are not needed: the collector signs the key's JWT with the standard library.

## Keys step by step

Menu names **may have changed**.

1. https://console.cloud.google.com: create a project or pick an existing one.
2. APIs & Services → Library → "Google Analytics Data API" → Enable.
3. IAM & Admin → Service Accounts → Create service account. Any name; project roles are not needed: skip
   that step.
4. Open the service account → Keys → Add key → Create new key → JSON. Save the downloaded file as
   `secrets/ga4.json` without changing anything in it. In a Google Workspace organization, key creation may
   be forbidden by the `iam.disableServiceAccountKeyCreation` policy; a project of a personal Gmail account
   usually does not have it.
5. https://analytics.google.com → Admin → (property column) Property access management → "+" → Add users.
   Enter the service account's `client_email` (`…@….iam.gserviceaccount.com`) and give it the Viewer role.
6. The property number: Admin → Property details (Property settings) → **PROPERTY ID**, digits only.
   It is **not** the Measurement ID like `G-XXXX` of a data stream, a common mistake. The same page shows
   the property's reporting time zone.

## Key file

`secrets/ga4.json` is the service account JSON key as Google downloaded it. The collector reads the fields
`type` (must be `service_account`), `client_email`, `private_key`, `private_key_id`, `token_uri`, skips the
rest and never rewrites the file. Do not open it in a chat with an agent: it holds the private key.

## Settings in config.toml

```toml
[sources.site]
enabled = true
property = "123456789"                # required: the Property ID, digits only
url = "https://example.com"           # label and links on the page; https:// may be left out
# events = ["sign_up"]                # GA4 events to count separately (up to 10)
# event_labels = { sign_up = "sign-ups" }   # labels of these events on the page
# timezone = "Europe/Berlin"          # the GA4 property's reporting time zone: when set, the page warns
#                                     # if GA4 counts days in another time zone
```

- `events` goes to the collector; `url`, `event_labels` and `timezone` are used only by the page.
- An event name is as in GA4, case-sensitive: a letter, then letters, digits or `_`, up to 40 characters.
  A typo in the name gives a tile with zero, not an error.
- A site on `http://` gets a host in the header, but no links: the page opens only https.
- **Local day and property time zone.** Set `utc_offset_hours` to the GA4 property's reporting time zone:
  otherwise GA4 days and dashboard days are shifted against each other. This cannot be checked
  automatically, only through `timezone`.

There is one job, `ga4`, in the plan `site`: once per local day after `[schedule] site_at` (12:45 by
default). It has its own plan because the collector takes data through yesterday, and GA4 finishes
processing yesterday at about noon: at 00:45 yesterday evening is not in GA4 yet, and the window totals
would come out too low. The price: until `site_at` the section shows data through the day before yesterday.
If the machine was off, `run.py auto` catches up the missed run on its first start: today's after `site_at`,
and if the machine did not run yesterday after `site_at`, also in the morning, for yesterday's run (GA4 may
still be processing yesterday in that snapshot; after `site_at` collection runs once more). `auto` retries a
failed `ga4` job in the next runs of the same day, up to 3 runs.

## Check

```bash
.venv/bin/python run.py check      # site: ga4 with nothing "missing"
.venv/bin/python run.py one ga4    # "ga4: ok"
.venv/bin/python render.py
```

History by day deeper than 95 days, once: `.venv/bin/python run.py one ga4 --days 400` (400 at most; in the
snapshot, days before the tag was installed are zeros, on the page they are a gap in the line: the section
cuts the series at the first day of data). Regular runs take 95 days, a later snapshot overrides an earlier
one.

Without the runner: `.venv/bin/python collectors/ga4.py --creds secrets/ga4.json --property 123456789 --utc-offset 3`
prints one JSON line.

## The 90-day window

**Right away, from the first snapshot** (GA4 gives history, nothing builds up): totals over 90 days and the
previous 90 with the change, sources and pages over 90 days, the daily line over 90 days, if the property is
already 90 days old.

**Appears by itself:** for a property younger than the window (GA4 data starts after the window's first
day), the totals, sources and pages of that window are "—": under the tiles is the hint "GA4 data starts
{day}, the window is longer", below it the note "no totals, sources and pages for 30 and 90 days: GA4 data
starts {day}, the windows are longer". The numbers appear when the property is 7, 30 or 90 days old. The
change vs the previous 90 days appears when the property is 180 days old (vs the previous 30, at 60; vs the
previous 7, at 14); until then the note says "no change for N days: GA4 data starts {day}, the previous
window is incomplete". If a part comes from the previous snapshot (at most 48 h old), it is checked against
its own window, and the note names only that part: "no pages for 30 days: …, the window is longer".

**Never:** comparison with a period when the GA4 tag was not there yet: the total of a window started before
the tag would cover a shorter span, the previous window would be too low and the change inflated. There the
page shows "—" and a note from which day GA4 has data. Nothing is filled in. If GA4 returned not a single
row over 210 days (the tag was just installed or there were no visitors at all), there is no first day of
data and no check: windows and the series are as in the snapshot, zeros.

## Limits and common errors

- `creds: FileNotFoundError`: the file is missing.
- `creds: missing fields: client_email, private_key, private_key_id, token_uri` (or `creds: missing field
  …`): the file is not a service account key, for example an OAuth client JSON (`{"installed": …}`).
  Download the key by steps 3–4.
- `creds: field type: not service_account`: the key fields are there, but `type` is different: this is not
  a service account key either.
- `creds: field private_key: not an RSA key in PEM`: the file was damaged when copied.
- `ga4.py: error: argument --property: the GA4 property number (Property ID) — digits only, e.g. 123456789`:
  `property` holds `G-…` or `properties/…`.
- `token: HTTP 400: invalid_grant`: the key was revoked or deleted, or the computer's clock is wrong (the
  key signature is limited in time).
- HTTP 403 with Google's text "User does not have sufficient permissions for this property": the service
  account is not added to the property, or the property number is wrong.
- HTTP 403 with the text "Google Analytics Data API has not been used in project…": the API is not enabled
  (step 2).
- The hosts `localhost` and `127.0.0.1` are excluded from every report (the tag also fires during
  development of the site). Other development addresses (a local network address, previews) are not
  excluded, and there is no setting for that.
- GA4 thresholding and sampling are not marked on the page.
- `?query` and `#fragment` are dropped from page addresses.

## Not tested live

- Every request to GA4 in this repository: the answer formats are checked against fixtures in the format of
  earlier live answers.
- The limit of four date ranges per request, the quotas and the 180-day depth: from Google's documentation.
- That a young GA4 property has no rows for days before the tag was installed (from the documentation): the
  section relies on it through `first_day`, by which it cuts the windows and the series.
- Non-Latin domains in `url` are parsed with the standard IDNA 2003 codec; some newer domains may not parse,
  and then the section has no host and no links.
