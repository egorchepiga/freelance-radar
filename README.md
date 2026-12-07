# freelance-radar

A small service that collects freelance and contract DevOps leads from public job
boards and from the alert e-mails platforms send, drops the ones that can never
work, ranks the rest with a transparent 0–100 score and sends a short morning
digest to Telegram, where a bot keeps track of what happened to each lead.

It is **read-only by design**: it never applies, never accepts work, never logs in
to a marketplace and never edits a profile. The most it produces is text for a
human to read, including a reply draft you edit and send yourself.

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
    G[Gmail over IMAP<br/>label + platform alerts<br/>EXAMINE · BODY.PEEK] --> COL
    sources --> HC[PoliteClient<br/>robots.txt · 1 req / 2 s / host<br/>honest User-Agent]
    HC --> COL[collectors<br/>RawLead]
    COL --> N[normalize<br/>rate · period · hours<br/>employment · remote · stack]
    FX[ECB reference rates<br/>cached 24 h] --> N
    N --> F[filters<br/>drop reason codes + flags]
    F -->|passed leads| L[llm, optional<br/>fills gaps · cache by id<br/>daily token budget]
    L -->|recheck| F
    F --> S[score<br/>0–100 with breakdown]
    S --> DB[(SQLite, WAL<br/>leads · scores · runs<br/>status_history · llm_cache)]
    F --> DB
    DB --> D[digest]
    D --> OUT[stdout]
    D --> TG[Telegram<br/>one message per lead<br/>status buttons]
    TG <--> BOT[radar bot<br/>long polling · owner only<br/>/stats · drafts]
    BOT --> DB
```

| Module | Responsibility |
|---|---|
| `radar/collectors/` | One module per source, common interface `collect(since) -> list[RawLead]`, split into network `fetch()` and pure `parse()` |
| `radar/collectors/gmail.py` | Platform alerts and a lead label over IMAP, read-only; personal data and tracking tokens removed before storage |
| `radar/http.py` | The only way out to the network: robots.txt (RFC 9309), per-host rate limit, retries with `Retry-After` |
| `radar/normalize.py` | `RawLead` → `Lead`: amounts, currency, period, hours per week, employment type, remote, location restrictions, stack |
| `radar/fx.py` | ECB `eurofxref-daily.xml`, one-day file cache, stale-cache fallback |
| `radar/filters.py` | Drop rules with reason codes, warning flags |
| `radar/score.py` | Deterministic scoring, weights from config, per-criterion notes |
| `radar/store.py` | SQLite with WAL and `busy_timeout` so a CronJob and a bot can share one file |
| `radar/llm.py` | Optional extraction of rate, hours, format, stack and a one-line "why it fits" as strict JSON; cache, daily budget, regex fallback |
| `radar/llm_cli.py` | LLM backend on the local `claude` CLI: all pending leads in one isolated call |
| `radar/drafts.py` | Reply drafts from a Jinja template, under 120 words |
| `radar/trends.py` | Weekly "skills clients ask for that are not in your stack" |
| `radar/digest.py` | Plain-text digest; Telegram summary plus one message per lead with status buttons |
| `radar/bot.py` | Telegram bot (python-telegram-bot 21, long polling): buttons, `/stats`, `/trends`, `/draft` |
| `radar/cli.py` | `radar run [--dry-run]`, `radar status <id> <status>`, `radar stats`, `radar draft <id>`, `radar bot` |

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
| Log in to Upwork, LinkedIn or any marketplace | Their terms forbid bots and scraping; their leads arrive only as the alert e-mails they send themselves, and links in those e-mails are never followed |
| Send a reply draft | The draft is a starting point; you edit it and send it by hand |
| Change the mailbox | Folders are opened read-only (EXAMINE) and bodies fetched with BODY.PEEK, so nothing is marked read, moved or deleted |
| Let the LLM decide | It only fills fields the regexes missed; filters run again on the result and the score stays deterministic |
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
| Gmail | IMAP with an app password, read-only | The `Freelance/Leads` label plus alerts from LinkedIn, Upwork, Braintrust, Arc, Malt, freelancermap, Mercor, Turing, Toptal, Habr, cryptojobslist and web3.career (see below) |

URLs and channels are configuration, not code. A source that fails is listed in the
digest footer; the run continues with the others.

## Gmail alerts

Gmail is read over IMAP with an [app password](https://support.google.com/accounts/answer/185833)
(it needs 2-step verification on the account). The Gmail API would need an OAuth
client, and one in "Testing" status issues refresh tokens that expire after 7 days,
which is worse for an unattended job than a revocable app password.

* Every message under the label (`Freelance/Leads` by default) is a lead: forward
  anything interesting there.
* Alerts from the configured senders are searched in All Mail (`X-GM-RAW from:(...)`),
  so archiving them in Gmail does not hide them.
* Digest e-mails (a LinkedIn job alert lists several jobs) are split into one lead per
  job link; single-job alerts use the subject as the title and the body as the text.
* Before anything is stored, the footer is cut (it names the recipient), every URL
  loses its query string (alert links carry login tokens) and the local part of every
  e-mail address is masked. Posting links are rewritten to their canonical form
  (`https://www.linkedin.com/jobs/view/<id>`).

