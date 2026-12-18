# IPO Estimator (private)

> **Private analysis tool for personal and family use. Not investment advice.
> Estimates can be wrong. Not for distribution.**

A private website that tracks upcoming Indian mainboard and SME IPOs and, in later
phases, estimates listing gain with prediction intervals. See [docs/PLAN.md](docs/PLAN.md) for
architecture, phases and risks.

Current state: **Phase 2 + website** (sources, IPO discovery, historical CSV import,
data quality report, family website, JSON API). No estimates yet (Phase 5).

## The website

One password for the family (`FAMILY_WEB_PASSWORD`). Pages:

| Page | What |
|---|---|
| `/` IPOs | open, upcoming, closed and recently listed IPOs; Mainboard / SME filter; latest subscription and GMP; stale flags |
| `/ipo/{id}` | key terms, subscription over time, GMP history, anchors, actual listing, and where each number came from |
| `/past` | listed IPOs with listing gain, day-1 close and last GMP (predictions appear here later) |
| `/status` | every job and source with last success, failure and error; configured sources; training data readiness |
| `/data` | upload historical CSVs, download templates, data quality report |

On a phone, open the site and use "Add to Home screen": it opens like an app,
and pages you've viewed stay readable offline (with an "offline" banner and
the time they were saved). Logging out clears the saved pages from that device.

Security: signed login cookie (30 days), CSRF tokens on every form, 15-minute
lockout after 5 wrong passwords, strict content security policy, no search
engine indexing. Put it behind HTTPS before sharing the link.

## Setup (local, SQLite)

```bash
cd ipo-estimator
cp .env.example .env        # set FAMILY_WEB_PASSWORD, SESSION_SECRET, FAMILY_API_TOKEN
cd backend
pip install -e ".[dev]"
cp ../.env .env             # the backend reads .env from its working directory
echo COOKIE_SECURE=false >> .env   # local http only; keep true in production
alembic upgrade head
python -m pytest            # all tests use saved fixtures; no network
uvicorn app.api.main:app --reload  # then open http://localhost:8000
```

## Setup (Docker, PostgreSQL)

```bash
cd ipo-estimator
cp .env.example .env        # set the passwords and secrets
docker compose up -d --build
curl -H "Authorization: Bearer $FAMILY_API_TOKEN" localhost:8000/api/health
```

The server listens on 127.0.0.1 only. To share the link with family, put an
HTTPS reverse proxy in front (e.g. Caddy, which gets a certificate
automatically for your domain), or keep it private on a Tailscale network.

## Day-to-day commands

```bash
python -m app.cli discover               # refresh IPO list from enabled sources
python -m app.cli list                   # print what is in the database
python -m app.cli validate-csv FILE.csv  # check an upcoming-IPO CSV without importing it
python -m app.cli import KIND FILE.csv   # historical data: ipos, outcomes, subscription, gmp, anchors, metrics (financials and key facts)
python -m app.cli quality-report         # data quality report (markdown + json)
uvicorn app.api.main:app --reload        # website + API on :8000
```

JSON API for scripts (every call except `/livez` needs `Authorization: Bearer <FAMILY_API_TOKEN>`):

| Endpoint | What |
|---|---|
| `GET /livez` | liveness, no auth |
| `GET /api/health` | last success / failure / error of every job and source |
| `GET /api/sources` | adapters, enabled flag, priority, terms note |
| `GET /api/ipos?board=SME&status=UPCOMING&status=OPEN` | list with `stale` flag |
| `GET /api/ipos/{id}` | detail with per-field provenance and source conflicts |
| `GET /api/data-quality` | the data quality report |

Every response carries the disclaimer.

## Entering upcoming IPOs by hand

Copy `backend/templates/manual_upcoming_ipos.csv` to
`backend/data/manual_upcoming_ipos.csv` (path set in `config.yaml`) and add
rows. Required: `company_name`, `board` (`MAINBOARD` or `SME`). Everything
else is optional; leave a cell blank if you don't know it.

| Column | Format |
|---|---|
| dates (`open_date`, `close_date`, `allotment_date`, `listing_date`) | `YYYY-MM-DD` |
| `price_band_low`, `price_band_high`, `issue_price` | rupees per share |
| `issue_size_cr`, `fresh_issue_cr`, `ofs_cr` | rupees crore |
| `lot_size` | shares per lot (whole number) |
| `exchanges`, `lead_managers` | separated by `;` |
| `isin` | 12-character Indian ISIN |
| `status` | blank, or `WITHDRAWN` (other statuses come from dates) |
| `source_url` | where you got it (RHP link etc.) |

