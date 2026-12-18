# Plan: Private IPO Estimator (India)

> Private analysis tool for personal and family use. Not investment advice.
> Estimates can be wrong. Not for distribution.

## Architecture

```
 phones (Flutter APK, offline cache)
        |  HTTPS + family token, over Tailscale (recommended) or a TLS reverse proxy
        v
 FastAPI (api container) ----- PostgreSQL
        ^                         ^
        |                         |
 worker container (APScheduler): discovery, subscription, news, market,
   re-estimate, post-listing, weekly retrain  -> writes JobRun rows (/health)
        |
 adapters/ (one module per source, robots.txt + rate limit + cache + retry)
 ml/ (features with as-of filtering, baselines, LightGBM, quantile/conformal
      intervals, SHAP, model registry table + model files)
```

Changes from the suggested architecture, and why:

| Change | Reason |
|---|---|
| Scheduler runs in a separate **worker** container (same code), not inside the API process | One scheduler instance; API restarts or multiple API workers never duplicate or kill jobs |
| Simple **model registry table + files** instead of MLflow | One less service on a small VPS; versioning, metrics and rollback are all we need |
| **Tailscale** (or WireGuard) recommended for phone-to-backend access | Keeps the backend off the public internet entirely, which suits a private tool better than a public HTTPS endpoint with a token |
| Python 3.12 in Docker (3.11+ supported) | Best wheel coverage for LightGBM and SHAP |
| Long-format subscription snapshots (one row per category per time) | New categories (sNII, bNII, shareholder) need no migration |

## Leakage rule built into the schema

Every observed value has a timestamp (`fetched_at`, `captured_at`,
`observed_at`). Feature builders take an `as_of` time and may only read rows at
or before it. `listing_outcomes` is the target table and is never joined into
features. Phase 5 adds tests that fail if any feature reads data after `as_of`.

## Data sources

| Need | Plan | Status |
|---|---|---|
| Upcoming IPO list | Manual CSV (priority 100); NSE; BSE + aggregators via generic HTML table adapter | Done (Phases 1-2); live URLs unverified |
| Live GMP | GMP column of aggregator tables, stored as timestamped observations before listing day only | Done (Phase 2); unverified live |
| RHP / DRHP | SEBI offer-document pages and exchange links to the PDF | Phase 3 |
| Subscription (live) | Exchange bid-details pages | Phase 4, needs your terms decision |
| Historical subscription and outcomes | Exchange archives where permitted, otherwise CSV import | Phase 2 |
| GMP history | CSV import | Done (Phase 2) |
| News | Publisher RSS feeds (headline, source, time, URL only) | Phase 3 |
| Market context | Index and VIX history from a permitted source or CSV | Phase 3 |

Decisions (Dec 2026): you chose to enable NSE, BSE and the aggregators. Their
terms could not be read from the development sandbox (hosts blocked; a
network change was declined), so the adapters are built to be safe when
wrong: robots.txt enforced, 10-20 s between requests to a site, header-matched
parsing, and loud failure in `/health` on any mismatch.

## Phases

1. Setup, schema, adapter framework, IPO discovery. **Done.**
2. Historical pipeline, CSV importers (IPOs, outcomes, subscription by day, GMP), data quality report. **Done.**
3. RHP extraction with Claude (page refs, confidence flags), peer valuation, quality score, news + sentiment, market context.
4. Live subscription tracking, worker + scheduler, re-estimate triggers.
5. Features (as-of), baselines, LightGBM + regularised linear, quantile/conformal intervals, walk-forward backtest, SHAP, registry and rollback.
6. API completion and Flutter app (5 screens, offline cache, disclaimer on every screen), APK via GitHub Actions.
7. Notifications, hardening, README, final report.

## Risks (read these)

**Legal and data access**

1. *GMP data.* After the SEBI advisories you describe (Nov and Dec 2026, which
   are after my knowledge cutoff, so I'm relying on your description), public
   GMP sources may stop publishing or forbid reuse. Plan: GMP comes only from
   your CSV. If there is too little of it, the model predicts listing gain and
   uses GMP only where present, as the brief allows.
2. *Exchange data.* NSE and BSE website terms govern automated access. The NSE
   adapter ships disabled; you decide whether to enable it. The fixture is
   reconstructed, not a saved live response, because this sandbox cannot reach
   nseindia.com. Verify it before relying on it.
3. *Historical depth.* Five years of day-by-day subscription and GMP is the
   hardest part to get legally. If the exchanges' archives are off the table,
   Phase 2 depends on data you assemble yourself into the CSV templates.

**Statistical**

4. *Small sample.* Roughly a few hundred mainboard IPOs in 3 to 5 years.
   Intervals will be wide, and the pre-open estimate (no subscription data)
   will probably be weak. The app will say so where the backtest shows it.
5. *Regime shifts.* Hot and cold IPO markets behave differently; metrics will
   be reported separately for each, as you asked.
6. *SME listing cap.* I believe NSE Emerge caps the SME opening price
   (90% above issue price since 2024). If confirmed, SME listing gains are
   censored at the cap and the model must treat that explicitly. To verify in Phase 2.
7. *GMP circularity.* Late GMP partly reflects the same subscription data. It
   is used as a feature with its own timestamp, never as a target proxy for training listing gain.

**Technical**

8. *APK build.* This sandbox has no Flutter or Android SDK, and Google's Android
   download hosts are not reachable from it. Plan: a GitHub Actions workflow
   builds the APK as a downloadable artifact, plus instructions to build locally.
9. *RHP extraction.* RHPs run to hundreds of pages; extraction is done per
   section with page references, and anything below a confidence threshold is
   flagged, not shown as fact. This costs Claude API usage per IPO.
10. *Docker.* No Docker daemon in this sandbox: the compose file validates,
    but the image build has not been run here.

## Hosting and private access (decided Dec 2026)

The backend has to run all the time (scheduler, live subscription), so it
cannot live in a Claude session, which is temporary. Plan for Phases 6-7:

* **Backend:** the Docker Compose stack on a small always-on Linux server (any
  ~1 vCPU / 1-2 GB VPS, or a free-tier cloud VM). Reachable only over HTTPS
  with the family token, or privately over Tailscale.
* **APK download:** built by GitHub Actions on every release and downloadable
  from a private link (GitHub release asset, or a private claude.ai page with
  the file). Sideloading instructions in the README.
* **Private testing link:** a web build of the same Flutter app, published as a
  private page you can share with family, talking to the same backend.
