# Amigadex

A website with one search across the Amiga world, live at <https://amigadex.com>. It provides three services:

1. **News index.** Collects news from Amiga sites (amiga-news.de, AmigaWorld.net,
   Generation Amiga, Amiga Future, Obligement, AROS, MorphOS and others) and
   makes it searchable and filterable by platform: AmigaOS 3/68k, AmigaOS 4,
   MorphOS, AROS, classic hardware, emulation.
2. **Open source project index.** Finds Amiga-related repositories on GitHub,
   GitLab and Codeberg, then:
   - makes them searchable by name, description, topics and README;
   - **"Does it exist?"** lets you describe your idea and returns the
     closest existing projects before you start;
   - **"Overlaps"** shows, for a concept you type, the projects around it
     grouped when they look like the same thing; and, without a query, the
     families of projects that look like the same thing, each led by its
     most starred live member, so people can join forces instead of
     duplicating effort. Mirrors, copies and one author's repositories are
     labelled and never make a family.
   News comes in three kinds: news, releases (the upload feeds of Aminet,
   WHDLoad and MorphOS-Storage) and discussions, the forum threads with the
   latest replies. A discussion is one line per thread with the time of the
   last post and a few words at most: Amigadex tells readers where a
   conversation is and sends them to the forum, it never replaces it.
