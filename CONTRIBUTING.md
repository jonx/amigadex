# Contributing

Bug reports, sources and code are welcome. To add one site, feed or repository you need no code:
<https://amigadex.com/submit>.

## Set up

```sh
pip install -r requirements.txt pytest
python -m amigadex demo      # fictional data
python -m amigadex serve     # http://127.0.0.1:8000
python -m pytest -q          # no network needed
```

## Common changes

- **A news site, forum or blog with a feed**: a `[[news]]` block in `config/sources.toml`, then
  `python -m amigadex check-sources`.
- **A site without a feed**: a scraper in `amigadex/scrape.py`, with a small sample page in `tests/fixtures/` that keeps
  the markup, with invented names and text.
- **A wrong platform or category**: the rules in `amigadex/tagging.py`, with a test.

## What the project holds to

- Pages work without JavaScript and over plain HTTP: people read them from an Amiga.
- No tracking: no IP address, account, user agent or search text is stored ([privacy](https://amigadex.com/privacy)).
- Visitors' settings are never lost: older cookies stay readable, database changes only add.
- The crawler is polite: it obeys robots.txt, waits between requests and never works around a bot check. Forums show
  a title and a few words; readers go to the forum.
- Pages in English, few dependencies, no build step.

Look at the pages you change in a browser, light and dark, wide and at phone width. `CLAUDE.md` holds the detailed
rules, for people as well as for coding assistants. What reaches `main` is deployed to the live site.
