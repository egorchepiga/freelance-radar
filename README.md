# freelance-radar

A small service that collects freelance and contract DevOps leads from public job
boards, drops the ones that can never work, ranks the rest with a transparent
0–100 score and sends a short morning digest to Telegram.

It is **read-only by design**: it never applies, never accepts work, never logs in
anywhere and never edits a profile. The most it produces is text for a human to read.

```
freelance-radar · 2026-12-07 11:00 Europe/Athens
collected 23 · passed 12 · dropped 11

TOP 10
 1. [ 97] Freelance Kubernetes Consultant — Fjord Data
     90 €/h · contract/retainer, 10 h/wk · remote (Europe Only) · weworkremotely · id 587973af
     rate 40.0/40 (≈ 90 €/h) · stack 30.0/30 (Kubernetes, Salt, on-prem, Ansible, Linux)
     format 15.0/15 (contract/retainer, 10 h/wk) · fresh 10.0/10 (18 h old) · client 2.0/5 (named)
     https://weworkremotely.com/remote-jobs/fjord-data-freelance-kubernetes-consultant
 ...
DROPPED BEFORE SCORING
  rub_payment       2
      - Senior DevOps — Северный Код (tg-devopssre-jobs): rate quoted in RUB
  not_remote        3
      - Senior DevOps Engineer — Acme Analytics (remoteok): remote only from US Only
 ...
SOURCES
  ✓ remoteok             4 leads
  ✗ web3career           FAILED: ValueError: web3.career: no job rows found, page layout changed?
```

(Output of `radar run --dry-run --fixtures tests/fixtures`; all companies in the
fixtures are invented.)

## Architecture

```mermaid
flowchart LR
    subgraph sources[Public sources]
        R[RemoteOK<br/>JSON API]
        W[We Work Remotely<br/>RSS]
        C[cryptojobslist<br/>RSS]
        H[Habr Career<br/>RSS]
        B[web3.career<br/>HTML + JSON-LD]
        T[t.me/s/channel<br/>web preview]
    end
    sources --> HC[PoliteClient<br/>robots.txt · 1 req / 2 s / host<br/>honest User-Agent]
    HC --> COL[collectors<br/>RawLead]
    COL --> N[normalize<br/>rate · period · hours<br/>employment · remote · stack]
    FX[ECB reference rates<br/>cached 24 h] --> N
    N --> F[filters<br/>drop reason codes + flags]
    F --> S[score<br/>0–100 with breakdown]
    S --> DB[(SQLite, WAL<br/>leads · scores<br/>status_history · runs)]
    F --> DB
    DB --> D[digest]
    D --> OUT[stdout]
    D --> TG[Telegram<br/>owner's chat only]
```

| Module | Responsibility |
|---|---|
| `radar/collectors/` | One module per source, common interface `collect(since) -> list[RawLead]`, split into network `fetch()` and pure `parse()` |
| `radar/http.py` | The only way out to the network: robots.txt (RFC 9309), per-host rate limit, retries with `Retry-After` |
| `radar/normalize.py` | `RawLead` → `Lead`: amounts, currency, period, hours per week, employment type, remote, location restrictions, stack |
| `radar/fx.py` | ECB `eurofxref-daily.xml`, one-day file cache, stale-cache fallback |
| `radar/filters.py` | Drop rules with reason codes, warning flags |
| `radar/score.py` | Deterministic scoring, weights from config, per-criterion notes |
| `radar/store.py` | SQLite with WAL and `busy_timeout` so a CronJob and a bot can share one file |
| `radar/digest.py` | Plain-text digest and Telegram HTML split under the 4096-character limit |
| `radar/cli.py` | `radar run [--dry-run]`, `radar status <id> <status>`, `radar stats` |

### Normalization rules

Structured fields from a source (salary objects, employment type) win over text.
Everything else is parsed from the posting text in English and Russian.

| Period | Conversion to €/h |
|---|---|
| hour | as is |
| day | ÷ 8 |
| month | ÷ (hours per week × 4.33), or ÷ 160 without hours |
| year | ÷ (hours per week × 52), or ÷ 2080 without hours |
| fixed | not converted; scored on its own branch |

Non-EUR amounts are converted with ECB reference rates. The ECB has not published a
rouble rate since 2022; such leads are dropped by the sanctions filter anyway.

### Filters

Applied before scoring, in this order; the first match wins and is stored with a
human-readable detail.

| Code | Drops |
|---|---|
| `duplicate` | Same URL, or same company and title, seen in this run or an earlier one |
| `rub_payment` | Rate in roubles or rouble markers in the text |
| `ru_entity` | `.ru` / `.su` / `.рф` domains, Russian legal forms, Russian banks, "ТК РФ" and similar markers (negations such as "except Russia" are ignored) |
| `not_remote` | On-site or hybrid, or remote limited to regions outside `allowed_regions` |
| `full_time_only` | Full-time with no part-time or contract option |
| `off_topic` | Not DevOps / SRE / platform / infrastructure / Kubernetes |
| `below_floor` | Best possible rate under the configured floor (35 €/h by default) |