Rows with problems are skipped and reported with row and column; good rows
are still imported. Manual data has priority 100, so it overrides any
automated source on the same field. Both values stay stored and the app shows
the conflict.

## Data sources and terms

| Source | Default | Adapter | Notes |
|---|---|---|---|
| `manual_csv` | on | manual_csv | your own data, priority 100 |
| `nse` | on | nse | exchange JSON; fixture shape not yet checked against the live site |
| `bse` | on | html_table | URL unverified |
| `chittorgarh` | on | html_table | aggregator, priority 50; URL unverified |
| `investorgain` | on | html_table | aggregator with GMP column, priority 40; URL unverified |
| `ipocentral`, `moneycontrol` | off | html_table | set `options.url`, then enable |

Exchange and aggregator sources are enabled at the owner's request. Their
website terms were not reviewed from the development sandbox, which could not
reach them. If a site's robots.txt disallows a page, the adapter will not fetch
it. Any source that fails (blocked, layout changed, table built by JavaScript)
shows as FAILED on the Status page and `/api/health` with the reason, and nothing from that run is written.

`html_table` is one generic adapter for any site that publishes IPOs as an
HTML table. It finds columns by header text (company, open, close, price,
lot, size in crore, GMP, listing), so it survives small layout changes. Adding
another such site needs only a block in `config.yaml`:

```yaml
  newsite:
    adapter: html_table
    enabled: true
    priority: 45
    min_interval_seconds: 20
    options: {url: "https://...", exchanges: [NSE]}   # board: SME to force a board
```

Every fetch goes through `PoliteHttpClient`: robots.txt is checked first,
requests to one host are spaced (`min_interval_seconds`), responses are cached,
failures retry with exponential backoff (honouring `Retry-After`), and the
User-Agent identifies the tool without personal details.

## Adding a data source

1. Create `backend/app/adapters/<name>.py`:

   ```python
   @register
   class MySourceAdapter(IpoListingAdapter):
       name = "my_source"
       terms_note = "What the terms allow, and the date you checked."

       def fetch_raw(self):            # network only
           return self.http.get(URL, cache_ttl=self.cfg.cache_ttl_seconds).json()

       def parse(self, raw, fetched_at):   # pure, no network
           return [IpoRecord(source=self.name, external_id=..., fetched_at=fetched_at,
                             company_name=..., ...)]
   ```

   Return `None` for anything the source does not state clearly. Never put 0
   or a guess in place of a missing value.
2. Import it in `adapters/__init__.py:load_all`.
3. Save a real response under `tests/fixtures/` and test `parse()` against it.
4. Add a `sources.<name>` block to `config.yaml` with `enabled` and `priority`.

## How merging works

Each source's value for each field is stored in `ipo_field_sources` with its
URL and fetch time. The IPO's displayed value is the one from the highest
priority source (latest fetch breaks ties). Records are matched to existing
IPOs by the source's own ID, then ISIN, then symbol, then a close company-name
match with the same board and an open date within 45 days.

Data older than `freshness.ipo_list_stale_after_hours` is flagged `stale`. If a
source fails, its `JobRun` row records the error, nothing from that run is
written, and the Status page shows it.

## Historical data and GMP

See [docs/DATA_IMPORT.md](docs/DATA_IMPORT.md) for every template, column,
the import order and the leakage rules.

## Coming in later phases

Retraining and deployment are documented as they are built (Phases 5 and 7).

## Estimates (first model)

```bash
python -m app.cli train      # walk-forward backtest of every method; makes the best one active
python -m app.cli estimate   # writes a new estimate for each upcoming/open/closed IPO whose inputs changed
```

The model lives in `backend/app/ml/baseline.py`. It compares four methods on the same past mainboard listings,
each predicted only from IPOs that listed before it:

| Method | What it does |
|---|---|
| Average of the last 10 listings | the naive baseline |
| Last reported GMP, taken as-is | the grey market's own guess |
| Subscription-only regression | listing gain from log(1 + total subscription) |
| GMP + subscription regression | both together (ridge regression) |

The one with the lowest average miss (MAE) is used, and the Status page shows all four, honestly, including
when nothing beats the GMP or the naive baseline. The range is the 80th percentile of that method's own past
misses. Inputs are taken strictly before listing day (00:00 IST). SME IPOs and InvITs/REITs are not estimated
yet, and nor are IPOs without a price band. Every estimate is kept, so each IPO page shows how it changed.

Historical listings go in through the normal imports (`ipos`, `outcomes`, `subscription`, `gmp`); see
`docs/DATA_IMPORT.md`. Retrain after adding listings.
