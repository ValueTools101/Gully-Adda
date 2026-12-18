"""Data quality report: missing values, outliers, duplicates, date
inconsistencies and training coverage. Outliers are flagged for review, not
removed: a 300% SME listing can be real."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..adapters.base import IPO_FIELDS
from ..models import (
    AnchorInvestor, Board, GmpObservation, Ipo, IpoStatus, ListingOutcome, SubscriptionSnapshot,
)
from .merge import DATE_MATCH_WINDOW, IST, NAME_MATCH_RATIO

# review thresholds (flags, not filters)
LISTING_GAIN_HIGH, LISTING_GAIN_LOW = 200.0, -60.0
SME_CAP_PCT = 90.0           # believed NSE SME opening cap; verify before relying on it
SUB_TIMES_HIGH = 1500.0
GMP_PCT_HIGH, GMP_PCT_LOW = 150.0, -50.0
BAND_SPREAD_MAX = 1.20       # upper band more than 20% above lower band
MIN_YEARS_WITH_OUTCOMES = 3


def _label(ipo: Ipo) -> str:
    return f"#{ipo.id} {ipo.company_name} ({ipo.board.value if ipo.board else '?'}, {ipo.open_date or 'no date'})"


def build_report(session: Session, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    ipos = session.scalars(select(Ipo).where(Ipo.is_demo.is_(False))).all()
    by_id = {i.id: i for i in ipos}
    outcomes = {o.ipo_id: o for o in session.scalars(select(ListingOutcome)).all()}
    subs: dict[int, list[SubscriptionSnapshot]] = defaultdict(list)
    for s in session.scalars(select(SubscriptionSnapshot)).all():
        subs[s.ipo_id].append(s)
    gmps: dict[int, list[GmpObservation]] = defaultdict(list)
    for g in session.scalars(select(GmpObservation)).all():
        gmps[g.ipo_id].append(g)
    anchor_ipos = set(session.scalars(select(AnchorInvestor.ipo_id).distinct()).all())
    listed = [i for i in ipos if i.status == IpoStatus.LISTED or i.id in outcomes]

    # -- missing values ------------------------------------------------------
    def missing(rows: list[Ipo]) -> dict[str, dict[str, float]]:
        n = len(rows) or 1
        return {f: {"missing": sum(getattr(i, f) is None for i in rows),
                    "pct": round(100 * sum(getattr(i, f) is None for i in rows) / n, 1)}
                for f in IPO_FIELDS}

    coverage = {
        "listed_ipos": len(listed),
        "listed_without_outcome": [_label(i) for i in listed if i.id not in outcomes],
        "with_outcome_without_subscription": [_label(by_id[k]) for k in outcomes if k in by_id and k not in subs],
        "with_outcome_without_final_day_subscription": [
            _label(by_id[k]) for k in outcomes if k in by_id and k in subs and by_id[k].close_date
            and not any(s.category == "TOTAL" and s.captured_at.astimezone(IST).date() == by_id[k].close_date
                        for s in subs[k])],
        "with_outcome_without_gmp": sum(1 for k in outcomes if k not in gmps),
        "with_outcome_without_anchor_data": sum(1 for k in outcomes if k not in anchor_ipos),
    }

    # -- outcomes per year / board ----------------------------------------------
    per_year: dict[str, Counter] = defaultdict(Counter)
    for k, o in outcomes.items():
        ipo = by_id.get(k)
        if ipo and o.listing_date:
            per_year[str(o.listing_date.year)][ipo.board.value if ipo.board else "UNKNOWN"] += 1
    years_with_outcomes = sorted(per_year)

    # -- outliers --------------------------------------------------------------------
    outliers: list[dict[str, Any]] = []
    for k, o in outcomes.items():
        ipo = by_id.get(k)
        if ipo is None or o.listing_gain_pct is None:
            continue
        g = o.listing_gain_pct
        if g > LISTING_GAIN_HIGH or g < LISTING_GAIN_LOW:
            outliers.append({"ipo": _label(ipo), "field": "listing_gain_pct", "value": g})
        if ipo.board == Board.SME and g > SME_CAP_PCT + 0.5:
            outliers.append({"ipo": _label(ipo), "field": "listing_gain_pct",
                             "value": g, "note": f"above the {SME_CAP_PCT:.0f}% SME opening cap; check the price"})
    for k, rows in subs.items():
        for s in rows:
            if s.times_subscribed is not None and s.times_subscribed > SUB_TIMES_HIGH and k in by_id:
                outliers.append({"ipo": _label(by_id[k]), "field": f"subscription.{s.category}",
                                 "value": s.times_subscribed})
    for k, rows in gmps.items():
        ipo = by_id.get(k)
        price = ipo and (ipo.issue_price or ipo.price_band_high)
        for g in rows:
            pct = g.gmp_pct if g.gmp_pct is not None else (g.gmp_rs / price * 100 if g.gmp_rs is not None and price else None)
            if pct is not None and (pct > GMP_PCT_HIGH or pct < GMP_PCT_LOW) and ipo:
                outliers.append({"ipo": _label(ipo), "field": "gmp_pct", "value": round(pct, 2)})
    for ipo in ipos:
        if ipo.price_band_low and ipo.price_band_high and ipo.price_band_high > ipo.price_band_low * BAND_SPREAD_MAX:
            outliers.append({"ipo": _label(ipo), "field": "price_band",
                             "value": [ipo.price_band_low, ipo.price_band_high]})
        if ipo.issue_price and ipo.price_band_low and ipo.price_band_high and not (
                ipo.price_band_low - 0.01 <= ipo.issue_price <= ipo.price_band_high + 0.01):
            outliers.append({"ipo": _label(ipo), "field": "issue_price", "value": ipo.issue_price,
                             "note": "outside the price band"})
        if ipo.issue_size_cr and ipo.fresh_issue_cr is not None and ipo.ofs_cr is not None and \
                abs(ipo.fresh_issue_cr + ipo.ofs_cr - ipo.issue_size_cr) > max(0.02 * ipo.issue_size_cr, 0.5):
            outliers.append({"ipo": _label(ipo), "field": "issue_size_cr", "value": ipo.issue_size_cr,
                             "note": "fresh + OFS does not add up"})

    # -- date inconsistencies -------------------------------------------------------------
    dates: list[dict[str, Any]] = []
    for ipo in ipos:
        o, c, a, l_ = ipo.open_date, ipo.close_date, ipo.allotment_date, ipo.listing_date
        checks = [
            (o and c and c < o, "close_date before open_date"),
            (o and c and (c - o).days > 10, "issue open for more than 10 days"),
            (c and a and a < c, "allotment_date before close_date"),
            (c and l_ and l_ <= c, "listing_date not after close_date"),
            (c and l_ and (l_ - c).days > 15, "more than 15 days between close and listing"),
            (ipo.status == IpoStatus.LISTED and l_ is None, "listed but no listing_date"),
        ]
        dates += [{"ipo": _label(ipo), "issue": msg} for bad, msg in checks if bad]
        for s in subs.get(ipo.id, []):
            d = s.captured_at.astimezone(IST).date()
            if (o and d < o) or (c and d > c):
                dates.append({"ipo": _label(ipo), "issue": f"subscription snapshot dated {d} outside the issue window"})
                break
        for g in gmps.get(ipo.id, []):
            if l_ and g.observed_at.astimezone(IST).date() >= l_:
                dates.append({"ipo": _label(ipo), "issue": "GMP observation on/after listing day (leakage risk)"})
                break
        out = outcomes.get(ipo.id)
        if out and out.listing_date and l_ and out.listing_date != l_:
            dates.append({"ipo": _label(ipo), "issue": f"outcome listing_date {out.listing_date} != IPO {l_}"})

    # -- duplicates --------------------------------------------------------------------
    dups: list[dict[str, Any]] = []
    for key in ("isin", "symbol"):
        seen: dict[tuple, list[Ipo]] = defaultdict(list)
        for ipo in ipos:
            v = getattr(ipo, key)
            if v:
                seen[(v, ipo.board)].append(ipo)
        dups += [{"reason": f"same {key}", "ipos": [_label(i) for i in grp]} for grp in seen.values() if len(grp) > 1]
    srt = sorted(ipos, key=lambda i: i.normalized_name)
    for idx, a in enumerate(srt):
        for b in srt[idx + 1: idx + 30]:
            if a.board and b.board and a.board != b.board:
                continue
            if a.open_date and b.open_date and abs(a.open_date - b.open_date) > DATE_MATCH_WINDOW:
                continue
            if SequenceMatcher(None, a.normalized_name, b.normalized_name).ratio() >= NAME_MATCH_RATIO:
                dups.append({"reason": "similar name, same board, close dates", "ipos": [_label(a), _label(b)]})

    stats = {
        "ipos": len(ipos),
        "by_board": dict(Counter(i.board.value if i.board else "UNKNOWN" for i in ipos)),
        "by_status": dict(Counter(i.status.value for i in ipos)),
        "outcomes": len(outcomes),
        "subscription_snapshots": sum(len(v) for v in subs.values()),
        "gmp_observations": sum(len(v) for v in gmps.values()),
        "ipos_with_gmp": len(gmps),
    }
    acceptance = {
        "years_with_outcomes": years_with_outcomes,
        "meets_min_years": len(years_with_outcomes) >= MIN_YEARS_WITH_OUTCOMES,
        "gmp_coverage_pct": round(100 * sum(1 for k in outcomes if k in gmps) / len(outcomes), 1) if outcomes else 0.0,
    }
    acceptance["gmp_sufficient_for_gmp_model"] = acceptance["gmp_coverage_pct"] >= 60 and len(outcomes) >= 150
    return {
        "generated_at": now.isoformat(),
        "stats": stats,
        "acceptance": acceptance,
        "outcomes_per_year": {y: dict(c) for y, c in sorted(per_year.items())},
        "missing_values_all_ipos": missing(ipos),
        "missing_values_listed_ipos": missing(listed),
        "coverage": coverage,
        "outliers": outliers,
        "date_inconsistencies": dates,
        "possible_duplicates": dups,
    }


def to_markdown(r: dict[str, Any]) -> str:
    L = [f"# Data quality report\n\nGenerated {r['generated_at']}\n"]
    s, a = r["stats"], r["acceptance"]
    L.append(f"**IPOs:** {s['ipos']} {s['by_board']}  \n**Outcomes:** {s['outcomes']}  \n"
             f"**Subscription snapshots:** {s['subscription_snapshots']}  \n"
             f"**GMP observations:** {s['gmp_observations']} across {s['ipos_with_gmp']} IPOs\n")
    L.append("## Training readiness\n")
    L.append(f"- Years with outcomes: {', '.join(a['years_with_outcomes']) or 'none'} "
             f"({'meets' if a['meets_min_years'] else 'does NOT meet'} the {MIN_YEARS_WITH_OUTCOMES}-year target)")
    L.append(f"- GMP coverage of listed IPOs: {a['gmp_coverage_pct']}% -> "
             + ("enough to also train a GMP model" if a["gmp_sufficient_for_gmp_model"]
                else "too sparse for a GMP model; listing gain will be the only target, GMP used where present"))
    if r["outcomes_per_year"]:
        L.append("\n| Year | Mainboard | SME |\n|---|---|---|")
        for y, c in r["outcomes_per_year"].items():
            L.append(f"| {y} | {c.get('MAINBOARD', 0)} | {c.get('SME', 0)} |")
    L.append("\n## Missing values (listed IPOs)\n\n| Field | Missing | % |\n|---|---|---|")
    for f, m in r["missing_values_listed_ipos"].items():
        if m["missing"]:
            L.append(f"| {f} | {m['missing']} | {m['pct']} |")
    cov = r["coverage"]
    L.append("\n## Coverage gaps\n")
    for key in ("listed_without_outcome", "with_outcome_without_subscription",
                "with_outcome_without_final_day_subscription"):
        items = cov[key]
        L.append(f"- **{key.replace('_', ' ')}:** {len(items)}" + "".join(f"\n  - {x}" for x in items[:50]))
    L.append(f"- **with outcome without GMP:** {cov['with_outcome_without_gmp']}")
    L.append(f"- **with outcome without anchor data:** {cov['with_outcome_without_anchor_data']}")
    for title, key, fmt in (("Outliers (review, not removed)", "outliers",
                             lambda x: f"{x['ipo']}: {x['field']} = {x['value']}" + (f" ({x['note']})" if x.get('note') else "")),
                            ("Date inconsistencies", "date_inconsistencies", lambda x: f"{x['ipo']}: {x['issue']}"),
                            ("Possible duplicates", "possible_duplicates", lambda x: f"{x['reason']}: {' / '.join(x['ipos'])}")):
        L.append(f"\n## {title} ({len(r[key])})\n")
        L += [f"- {fmt(x)}" for x in r[key][:200]] or ["None."]
    return "\n".join(L) + "\n"
