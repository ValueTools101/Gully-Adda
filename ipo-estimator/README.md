# IPO Estimator (private)

> **Private analysis tool for personal and family use. Not investment advice.
> Estimates can be wrong. Not for distribution.**

Tracks upcoming Indian mainboard and SME IPOs and, in later phases, estimates
listing gain with prediction intervals. See [docs/PLAN.md](docs/PLAN.md) for
architecture, phases and risks.

Current state: **Phase 1** (schema, adapter framework, IPO discovery, read-only API).

## Setup (local, SQLite)

```bash
cd ipo-estimator
cp .env.example .env        # set FAMILY_API_TOKEN to a long random string
cd backend
pip install -e ".[dev]"
cp ../.env .env             # the backend reads .env from its working directory
alembic upgrade head
python -m pytest            # all tests use saved fixtures; no network
```

## Setup (Docker, PostgreSQL)

```bash
cd ipo-estimator
cp .env.example .env        # set FAMILY_API_TOKEN and POSTGRES_PASSWORD
docker compose up -d --build
curl -H "Authorization: Bearer $FAMILY_API_TOKEN" localhost:8000/health
```

The API listens on 127.0.0.1 only. To reach it from phones, put the server on
a Tailscale network (recommended) or behind an HTTPS reverse proxy.

## Day-to-day commands

```bash
python -m app.cli discover               # refresh IPO list from enabled sources
python -m app.cli list                   # print what is in the database
python -m app.cli validate-csv FILE.csv  # check a CSV without importing it
uvicorn app.api.main:app --reload        # API on :8000
```

API (every call except `/livez` needs `Authorization: Bearer <FAMILY_API_TOKEN>`):

| Endpoint | What |
|---|---|
| `GET /livez` | liveness, no auth |
| `GET /health` | last success / failure / error of every job and source |
| `GET /sources` | adapters, enabled flag, priority, terms note |
| `GET /ipos?board=SME&status=UPCOMING&status=OPEN` | list with `stale` flag |
| `GET /ipos/{id}` | detail with per-field provenance and source conflicts |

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

| Source | Default | Notes |
|---|---|---|
| `manual_csv` | on | your own data |
| `nse` | **off** | Review NSE website terms before enabling. Its response shape in the test fixture has not been checked against the live site yet. |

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
written, and `/health` shows it.

## Coming in later phases

Historical GMP CSV import, retraining and the APK build are documented as
they are built (Phases 2, 5 and 6).
