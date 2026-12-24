# Working on Amigadex

Amigadex is a search engine for the Amiga world (Flask + SQLite), deployed on Azure App Service from `main`, live at
https://amigadex.com (`AMIGADEX_PUBLIC_URL`; behind Cloudflare, which challenges robots on searches and filtered lists). Plain HTTP stays open
for Amiga browsers that cannot do today's TLS: never turn on HTTPS Only or force a redirect to HTTPS.

## How changes ship
- Work directly on `main`; every push runs the tests and deploys (`.github/workflows/deploy.yml`), which restarts
  the site and interrupts a running crawl (it resumes by itself).
- Run `python -m pytest -q` and check the exit status before pushing (not through `| tail`).
- Look at every page you add or change in a real browser before shipping (Playwright with
  `/opt/pw-browsers`), light and dark, desktop and phone width.
- The live site has `/api/status` (crawl phases, failing sources, last backup) and `/sources` (crawl results and
  errors) to check a deploy; `/health.atom` lists what is broken.
- Never hold a database transaction across a network request (commit first): the site writes to the same file.

## Never lose what visitors keep
"Your index" (`/my`) holds people's pins, followed topics, muted words and hidden languages. Losing them is a bug.
- Without an account they live in the `amigadex` cookie. Any change to its format must still read every older
  format (today: plain base64 JSON and the compressed `z...` form); never rename or drop a key without migrating it.
- Signed in, they live in the `user_prefs` table **and** in `<store>.user_prefs.json`, written at every change and
  restored at startup (`db.restore_prefs_mirror`). Keep both paths when touching settings code.
- `<store>.backups/` (`db.daily_backup`) keeps every day what people wrote (`KEEP_TABLES` + the settings mirror) and
  once a week the whole database: a new table that holds what visitors or maintainers write goes in `KEEP_TABLES`.
- Moving to another host (`AMIGADEX_PUBLIC_URL`) carries the cookie along (`/move-settings`, signed); never
  redirect a visitor who has the cookie without it.
- Schema changes are additive (`db._migrate`): add columns and tables, never drop or rename what holds user data.
- `user_prefs`, `submissions`, `messages` and `usage` are written by the web process; the crawl copies the working database back to
  the store (`db.sync_back`). Anything that rebuilds or replaces the database must keep those tables.

## Privacy
- Amigadex tracks no one (`/privacy` says so, and a note on the first visit). Usage counts name functions, never
  people: never store an IP, a cookie or account id, a user agent or search text, in `usage` or in logs.

## Addresses strangers choose
- Whatever fetches a submitted or discovered address uses `outbound.session()` (public internet only), never a plain
  `requests.Session()`. Links from feeds are stored only when they are http(s).
- Redirects to a path taken from the request go through `auth.local_path`; forms check `auth.csrf_ok`.

## Sources
- News, forums and releases: `config/sources.toml`. Sites without a feed get a scraper in `amigadex/scrape.py`
  with a saved page in `tests/fixtures/`. Forums show a title and a few words only: readers go to the forum.
- Changing `config/sources.toml` triggers a crawl of the phases that read it right after the deploy.
- Some sites hide everything but their feeds behind a bot check (EAB uses Anubis): never work around it. Read what
  they open (EAB: one RSS feed per forum, `feed_template` + `feed_ids`), or ask the site.