## LLM extraction (optional)

Turned on with `llm.enabled: true`; the model is `claude-haiku-5-5` unless
`RADAR_LLM_MODEL` says otherwise. For the leads that passed the filters, best regex
score first, it returns strict JSON (see `radar.llm.Extraction`): rate, currency,
period, hours, format, stack, remote, and one line on why the lead fits.

Two backends:

| `llm.backend` | How | Credentials |
|---|---|---|
| `claude_code` (default) | The local [Claude Code](https://code.claude.com) CLI, `claude -p --json-schema`, **one call per run** with every pending lead, so the CLI's fixed overhead is paid once | Your own `claude` login, or `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token` |
| `api` | The Anthropic API through the official SDK, one call per lead | `ANTHROPIC_API_KEY` |

The CLI call is isolated because posting text is untrusted: `--tools ""` and
`--strict-mcp-config` (no tools, no MCP servers), `--setting-sources ""` (no
settings, hooks or plugins), `--no-session-persistence`, an empty temporary working
directory, and an environment without the radar's `RADAR_*` secrets or
`ANTHROPIC_API_KEY`. The container image does not ship the CLI: use this backend
where Claude Code is installed, or the `api` backend in Kubernetes. Values only fill what the regexes left empty, the
filters run again (a rate the LLM found can still be below the floor), and the
deterministic scorer ranks the result.

* The posting text is passed as untrusted data inside `<posting>` tags.
* Results are cached by lead id (`llm_cache`), so a lead costs tokens once.
* `llm.daily_token_limit` caps input + output tokens per calendar day. Above it, or
  when the API fails, leads simply keep their regex values and the digest footer
  says so. Dry runs never call the API.
* Tokens and cost of every run are stored in `runs` (`llm_tokens_in`,
  `llm_tokens_out`, `llm_cost_usd`). For `claude_code` the cost is the
  API-equivalent figure the CLI reports; for `api` it comes from the prices in the
  config.

## Reply drafts

`radar draft <id>` or the "draft" button prints a reply of at most 120 words:
one line restating the task, `I've dealt with exactly this on production K3S/Rancher
clusters: <line>`, three steps (diagnose, fix, document and monitor), one question
and the signature. The experience line is picked from `drafts.experience` in your
config by keyword overlap, so every claim in it is one you wrote yourself. Lines 1
and 4 come from the LLM step when it ran; anything with a phrase from
`drafts.forbidden_phrases` falls back to the template.

## Telegram bot

`radar bot` runs next to the daily job and talks only to `RADAR_TELEGRAM_CHAT_ID`;
updates from anyone else are ignored. The morning digest arrives as a summary
message plus one message per top lead with buttons: draft, applied, interview, won,
skip. A button writes the status to `status_history`; "draft" also replies with the
draft text. Nothing leaves the chat.

* `/stats`: the funnel for 7 and 30 days by source, collected → passed → applied →
  interview → won.
* `/trends` (and every Friday in the digest): skills from this week's leads that are
  not in `scoring.stack`, from `trends.vocabulary` and the LLM's stack lists.
* `/draft <id>`: a draft without changing the status.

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
export RADAR_IMAP_USER=... RADAR_IMAP_PASSWORD=...  # Gmail address + app password
uv run radar run

# Funnel bookkeeping
uv run radar status 587973af applied
uv run radar stats --days 7 30

# Reply draft for a stored lead, and the bot
uv run radar draft 587973af
uv run radar bot
```

Secrets are read from the environment only: `RADAR_TELEGRAM_TOKEN`,
`RADAR_TELEGRAM_CHAT_ID`, `RADAR_IMAP_USER`, `RADAR_IMAP_PASSWORD` and, only for
`llm.backend: api`, `ANTHROPIC_API_KEY`. `config.yaml` and `.env` are git-ignored. The bot
only ever writes to the configured chat.

### Container

```bash
docker build -t freelance-radar .
docker run --rm --read-only \
  -v "$PWD/config.yaml:/config/config.yaml:ro" -v radar-data:/data \
  --env-file .env freelance-radar run
```

The image runs as uid 10001 on a read-only root filesystem; only `/data` (SQLite
and the FX cache, via `RADAR_DB_PATH` and `RADAR_FX_CACHE_PATH`) is writable.

### Kubernetes

Kustomize, for a personal cluster (home K3S or a VPS):

| Object | What |
|---|---|
| `CronJob/radar-run` | `radar run` at 07:30 Europe/Athens (`timeZone`), `concurrencyPolicy: Forbid` |
| `Deployment/radar-bot` | `radar bot`, one replica, `Recreate` so two pollers never overlap |
| `PersistentVolumeClaim/radar-data` | SQLite (WAL, `busy_timeout`) shared by both; RWO on a node-local volume |
| `ConfigMap/radar-config` | Generated from the overlay's `config.yaml` |
| `Secret/radar-secrets` | Created by hand; only a template is in the repo (`deploy/secret.example.yaml`) |

```bash
cp -r deploy/overlays/example deploy/overlays/home   # git-ignored
$EDITOR deploy/overlays/home/config.yaml             # telegram.enabled: true, your user agent, ...
kubectl apply -f deploy/base/namespace.yaml
kubectl -n freelance-radar create secret generic radar-secrets --from-literal=...
kubectl apply -k deploy/overlays/home
```

Both pods run non-root with a read-only root filesystem and no capabilities; the
namespace enforces the `restricted` Pod Security Standard. Keep the database on a
node-local volume: SQLite locking is not reliable on NFS.

### CI

GitHub Actions runs ruff, mypy (strict), pytest with the network disabled and a
dry run on the fixtures; a second job renders the manifests and runs
`kubectl apply --dry-run=client` and `--dry-run=server` against a throwaway kind
cluster. Pushing a `v*` tag builds the image and pushes it to GHCR.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy            # strict
uv run pytest          # network is disabled for the whole suite (pytest-socket)
```

Collectors are tested on responses saved from the live sources: markup and field
names are real, every job, company and person in them is invented.

## Roadmap

- **Phase 1:** collectors, normalization, filters, scoring, SQLite, CLI,
  stdout and Telegram digest, container image.
- **Phase 2 (this):** Gmail collector for platform alert e-mails (IMAP, read-only),
  optional LLM extraction with a daily token budget and regex fallback, reply
  drafts, Telegram buttons for statuses, `/stats`, weekly "most requested skills I
  don't list", Kubernetes manifests (CronJob + bot Deployment sharing a PVC), CI
  with image build.
- **Phase 3:** private Telegram channels via MTProto, per-client work folders and
  hour logs.

## License

MIT