3. **Community web index.** A crawler that finds Amiga websites on its own,
   by following links from forums, news sites and project homepages, then
   makes the text of their pages searchable. Forums, wikis, archives, shops
   and the personal homepages of community members all end up in the same
   search. Sites are ranked by how many other community sites link to them,
   each site page shows who links to it and who it links to, and sites
   that stop answering are marked as gone rather than dropped.

   This is not a directory: nobody submits or curates entries. It is
   complementary to hand-curated directories such as
   [Amiga.directory](https://amiga.directory/), which the site links to.

Anyone can propose a repository, a website or a feed on `/submit`; the next
index refresh checks it (a repository must talk about the Amiga somewhere, a
site is probed like any discovered site, a feed must parse) and the page
shows the outcome and its reason.

It is a single Python app with one SQLite file and no search server to run.

Screenshots with the demo data: [home](docs/home.png), [search](docs/search.png), [does it exist?](docs/check.png),
[overlaps](docs/overlaps.png), [community web](docs/sites.png), [a site](docs/site.png).

## Try it

Python 3.12 (3.11 at least):

```sh
pip install -r requirements.txt
python -m amigadex demo      # fictional sample data, to see the site
python -m amigadex serve     # http://127.0.0.1:8000
```

Tests: `pip install pytest`, then `python -m pytest -q`. They never touch the network.

To help, see [CONTRIBUTING.md](CONTRIBUTING.md); to report a vulnerability, [SECURITY.md](SECURITY.md).

**Running a copy of your own that crawls?** Set `AMIGADEX_PUBLIC_URL` to its address and change `BOT_NAME` in
`amigadex/sites.py` and the user agent in `amigadex/news.py`. Otherwise your crawler introduces itself to site owners
as Amigadex's, and they complain to, or block, the wrong robot.

## Real data

```sh
python -m amigadex check-sources     # which feed URLs answer and parse
python -m amigadex news              # fetch news
export GITHUB_TOKEN=...              # a read-only token; without it GitHub allows 10 searches a minute
python -m amigadex repos             # discover projects (first run takes a while)
python -m amigadex sites             # discover and crawl community websites
export OPENAI_API_KEY=...            # optional: search by meaning (see embeddings.py)
python -m amigadex embed             # vectors for new or changed projects and news
python -m amigadex overlaps          # recompute duplicate detection
python -m amigadex reclassify        # re-run the relevance filter over stored projects, then overlaps
python -m amigadex submissions       # check what visitors proposed on /submit
python -m amigadex update            # all of the above; run it from cron, e.g. every 2 hours
```

The database is `data/amigadex.db`. Set `AMIGADEX_DB` or pass `--db` to
put it elsewhere. SQLite runs in WAL mode, so the site keeps reading while
the crawl writes. A database on a network filesystem (an SMB share, the
`/home` mount of Azure App Service) is only the *store*: the site and the
crawl work on a WAL copy on the local disk, and `AMIGADEX_JOURNAL=delete`
applies to the store alone (WAL needs shared memory such mounts do not
provide). The crawl commits before every network request, so a slow site
never holds the database locked while the site wants to write. Sources live in `config/sources.toml`: add a feed as a
`[[news]]` block, a GitHub search as a line in `queries`.

The feed URLs in `sources.toml` were checked on 2026-09-29. Sites move
their feeds: run `check-sources` when a source stops delivering.

## How it works

| Part | File | Notes |
| --- | --- | --- |
| Storage and search | `amigadex/db.py` | SQLite with FTS5 full-text indexes, BM25 ranking weighted towards names and descriptions |
| News crawler | `amigadex/news.py`, `amigadex/scrape.py` | RSS/Atom via feedparser, HTML stripped, deduplicated by URL, one broken site never stops the run. Sites without a feed (Obligement, MorphOS Team, and the "latest threads" panels of morph.zone, AmigaWorld.net and AROSWorld) get a small page scraper each |
| Project crawler | `amigadex/repos.py` | GitHub search API, split by creation date to get past its 1000-result cap; GitLab and Gitea/Forgejo APIs. READMEs are only downloaded again when a repo was pushed. Forks and non-Amiga hits are dropped: "amiga" is Spanish and Portuguese for "friend", so a bare mention needs an English or computing context, and unambiguous Amiga vocabulary wins in any language. When the rules change (`RELEVANCE_VERSION`), the next crawl re-runs them over the stored projects. Organisations listed in `[repos] trusted_orgs` (AmigaPorts) skip the relevance filter, and their forks are kept when they carry commits of their own over the project they fork: the project page names that project and the other ports of it in the index. |
| Platform and category tags | `amigadex/tagging.py` | Readable regex rules, easy to correct |
| Community web crawler | `amigadex/sites.py` | Seeds from config, news sources and project homepages; follows links to new hosts, keeps those with enough Amiga vocabulary. Reads the site's sitemaps first (robots.txt `Sitemap:` or `/sitemap.xml`, indexes and gzip too), newest pages first, so large forums are covered without walking every link. Honours robots.txt, Crawl-delay and noindex, waits between requests, skips binaries, strips session parameters. An opt-out removes already indexed pages |
| Duplicate detection | `amigadex/similarity.py` | Each project's closest neighbours, by vector when embeddings exist, else by TF-IDF over name, topics, description and README start; each match lists the words the two have most in common. With vectors, neither the crawl nor the site builds the full TF-IDF index (hundreds of MB): a few dozen words per project explain the matches, and BM25 ranks by words. Families are mutual nearest neighbours above the "same thing" threshold, never chained; neighbours are labelled same thing, related, copy, mirror or same author |
| Outgoing requests | `amigadex/outbound.py` | Submitted and discovered addresses only lead to the public internet: a connection to a private address is dropped before anything is sent |
| Submissions | `amigadex/submit.py` | `/submit` stores a URL with a status; `update` fetches a repository from its forge and applies the relevance filter, queues a site as a crawl candidate (probed first), reads a feed and keeps it as a news source in the database. A hidden form field and a per-address hourly limit keep simple bots out |
| Search by meaning | `amigadex/embeddings.py` | One vector per project and news item from the OpenAI embeddings API (`OPENAI_API_KEY`; without it, words only), 256 dimensions as BLOBs in SQLite, dot products over a numpy matrix. Project search fuses BM25 and vectors by reciprocal rank; a news search with no word match falls back to meaning; "Does it exist?" and each project page use vectors first. Unchanged texts are never embedded twice |
| Feeds out | `amigadex/feeds.py` | Atom and RSS 2.0 of news, projects and sites, with the pages' filters |
| Sign-in and admin | `amigadex/auth.py`, `templates/admin.html` | GitHub OAuth without scope, signed session cookie, maintainers from `AMIGADEX_ADMINS`, CSRF-protected admin actions, admin log |
| Website and JSON API | `amigadex/web.py`, `templates/` | Flask, server-rendered, works without JavaScript |
| Deployment | `startup.sh`, `amigadex/scheduler.py`, `infra/`, `.github/workflows/` | gunicorn start, the in-process crawl schedule, Azure web app creation, GitHub Actions test and deploy |

Feeds out: `/news.atom`, `/projects.atom`, `/sites.atom` (and `.rss`), each with the
filters of its page (`q`, `platform`, `source`, `category`, `kind`, `sort=new|recent`); `/feeds` explains them.

JSON API: `/api/news?q=`, `/api/projects?q=&platform=&category=&sort=`, `/api/sites?q=&kind=`, `/api/web?q=`,
`/api/projects/<id>/similar`, `/api/check?description=`.

## Running it in production

- Serve with a WSGI server: `./startup.sh` runs gunicorn with one worker and
  twelve threads (`AMIGADEX_THREADS`, if you change it there: when they are nearly all busy, searches are told to come back); put nginx or Caddy in front.
- Run `python -m amigadex update` from cron or a systemd timer. A run that
  starts while the previous one is still crawling exits at once: the crawl
  holds a lock file in the temp directory, one per database path. Each
  phase (submissions, news, repos, embed, sites, overlaps) records when it
  finished; with the in-process schedule (`AMIGADEX_CRAWL_HOURS`), a run
  that resumes after a restart skips the phases finished within three
  quarters of the interval, so a deploy in the middle of a long crawl
  costs one phase, not the run. The phases that read `config/sources.toml`
  (news, repos, sites) also record which version of the file they used: a
  deploy that changes it is followed by a crawl of those phases within a
  minute, so a new source does not wait for the next full pass. A site
  someone submitted is probed by the very next run, fresh or not.
- A small VPS is enough: tens of thousands of projects and news items fit
  in a SQLite file of a few hundred MB.

## Deploying to Azure App Service

The site runs as a Python web app on a Linux App Service plan, next to other
apps on the same plan. Deployments go through GitHub Actions
(`.github/workflows/deploy.yml`): every push to `main` runs the tests, then
zip-deploys to the web app, where Oryx installs `requirements.txt`. The crawl
runs inside the web app: with `AMIGADEX_CRAWL_HOURS` set, a background
thread starts `python -m amigadex update` in a subprocess at that interval.
App Service WebJobs are not used, because the Linux plan refuses to run them.

One-time setup, from a machine with the Azure CLI logged in:

```sh
sh infra/azure-create.sh                     # amigadex on plan asp-aros-linux in rg-aros
sh infra/azure-create.sh my-app my-rg my-plan
```

It creates the web app with Always On and these settings, then prints what to
put in the GitHub repository (the publish profile as the secret
`AZURE_WEBAPP_PUBLISH_PROFILE`, the app name as the variable
`AZURE_WEBAPP_NAME` if it is not `amigadex`):

| Setting | Value | Why |
| --- | --- | --- |
| `AMIGADEX_DB` | `/home/data/amigadex/amigadex.db` | `/home` is the persistent share; everything else is lost on restart |
| `AMIGADEX_JOURNAL` | `delete` | for the store on the share (SMB, where SQLite's WAL mode does not work); the local working copy is always WAL. The plan stays on one instance |
| | | A database under `/home` is treated as the *store*: the app works on a copy on the local disk, restored from the store when the container starts and written back after each crawl, because SQLite on the SMB share gives "disk I/O error" under load. `AMIGADEX_LOCAL_COPY=0` turns this off |
| `SCM_DO_BUILD_DURING_DEPLOYMENT` | `true` | Oryx builds the virtualenv on deploy |
| `WEBSITES_ENABLE_APP_SERVICE_STORAGE` | `true` | mounts the persistent `/home` share that holds the database |
| `AMIGADEX_CRAWL_HOURS` | `3` | crawl interval of the in-process scheduler; unset or `0` disables it |
| `AMIGADEX_NEWS_MINUTES` | `60` (default) | news, forums and releases are read this often, next to the long crawl and with their own lock; feeds that have not changed answer 304 (ETag / Last-Modified) |
| `AMIGADEX_PUBLIC_URL` | unset | the own domain, once it answers (`https://amigadex.example`): see "Own domain" |
| `GITHUB_TOKEN` | optional | read-only token, 30 searches a minute instead of 10 |
| `OPENAI_API_KEY` | optional | turns on search by meaning; a few cents for the whole index, then only new or changed items. `AMIGADEX_EMBED_MAX_PER_RUN` (6000) caps one crawl |

Errors of the crawl and of the site are kept with their traceback and shown
at the bottom of `/sources`, so nobody needs the container log to see what
broke. The container log has them too.

## Contact

`/contact` (linked from every page's footer) takes a message, a topic, and, if
the visitor wants an answer, a name and an address. Messages land on the admin
page (Messages: answer by mail, mark read, archive, delete); an admin sees a
badge with the number of new ones next to "Admin", and can follow them in a
feed reader through a private Atom feed whose address carries a key derived
from the site's secret. A hidden field drops simple bots, five messages an
hour per sender, and the scrambled address behind that limit is erased after
the hour, as for `/submit`.

## Own domain

The live site is on amigadex.com. To put a copy on a domain of yours:

1. `sh infra/azure-domain.sh amigadex.example` prints the DNS records to create
   at the registrar (an A record and a TXT `asuid` record for a bare domain,
   a CNAME and a TXT for a subdomain). Run it again once DNS answers: it adds
   the domain to the app, creates Azure's free managed certificate and binds
   it (the portal's Custom domains > Add binding does the same).
2. In the GitHub OAuth app, set the callback URL to
   `https://amigadex.example/auth/github/callback`.
3. Set `AMIGADEX_PUBLIC_URL=https://amigadex.example` in the app settings.

From then on, a request on any other host (the azurewebsites.net address,
old links, feed readers, badges in READMEs) is redirected there: 301 for a
plain GET, 308 for a form. A visitor's "Your index" lives in a cookie of the
old host that the new one cannot read, so a visitor who has one is sent
through `/move-settings` with it, signed with the site's secret and valid
ten minutes; the new host adds it to whatever it already has, and nothing is
deleted on the old one. Signed-in visitors sign in again on the new address
and find their settings, which are kept on the server. Feeds, the widget,
badges, OpenSearch and the canonical link of every page use the new address,
and the crawler's user agent names it (`AmigadexBot/0.1 (+https://amigadex.example/bot)`).
`POST /api/run` (the crawl workflow) and static files are not redirected.

Plain HTTP stays open, on purpose: Amiga browsers (IBrowse, AWeb, Voyager,
NetSurf on a 68k) often cannot speak today's TLS. Leave "HTTPS Only" off in
the App Service; a redirect keeps the scheme it came with (http stays http),
and the "Your index" cookie is marked Secure only over HTTPS, so it works over
HTTP too. Signing in with GitHub needs HTTPS.

## Linking to Amigadex, embedding it

`/embed` lists what other sites can use, none of it with a key or a cookie:
a link, a badge (`/badge.svg`, `?style=listed` for a project's README; each
project page gives its Markdown), a search box (a plain form to `/search`),
the browser's search bar (`/opensearch.xml`), a news widget to frame
(`/embed/news?kind=&platform=&source=&q=&n=&theme=`, built live on the page),
the feeds and the JSON API. The widget, the badge, the feeds and `/api/*`
answer with `Access-Control-Allow-Origin: *`; only the widget may be framed
(`frame-ancestors *`), every other page sends `X-Frame-Options: SAMEORIGIN`.
`/api/news` now takes `kind=` and ignores the caller's cookie.

## Index size and capacity

The admin page also shows how big the index is (database, backups, rows,
biggest tables) and two curves: the disk (the whole `/home` share when its
size is known) and the memory a crawl needs (site process + crawl process).
Sizes are measured once a day, after a crawl and when the page is opened
(table `capacity`); the daily backups give the database size of the days
before. A straight line through the last month of measures, extended to the
limit, says roughly when the disk is full or the crawl runs out of memory.
The memory limit is what the machine has free for Amigadex today (the other
apps of the plan share the 1.75 GB of B1); `AMIGADEX_MEMORY_LIMIT_MB` and
`AMIGADEX_DISK_LIMIT_GB` set the limits by hand.

## Usage counts and privacy

The admin page shows how often each function of the site is used: today,
7 and 30 days, by area (search, your index, feeds, API, pages), with uses
per day. It counts functions, never people: one row per day and function
name (`search · sort=newest`, `pin`, `news_feed · fmt=atom`, `search · no
result`), with options kept only when they are one short word. No IP
address, cookie or account id, user agent or search text is stored;
robots and scripts are one number apart. Counts are kept in memory and
written every minute (table `usage`, about a year kept). The access log
of `startup.sh` drops the IP address, the query string and the user agent
too, and the address hash that limits submissions is erased after the
hour. A note in a corner says so on the first visit, until "Got it";
`/privacy` gives the details.

A source that fails two runs in a row (six hours apart) is listed under
"Needs a look" at the top of `/sources` and `/admin`, with since when and the
last error, and so is a crawl that stopped finishing (two scheduled runs
missed). The same list is a feed, `/health.atom`: one entry per breakage,
so a feed reader tells you when a site moved its feed or went down.
`/api/status` has it too (`failing_sources`, `crawl_stalled`, `last_backup`).

Backups, in `<store>.backups/`, after a full crawl: every day the tables
people wrote (settings, submissions, messages, usage counts, feeds added by
hand, maintainers' verdicts and flags) as `amigadex-YYYY-MM-DD.keep.json.gz`,
a few hundred KB, with the settings mirror beside it, kept
`AMIGADEX_BACKUP_DAYS` days (14, `0` turns it off); and once a week the
whole database, compacted (`VACUUM INTO`) and compressed, as
`amigadex-YYYY-MM-DD.db.gz`, the last two kept. News, projects and pages can
be crawled again; what people wrote cannot. To go back to a week: stop the
app, `gunzip` the copy over the store, delete the local working copy
(`/tmp/amigadex/amigadex.db*`) and start it again; settings changed since
come back from the mirror, the rest of a later day from its `.keep.json.gz`.

The B1 plan has one core and 1.75 GB shared with the other apps on it. Keep
`sites_per_run` and `max_pages` in `config/sources.toml` modest, and watch the
crawl output in the container log (`az webapp log tail`, lines starting
with `[scheduler]`) after the first real crawls.

## Your index (/my): a digest of what you follow, account optional

Readers who follow the Amiga world every morning want one page that says
what is new for them. `/my` is that page:

- **Unread**: news, forum threads (one line per thread, back up when it
  gets a reply) and releases that came after the last "Mark all as read",
  grouped by source, titles only, the newest few of each source with a
  "N more" link, so a busy forum never hides a quiet one. "Links per
  source" (a few, 10, 25, 50, 100 or all) turns it into one long list to
  scan in one go; it is kept with the other settings (`per`). Only "Mark all as
  read" moves that line (before the first one: a week before the first
  visit). The 24 h, 7 days and 30 days views are plain time windows that
  ignore it; they mark the unread items with a dot.
- **Pins**: news sources, forums, release feeds, platforms, community sites
  and projects. The digest shows what comes from a pinned source *or* is
  about a pinned platform; releases only from pinned release feeds. With
  nothing pinned, it shows every source, which makes a useful first page.
- **Followed topics**: up to 15 searches ("PiStorm", "MUI"...). Each shows
  the news, threads, releases and projects that match it in the view
  shown (unread, or the time window). A search results page has a "Follow" button too.
- **Muted words**: up to 30 words or phrases; news, threads and releases
  that contain one are hidden everywhere the visitor reads news (home, news
  page, digest), and the news page says how many it hid, with a link to
  show them. "emul" also mutes "emulator".
- **Add a source by hand**: what is already indexed is pinned on the spot;
  what is not goes through the same queue as `/submit`, is indexed for
  everyone at the next refresh, and the page says where it stands.
- **An Atom feed** of the same digest, muted words included in its URL.

Without an account, all of it lives in one cookie on the browser
(`amigadex`, compressed JSON in base64url, one year, at most 3.8 KB; past
that the page asks to sign in). Signed in with GitHub, the settings are also
saved with the account (table `user_prefs`): every browser where the
visitor signs in shows the same page, the cookie of a browser joins the
account's settings at sign-in, and `/account` can delete them. A write from
the site is copied back to the store about 30 seconds later, so it survives
a restart even when no crawl writes back in between.

## Starting a crawl from outside the site

`GET /api/status` says, as JSON, whether a crawl is running, when each phase
last finished and when the next scheduled refresh is due.

`POST /api/run/<command>` (news, submissions, repos, embed, sites, overlaps,
update) starts a crawl command, like the buttons of the admin page. It
accepts only a GitHub Actions OIDC token (`Authorization: Bearer ...`,
audience `amigadex`) issued to the workflow `.github/workflows/crawl.yml` of
the repository named by `AMIGADEX_TRIGGER_REPO` (default `jonx/amigadex`),
on `main`. The site checks GitHub's signature and those claims
(`amigadex/oidc.py`), so no secret is shared or stored: whoever may run that
workflow may start a crawl. The run is noted in the admin log; a request
while a crawl runs gets a 409. Until that workflow file exists in the
repository, the endpoint refuses everything.

## Signing in and maintaining the site

"Sign in with GitHub" works like on the aros-pkg portal: the OAuth app asks
for no scope, Amigadex reads the account's login and number from the public
profile, keeps no token, and stores the login in a signed cookie for 30
days. The logins in `AMIGADEX_ADMINS` are the maintainers. Signed in as
one, you get:

- `/admin`: the index in numbers, "run now" buttons for every crawl step
  (they start in the background and never overlap a running crawl), the
  pending submissions with "check now" and "decline", the last runs, the
  last errors, and the admin log;
- on a project page, "not an Amiga project: remove" (it stays out until
  its next push); on a site page, set its kind, crawl it again, or block it
  and drop its pages; on the news pages, delete an item; on `/submit`,
  check or decline a pending submission.

Every action is written to the admin log with who did it. Forms carry a
CSRF token bound to the session.

Any GitHub account can sign in. A signed-in visitor who owns a GitHub
repository in the index is its maintainer on Amigadex: their account page
lists their projects, and on each project page they can say of every
neighbour that it is the same thing (shown as confirmed), built on theirs,
or not the same (the pair then disappears from the site for everyone), and
flag the project as looking for contributors or happy to merge. Ownership
is the GitHub login, which the OAuth sign-in vouches for; organisations and
the other forges are not covered yet.

One-time setup: on GitHub, Settings > Developer settings > OAuth Apps >
New OAuth App, with the site as homepage and
`https://<site>/auth/github/callback` as the authorization callback URL.
Then these settings on the web app (Azure portal > Configuration, or
`az webapp config appsettings set`):

| Setting | Value |
| --- | --- |
| `GITHUB_OAUTH_CLIENT_ID` | the OAuth app's client ID |
| `GITHUB_OAUTH_CLIENT_SECRET` | its client secret |
| `AMIGADEX_ADMINS` | the maintainers' GitHub logins, comma-separated |
| `AMIGADEX_SECRET_KEY` | optional; signs the cookies. Without it a key is generated once and kept in the database |

The aros-pkg portal's names work too, so its three settings can be copied
as they are: `Portal__GitHub__ClientId`, `Portal__GitHub__ClientSecret`,
`Portal__Admins`. The same OAuth app serves both sites once
`https://<site>/auth/github/callback` is added to its callback URLs.

Without the two OAuth settings the sign-in link does not show and the
admin routes answer 403.

## Crawling etiquette

The crawler identifies itself as `AmigadexBot` and links to `/bot`, which
explains how to opt out. Many community sites run on small hosting plans:
keep `delay` at 2 seconds or more and `max_pages` modest, and raise the
page budget only for large forums that are fine with it. Asking the big
forum admins before the first crawl is good manners and avoids being
blocked.

## Next steps

- AROS news (aros.sourceforge.io) publishes no feed and refuses the crawler's
  requests: scrape its news page from a host it accepts, or pick the news out
  of the community web crawl.
- Use the community web crawl to find news on sites without a feed.
- OS4Depot uploads among the releases: it has no feed.
- Translate news so German, French, Czech and Polish sites become searchable
  in English.

## License

[MIT](LICENSE). The news, project descriptions and page extracts the site indexes belong to their authors.
