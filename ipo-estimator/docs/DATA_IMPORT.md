# Importing historical data

Templates (header row only) are in `backend/templates/`. Fill them in a
spreadsheet and save as CSV (UTF-8). Leave a cell **blank** when you don't
know the value. Never type 0 for "unknown".

Import in this order, because every other file is matched to IPOs that
already exist:

```bash
cd backend
python -m app.cli import ipos          my_ipos.csv
python -m app.cli import outcomes      my_outcomes.csv
python -m app.cli import subscription  my_subscription.csv
python -m app.cli import gmp           my_gmp.csv
python -m app.cli import anchors       my_anchors.csv
python -m app.cli quality-report       # writes data/reports/quality_report.md and .json
```

Good rows are imported and every bad row is listed with its row number and
column. Add `--strict` to reject the whole file if any row is bad. Importing
the same file twice is safe.

## Matching rows to IPOs

`company_name` is required in every file. Matching tries `isin`, then
`symbol`, then the company name (spelling variations like "Ltd" vs "Limited"
are handled). Fill `board` (`MAINBOARD` or `SME`) whenever a company name
could be ambiguous.

## Times

All times are **IST**. Write `YYYY-MM-DD HH:MM` (e.g. `2025-06-04 17:00`) or
just `YYYY-MM-DD`. A date without a time counts as **23:59 IST** that day,
meaning "known by end of day". This is deliberate: it stops an end-of-day
figure from being used for a prediction made earlier that day.

## 1. `historical_ipos.csv` (kind `ipos`)

Same columns as the upcoming-IPO CSV (see README). For training, the most
useful are: `board`, `issue_price`, `price_band_low/high`, `issue_size_cr`,
`fresh_issue_cr`, `ofs_cr`, `lot_size`, all four dates, `sector`,
`lead_managers`, `registrar`.

## 2. `listing_outcomes.csv` (kind `outcomes`)

| Column | Required | Meaning |
|---|---|---|
| `listing_open_price` | yes | price at which the stock opened on listing day |
| `day1_close_price` | | closing price on listing day |
| `listing_date` | | fills the IPO's listing date if it was missing; error if it conflicts |
| `issue_price` | | fills the IPO's issue price if missing; error if it conflicts |
| `source_url` | | where you got it |

Listing gain % is computed as `(listing_open_price / issue_price - 1) * 100`.
Don't type it yourself.

## 3. `subscription_history.csv` (kind `subscription`)

One row per IPO per time, in the same wide layout the exchanges publish.

| Column | Meaning |
|---|---|
| `as_of` | when the figure applies (IST). End of day 1 / 2 / 3 is the minimum useful set; intraday rows (e.g. last hour of day 3) are welcome |
| `qib`, `nii`, `bnii`, `snii`, `retail`, `employee`, `shareholder`, `total` | times subscribed (e.g. `45.6`) |
| `applications` | total applications (stored with `total`) |
| `source_name` | optional label, e.g. `nse_bid_details` |

Rows dated before the issue opened or after it closed are rejected.

## 4. `gmp_history.csv` (kind `gmp`)

| Column | Meaning |
|---|---|
| `observed_at` | when the GMP was seen (IST) |
| `gmp_rs` | premium in rupees per share; negative allowed |
| `gmp_pct` | premium as % of issue price (optional; checked against `gmp_rs` if both are given) |
| `source_name` | who reported it |

Rows observed **on or after listing day are rejected** (they would leak the
answer into training). GMP is unofficial and noisy. It is used as a model input
and a comparison, never as the training target. The quality report tells you
whether coverage is high enough to also train a GMP model (at least 60% of
listed IPOs and 150 IPOs). Below that, listing gain is the only target.

## 5. `anchor_investors.csv` (kind `anchors`)

| Column | Meaning |
|---|---|
| `allocation_date` | must be before the issue opened |
| `investor_name` | required |
| `investor_type` | e.g. `MF`, `FPI`, `Insurance`, `AIF`, `Sovereign` |
| `shares`, `amount_cr` | allocation |

A file is treated as the complete anchor book for each IPO in it: re-importing
replaces that IPO's earlier anchor rows.

## Quality report

`quality-report` shows: counts per year and board, missing values per field,
listed IPOs with no outcome / subscription / final-day subscription / GMP /
anchor data, outliers flagged for review (they are not removed), date
inconsistencies, and possible duplicates. It also states whether the 3-year
target is met and whether GMP data is dense enough for a GMP model. The same
report is at `GET /data-quality`.

Outlier thresholds (in `app/services/quality.py`): listing gain above 200% or
below -60%; SME gain above the 90% opening cap (this cap is believed but not
yet verified); subscription above 1,500x; GMP above 150% or below -50%; price
band spread above 20%; issue price outside the band; fresh + OFS not adding up.


## Financials and key facts (`ipo_metrics.csv`)

`python -m app.cli import metrics file.csv`

One row is one fact as one source reported it. Several sources may report the same metric and period;
all are kept and shown side by side, and rows that differ by more than 1% are highlighted.
Re-importing the same company + metric + period + source updates the row instead of duplicating it.

| Column | Required | Notes |
|---|---|---|
| company_name, board | yes | must match an IPO already loaded (symbol or isin also work) |
| metric | yes | one of the keys below |
| period | no | `FY2026`, `H1FY2027`, `Q2FY2027`, `9MFY2026`, `AS_OF_2026-09-30`, or blank if the source does not say |
| value | for number metrics | plain number in the unit listed (crore, %, x, ₹) |
| text | for text metrics | short summary in your own words; never paste article text |
| source_name | yes | who reported it, e.g. `RHP p.212` or the site name |
| source_url | no | link to check it |
| observed_at | no | when you read it (IST); blank means import time |
| note | no | caveats, e.g. "period not stated" |

| metric | Shown as | Unit |
|---|---|---|
| `revenue_cr` | Revenue from operations | cr |
| `total_income_cr` | Total income | cr |
| `ebitda_cr` | EBITDA | cr |
| `pat_cr` | Profit after tax | cr |
| `eps` | EPS | rs |
| `net_worth_cr` | Net worth | cr |
| `total_assets_cr` | Total assets | cr |
| `total_debt_cr` | Total debt | cr |
| `aum_cr` | Assets under management | cr |
| `nav_per_unit` | NAV per unit | rs |
| `distribution_per_unit` | Distribution per unit | rs |
| `revenue_growth_pct` | Revenue growth | pct |
| `pat_growth_pct` | Profit growth | pct |
| `ebitda_margin_pct` | EBITDA margin | pct |
| `pat_margin_pct` | PAT margin | pct |
| `roe_pct` | Return on equity | pct |
| `roce_pct` | Return on capital employed | pct |
| `ronw_pct` | Return on net worth | pct |
| `debt_equity` | Debt / equity | x |
| `pe_ratio` | P/E at issue price | x |
| `market_cap_cr` | Market cap at issue price | cr |
| `valuation_cr` | Reported valuation | cr |
| `promoter_holding_pre_pct` | Promoter holding before issue | pct |
| `promoter_holding_post_pct` | Promoter holding after issue | pct |
| `top_customer_share_pct` | Revenue from largest customers | pct |
| `govt_revenue_share_pct` | Revenue from government | pct |
| `employees` | Employees | num |
| `business` | Business | text |
| `use_of_proceeds` | Use of proceeds | text |
| `terms_status` | Issue terms status | text |
| `risk_note` | Risk noted by a source | text |
| `other` | Other | text |

These are as reported and not checked against the prospectus. Phase 3 adds automatic extraction from the RHP
with page references; RHP values should get the source name `RHP` so they can be preferred.
