# AI Briefing

**A self-hosted AI news reader that builds you one short briefing a day.** It collects AI news
from feeds, new research papers, viral posts on X, new Y Combinator companies and quiet changes to
pricing, policy and docs pages. It folds them into one deduplicated store and gives you a small
reading site with a daily digest. An optional AI-written brief, every line linked to its
sources, gives you the day in about three minutes.

**Live example: [ainews.robertklasen.com](https://ainews.robertklasen.com)**. One person's
installation, updated every morning.

![The News tab of a demo installation](docs/screenshot.png)

*The News tab, showing synthetic demo data.*

## What it does

- **Feeds first.** About two dozen curated RSS and Atom feeds: lab and company blogs, research
  blogs, the tech press, analysis newsletters and Hacker News. They are fetched with conditional
  requests, at most hourly.
- **Research.** The day's notable papers from [Hugging Face Daily Papers](https://huggingface.co/papers),
  ranked by their readers' upvotes. Optionally, each paper gets one or two plain-English sentences
  written from its abstract.
- **Posts.** Viral posts about AI on X, found once a day with the official X API (optional,
  pay-per-use).
- **YC.** Launches, company blog posts and site changes from the recent Y Combinator batches.
- **Changes.** Pricing, policy, terms, model docs and changelog pages, which change without
  publishing an article, watched by [changedetection.io](https://github.com/dgtlmoon/changedetection.io)
  and shown with what changed.
- **One story, once.** Items with the same canonical link are one story, however many outlets ran
  it.
- **A daily digest and an optional brief.** At 07:15 the worker stores the day's digest and can
  push one notification through [ntfy](https://ntfy.sh). At 07:25, with a DeepSeek key, it writes a
  one-page brief. The brief only reorders and explains what was collected, and any line that
  cites something not in the store is dropped.

The reading site has seven tabs: **Home** (the brief), **News**, **Research**, **Posts**, **YC**,
**Changes** and **Archive**, which keeps every past day. Pages are rendered on the server with
no JavaScript of their own.

It is deliberately small: no accounts, no classification models, no ranking beyond simple rules,
and nothing paid unless you add a key.

## Architecture

```
                 config/monitoring.yaml  (feeds, companies, pages, X topics, schedules)
                                │
      ┌────────────────┬────────┴─────────┬──────────────────┬─────────────────┐
      ▼                ▼                  ▼                  ▼                 ▼
 RSS / Atom      Hugging Face      changedetection.io     X API v2        YC batch API
 feeds           Daily Papers      (own container;        recent search   (yc-oss)
                                    diffs watched pages)  (optional)
      └────────────────┴────────┬─────────┴──────────────────┴─────────────────┘
                                ▼
          worker (`ainews run`): collects on schedules, builds the 07:15 digest,
          pushes it (optional), asks DeepSeek for the 07:25 brief (optional)
                                ▼
          SQLite store (one deduplicated event table, digests, briefs, notes)
                                ▼
          reader (`ainews serve`, read-only): Home · News · Research · Posts · YC ·
          Changes · Archive on 127.0.0.1:8080
```

Python 3.12, FastAPI and Jinja2, feedparser, httpx, pydantic, SQLite. It runs as one Docker
Compose stack (changedetection.io, the worker, the reader and an optional headless browser) or
straight from a checkout with [uv](https://docs.astral.sh/uv/).

## Quickstart

### With Docker Compose

```sh
git clone https://github.com/Klasens/ai-briefing.git
cd ai-briefing
cp .env.example .env
docker compose up -d --build                 # changedetection :5000, worker, reader :8080
scripts/bootstrap-changedetection-key.sh     # copies changedetection's API key into .env
scripts/smoke.sh                             # the reader answers and the config checks out
```

Open <http://127.0.0.1:8080>. The first day fills in as the feeds and papers are fetched. The
digest is built at 07:15 New York time (`docker compose exec worker ainews digest build` builds
one now). Data lives in the `ainews-data` and `changedetection-data` volumes, and
`docker compose down -v` deletes them.

Some watched pages need a headless browser. Add `PLAYWRIGHT_DRIVER_URL=ws://browser:3000` to
`.env` and start with `docker compose --profile browser up -d`.

### Without Docker

```sh
uv sync
uv run pytest -q                       # offline, a few seconds
uv run ainews check                    # validates the config, says what is on and off
uv run ainews rss collect --force      # fetches every feed now
uv run ainews digest build
uv run ainews serve                    # http://127.0.0.1:8080
```

To look around without fetching anything, seed a store with the synthetic demo day:

```sh
uv run python scripts/demo/seed.py data/demo.db tests/fixtures/demo-day.json
AINEWS_DB_PATH=data/demo.db uv run ainews serve
```

## Configuration

**What it watches** is `config/monitoring.yaml`: 26 feeds, 10 companies with 24 watched pages,
the X searches and their engagement floors, the YC batches, the digest's sections and the
schedules. Unknown keys are errors. `ainews check` validates it and needs no keys.

**Keys and wiring** go in `.env` (copy `.env.example`). Nothing is required to start: a source
without its key is skipped, and `ainews status` says so.

| Variable | For |
|---|---|
| `DEEPSEEK_API_KEY` | The brief and the papers' plain-English explanations (optional, paid) |
| `X_BEARER_TOKEN` | Viral X posts (optional, paid) |
| `CHANGEDETECTION_API_KEY` | Page changes; written by `scripts/bootstrap-changedetection-key.sh` |
| `NTFY_URL`, `NTFY_TOPIC`, `NTFY_TOKEN` | The morning push (optional) |
| `AINEWS_PUBLIC_URL` | Where the push links to |
| `AINEWS_READER_USER`, `AINEWS_READER_PASSWORD` | A password on every page (optional) |
| `AINEWS_ANALYTICS_DIR` | Your own analytics script (optional; off by default) |
| `PLAYWRIGHT_DRIVER_URL` | The headless browser for pages that need one |

The brief's focus is `brief.interests` in the config, and `brief.reader` can give it a first name
to write for.

## Costs and limits

- **Feeds, papers, YC and changedetection.io are free.** Feeds are fetched at most hourly with
  conditional requests. Papers are fetched every 3 hours. Each week the YC sweep reads the batch
  list and looks once at each company's homepage for a feed (about 940 companies in the six
  shipped batches), and with changedetection.io it checks homepages without a feed daily. Trim
  `yc.batches` or set `yc.enabled: false` to do less.
- **DeepSeek is paid, and on as soon as you set `DEEPSEEK_API_KEY`:** one brief request a day
  (up to 250 items) and one explanation request per day's papers (15 shown). There is no dollar
  cap in AI Briefing. Check DeepSeek's current prices, and set `brief.enabled` or
  `papers.explain` to `false` to turn either off.
- **X is pay-per-use, and on as soon as you set `X_BEARER_TOKEN`.** One search run a day.
  `x.monthly_post_budget` (1,500 posts in the shipped config, about $7.50 at $0.005 a post) stops
  collection for the rest of the month. The X console is authoritative.
- **Content belongs to its publishers.** AI Briefing fetches feeds, pages and posts for you to
  read. It does not license them, and you are responsible for the terms of the sources you enable
  (X's developer terms in particular).

## Analytics

None by default: a fresh installation loads no tracking script and contacts no analytics
service. To use your own, put your script in a folder as `kit.js` (with any `config.json` it
reads), mount it into the reader and set `AINEWS_ANALYTICS_DIR` to its path. Every page then
loads `/<folder name>/kit.js`. A `privacy.html` in that folder becomes the page /privacy, linked from
the footer.

## Commands

| Command | Does |
|---|---|
| `ainews check` | Validates the config and shows what is configured |
| `ainews status` | Says what is wrong now; exits 1 if anything is |
| `ainews run` | The worker: every source on its schedule, the digest, the push and the brief |
| `ainews rss collect [--force]` | Fetches the feeds that are due (or all) |
| `ainews papers collect [--days N]` | Fetches the Hugging Face papers of the last N days |
| `ainews papers explain [--days N] [--dry-run]` | Explains the shown papers (DeepSeek) |
| `ainews digest build` / `show` / `notify` | Builds, prints or pushes a day's digest |
| `ainews brief build [--dry-run]` / `show` | Writes (one DeepSeek call) or prints a day's brief |
| `ainews web sync` / `collect` | Syncs changedetection's watches from config / stores new changes |
| `ainews x queries` / `collect` | Prints the X queries / runs an X collection now |
| `ainews yc refresh` | Fetches the YC company list and looks for feeds now |
| `ainews serve` | Serves the reading site (default 127.0.0.1:8080) |
| `ainews events` | Lists recent events |

## Known limits

- Built for one reader. There are no accounts, and the password is a single shared one.
- Times default to New York (`digest.timezone`, `brief.timezone`, `x.schedule.timezone`).
- Some bot-protected pages block even the headless browser.
- X's recent search covers only the last 7 days, and queries are capped at 512 characters.
- The brief is only as good as the day's items. A day with little news gives a short brief.

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Security reports go
through [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE) © 2026 Klasen Development LLC.
