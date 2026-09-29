# Amigadex

A website with one search across the Amiga world. It provides three services:

1. **News index.** Collects news from Amiga sites (amiga-news.de, AmigaWorld.net,
   Generation Amiga, Amiga Future, Obligement, AROS, MorphOS and others) and
   makes it searchable and filterable by platform: AmigaOS 3/68k, AmigaOS 4,
   MorphOS, AROS, classic hardware, emulation.
2. **Open source project index.** Finds Amiga-related repositories on GitHub,
   GitLab and Codeberg, then:
   - makes them searchable by name, description, topics and README;
   - **"Does it exist?"** lets you describe your idea and returns the
     closest existing projects before you start;
   - **"Overlaps"** groups projects that look like they do the same work,
     with the most starred active one first, so people can join forces
     instead of duplicating effort.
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

It is a single Python app with one SQLite file and no search server to run.

Screenshots with the demo data: [home](docs/home.png), [search](docs/search.png), [does it exist?](docs/check.png),
[overlaps](docs/overlaps.png), [community web](docs/sites.png), [a site](docs/site.png).

## Try it

```sh
pip install -r requirements.txt
python -m amigadex demo      # fictional sample data, to see the site
python -m amigadex serve     # http://127.0.0.1:8000
```

## Real data

```sh
python -m amigadex check-sources     # which feed URLs answer and parse
python -m amigadex news              # fetch news
export GITHUB_TOKEN=...              # a read-only token; without it GitHub allows 10 searches a minute
python -m amigadex repos             # discover projects (first run takes a while)
python -m amigadex sites             # discover and crawl community websites
python -m amigadex overlaps          # recompute duplicate detection
python -m amigadex update            # all four; run it from cron, e.g. every 2 hours
```

The database is `data/amigadex.db`. Set `AMIGADEX_DB` or pass `--db` to
put it elsewhere. SQLite runs in WAL mode; on a network filesystem (an SMB
share, the `/home` mount of Azure App Service) set `AMIGADEX_JOURNAL=delete`
and run a single instance, because WAL needs shared memory that such mounts
do not provide. Sources live in `config/sources.toml`: add a feed as a
`[[news]]` block, a GitHub search as a line in `queries`.

The feed URLs in `sources.toml` were checked on 2026-09-29. Sites move
their feeds: run `check-sources` when a source stops delivering.

## How it works

| Part | File | Notes |
| --- | --- | --- |
| Storage and search | `amigadex/db.py` | SQLite with FTS5 full-text indexes, BM25 ranking weighted towards names and descriptions |
| News crawler | `amigadex/news.py` | RSS/Atom via feedparser, HTML stripped, deduplicated by URL, one broken site never stops the run |
| Project crawler | `amigadex/repos.py` | GitHub search API, split by creation date to get past its 1000-result cap; GitLab and Gitea/Forgejo APIs. READMEs are only downloaded again when a repo was pushed. Forks and non-Amiga hits are dropped |
| Platform and category tags | `amigadex/tagging.py` | Readable regex rules, easy to correct |
| Community web crawler | `amigadex/sites.py` | Seeds from config, news sources and project homepages; follows links to new hosts, keeps those with enough Amiga vocabulary. Honours robots.txt, Crawl-delay and noindex, waits between requests, skips binaries, strips session parameters. An opt-out removes already indexed pages |
| Duplicate detection | `amigadex/similarity.py` | TF-IDF over name, topics, description and README start, cosine similarity through an inverted index. Each match lists the words that caused it |
| Website and JSON API | `amigadex/web.py`, `templates/` | Flask, server-rendered, works without JavaScript |

JSON API: `/api/news?q=`, `/api/projects?q=&platform=&category=&sort=`, `/api/sites?q=&kind=`, `/api/web?q=`,
`/api/projects/<id>/similar`, `/api/check?description=`.

## Running it in production

- Serve with a WSGI server: `gunicorn -w 2 'amigadex.web:create_app()'`
  behind nginx or Caddy.
- Run `python -m amigadex update` from cron or a systemd timer.
- A small VPS is enough: tens of thousands of projects and news items fit
  in a SQLite file of a few hundred MB.

## Crawling etiquette

The crawler identifies itself as `AmigadexBot` and links to `/bot`, which
explains how to opt out. Many community sites run on small hosting plans:
keep `delay` at 2 seconds or more and `max_pages` modest, and raise the
page budget only for large forums that are fine with it. Asking the big
forum admins before the first crawl is good manners and avoids being
blocked.

## Next steps

- Read datagubbe.se (in-depth articles on the Amiga and on the design of old
  systems): check whether it publishes a feed to add as a news source, and
  whether some articles belong in the community-web seeds. Deferred on
  2026-09-28 because the network policy of the working environment blocked the
  site.
- Obligement and MorphOS Team publish no feed: scrape their news pages, or
  pick the news out of the community web crawl.

- Read `sitemap.xml` where sites publish one, to crawl large forums efficiently.
- Use the community web crawl to find news on sites without a feed.
- Aminet, OS4Depot and MorphOS-Storage as a "releases" section, since
  much Amiga software is published there rather than on a forge.
- Let maintainers confirm or dismiss an overlap, and mark "looking for
  contributors" or "happy to merge".
- Translate or at least tag news language so German, French, Czech and
  Polish sites become searchable in English.
- Better similarity with sentence embeddings if TF-IDF proves too literal
  (e.g. "SID player" versus "C64 music replayer").