The two sanctions rules run first on purpose. EU residents may not provide IT
consulting to Russian legal entities (Council Regulation 833/2014, art. 5n), so
those leads are removed before anything subjective and logged with the reason.

Flags never drop a lead, they only show up in the digest: `telco_conflict`
(possible conflict of interest with a telecom employer), `oncall_24_7`,
`crypto_unclear_entity`, `full_time_maybe_pt`.

### Scoring

| Criterion | Weight | Rule |
|---|---|---|
| Rate | 40 | 35 €/h = 0, 70 €/h and more = 40, linear between; unknown = 15; fixed price scaled between 300 € and 3000 € |
| Stack | 30 | strong skills 10 each, medium 4, cloud-only 1, capped at 30 |
| Format | 15 | part-time / contract / retainer up to 20 h/week = 15, more hours = 8, project or fixed = 10, full-time = 3 |
| Freshness | 10 | under 24 h = 10, under 48 h = 5 |
| Client | 5 | named company, verified payment, detailed description |

Every weight, keyword list and threshold lives in `config.yaml`.

## What it deliberately does not do

| Not done | Why |
|---|---|
| Apply, reply or message anyone | A template reply is obvious to a client, and platforms ban automated outreach |
| Accept work | Contracts need a human check: NDA, IP, sanctions screening of the client, conflicts of interest |
| Log in to Upwork, LinkedIn or any marketplace | Their terms forbid bots and scraping; leads from them are meant to arrive as the e-mails they send themselves (phase 2) |
| Bypass bot protection | If a page serves a challenge, the source is reported as failed, or an official feed is used instead (see cryptojobslist) |
| Hammer sites | robots.txt is honoured, one request per 2 s per host, the User-Agent says who is asking |

## Sources

| Source | How | Notes |
|---|---|---|
| RemoteOK | Public JSON API | Their terms require a link back and naming Remote OK as the source; the digest links every job to its remoteok.com page |
| We Work Remotely | Category RSS | `Company: Title` items, structured `type` and `region` |
| web3.career | HTML | No RSS and the API needs a personal token; job rows are merged with the page's JSON-LD by position, only when company names agree |
| cryptojobslist | Official RSS | Category pages are behind a bot challenge; the feed mixes all categories and has no dates, so freshness comes from first-seen time |
| Habr Career | RSS | Most leads end up in `rub_payment` / `ru_entity`; kept for the occasional non-Russian company |
| Telegram | `t.me/s/<channel>` web preview | Public channels only; poster names and contact lines are stripped before anything is stored |

URLs and channels are configuration, not code. A source that fails is listed in the
digest footer; the run continues with the others.

## Running it

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp config.example.yaml config.yaml   # adjust user_agent, keywords, weights

# Offline, on the saved fixtures: nothing is fetched, written or sent
uv run radar -c config.example.yaml run --dry-run --fixtures tests/fixtures

# Live, still without writing to the database or sending anything
uv run radar run --dry-run

# The real thing: stores leads and, if enabled, sends the digest
export RADAR_TELEGRAM_TOKEN=...   # from @BotFather
export RADAR_TELEGRAM_CHAT_ID=... # your own chat with the bot
uv run radar run

# Funnel bookkeeping
uv run radar status 587973af applied
uv run radar stats --days 7 30
```

Secrets are read from the environment only (`RADAR_TELEGRAM_TOKEN`,
`RADAR_TELEGRAM_CHAT_ID`); `config.yaml` and `.env` are git-ignored. The bot only
ever writes to the configured chat.

### Container

```bash
docker build -t freelance-radar .
docker run --rm --read-only \
  -v "$PWD/config.yaml:/config/config.yaml:ro" -v radar-data:/data \
  --env-file .env freelance-radar run
```

The image runs as uid 10001 on a read-only root filesystem; only `/data` (SQLite
and the FX cache, via `RADAR_DB_PATH` and `RADAR_FX_CACHE_PATH`) is writable.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy            # strict
uv run pytest          # network is disabled for the whole suite (pytest-socket)
```

Collectors are tested on responses saved from the live sources: markup and field
names are real, every job, company and person in them is invented.

## Roadmap

- **Phase 1 (this):** collectors, normalization, filters, scoring, SQLite, CLI,
  stdout and Telegram digest, container image.
- **Phase 2:** Gmail collector for platform alert e-mails (IMAP, read-only),
  optional LLM-based extraction with a daily token budget and regex fallback,
  reply drafts, Telegram buttons for statuses, `/stats`, weekly "most requested
  skills I don't list", Kubernetes manifests (CronJob + bot Deployment sharing a
  PVC), CI with image build.
- **Phase 3:** private Telegram channels via MTProto, per-client work folders and
  hour logs.

## License

MIT
