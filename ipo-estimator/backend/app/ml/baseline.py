"""First, deliberately simple listing-gain model (mainboard only).

Candidates, all judged by the same walk-forward backtest (each past IPO is predicted using
only IPOs that listed strictly before it, never shuffled):

  recent_avg     average listing gain of the previous 10 listings (the naive baseline)
  gmp_only       "listing gain = last reported GMP %" (the grey market's own guess)
  sub_ridge      gain ~ log(1 + total subscription)
  gmp_sub_ridge  gain ~ GMP % + log(1 + total subscription)

The candidate with the lowest backtest MAE is used. Intervals are split-conformal: the 80th
percentile of that candidate's own absolute walk-forward errors. Features are taken strictly
before listing day (00:00 IST), so nothing from listing day can leak in.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Board, Estimate, GmpObservation, Ipo, IpoStatus, ListingOutcome, ModelRun, SubscriptionSnapshot

IST = timezone(timedelta(hours=5, minutes=30))
MIN_TRAIN = 10
RECENT_N = 10
COVERAGE = 0.80
CANDIDATES = ("recent_avg", "gmp_only", "sub_ridge", "gmp_sub_ridge")
NEEDS = {"recent_avg": (), "gmp_only": ("gmp_pct",), "sub_ridge": ("sub",), "gmp_sub_ridge": ("gmp_pct", "sub")}
LABEL = {"recent_avg": "Average of the last 10 listings", "gmp_only": "Last reported GMP taken as-is",
         "sub_ridge": "Subscription-only regression", "gmp_sub_ridge": "GMP + subscription regression"}


def listing_cutoff(d: date) -> datetime:
    """Start of listing day in IST, as UTC. Anything at or after this is listing-day data."""
    return datetime.combine(d, time(0, 0), IST).astimezone(timezone.utc)


def _price(ipo: Ipo) -> float | None:
    return ipo.issue_price or ipo.price_band_high


def latest_inputs(session: Session, ipo: Ipo, before: datetime | None) -> dict:
    """Latest GMP % and total subscription known before `before` (None = no limit), with provenance."""
    q = select(GmpObservation).where(GmpObservation.ipo_id == ipo.id)
    if before is not None:
        q = q.where(GmpObservation.observed_at < before)
    g = session.scalars(q.order_by(GmpObservation.observed_at.desc()).limit(1)).first()
    gmp_pct = None
    if g is not None:
        gmp_pct = g.gmp_pct if g.gmp_pct is not None else (
            g.gmp_rs / _price(ipo) * 100 if g.gmp_rs is not None and _price(ipo) else None)
    qs = select(SubscriptionSnapshot).where(SubscriptionSnapshot.ipo_id == ipo.id, SubscriptionSnapshot.category == "TOTAL",
                                            SubscriptionSnapshot.times_subscribed.is_not(None))
    subs = [s for s in session.scalars(qs).all() if before is None or (s.as_of or s.captured_at) < before]
    s = max(subs, key=lambda s: s.as_of or s.captured_at, default=None)
    return {
        "gmp_pct": None if gmp_pct is None else round(gmp_pct, 2),
        "gmp_at": g.observed_at.isoformat() if g else None, "gmp_source": g.source if g else None,
        "sub": s.times_subscribed if s else None,
        "sub_at": (s.as_of or s.captured_at).isoformat() if s else None, "sub_source": s.source if s else None,
    }


def training_rows(session: Session, board: Board = Board.MAINBOARD) -> list[dict]:
    rows = []
    q = (select(Ipo, ListingOutcome).join(ListingOutcome, ListingOutcome.ipo_id == Ipo.id)
         .where(Ipo.board == board, ListingOutcome.listing_gain_pct.is_not(None)))
    for ipo, out in session.execute(q).all():
        ld = out.listing_date or ipo.listing_date
        if ld is None:
            continue
        r = {"ipo_id": ipo.id, "name": ipo.company_name, "listing_date": ld, "y": out.listing_gain_pct}
        r.update(latest_inputs(session, ipo, listing_cutoff(ld)))
        rows.append(r)
    return sorted(rows, key=lambda r: (r["listing_date"], r["ipo_id"]))


def _x(cand: str, r: dict) -> list[float]:
    if cand == "sub_ridge":
        return [math.log1p(r["sub"])]
    if cand == "gmp_sub_ridge":
        return [r["gmp_pct"], math.log1p(r["sub"])]
    return []


def _usable(cand: str, r: dict) -> bool:
    return all(r.get(k) is not None for k in NEEDS[cand])


@dataclass
class Fitted:
    cand: str
    n: int
    mean: float = 0.0
    coef: list[float] = field(default_factory=list)
    x_mean: list[float] = field(default_factory=list)
    x_std: list[float] = field(default_factory=list)


def fit(cand: str, train: list[dict], lam: float = 1.0) -> Fitted | None:
    tr = [r for r in train if _usable(cand, r)]
    if cand == "recent_avg":
        tr = train[-RECENT_N:]
        return Fitted(cand, len(tr), mean=float(np.mean([r["y"] for r in tr]))) if len(tr) >= 3 else None
    if len(tr) < MIN_TRAIN:
        return None
    if cand == "gmp_only":
        return Fitted(cand, len(tr))
    X = np.array([_x(cand, r) for r in tr], dtype=float)
    y = np.array([r["y"] for r in tr], dtype=float)
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1.0
    Z = (X - mu) / sd
    # ridge on standardised features, intercept unpenalised (centre y)
    coef = np.linalg.solve(Z.T @ Z + lam * np.eye(Z.shape[1]), Z.T @ (y - y.mean()))
    return Fitted(cand, len(tr), mean=float(y.mean()), coef=coef.tolist(), x_mean=mu.tolist(), x_std=sd.tolist())


def predict(f: Fitted, r: dict) -> float | None:
    if not _usable(f.cand, r):
        return None
    if f.cand == "gmp_only":
        return float(r["gmp_pct"])
    if f.cand == "recent_avg":
        return f.mean
    z = (np.array(_x(f.cand, r)) - np.array(f.x_mean)) / np.array(f.x_std)
    return float(f.mean + z @ np.array(f.coef))


def drivers(f: Fitted, r: dict) -> list[dict]:
    """Plain-language contribution of each input, relative to the average training IPO."""
    if f.cand == "recent_avg":
        return [{"text": f"Average listing gain of the last {f.n} mainboard listings", "points": round(f.mean, 1)}]
    if f.cand == "gmp_only":
        return [{"text": "Last reported grey market premium, taken as-is", "points": round(r["gmp_pct"], 1)}]
    out = [{"text": f"Starting point: average listing gain of the {f.n} past IPOs the model learned from",
            "points": round(f.mean, 1)}]
    names = {"sub_ridge": ["subscription"], "gmp_sub_ridge": ["GMP", "subscription"]}[f.cand]
    for name, x, mu, sd, b in zip(names, _x(f.cand, r), f.x_mean, f.x_std, f.coef):
        pts = (x - mu) / sd * b
        if name == "GMP":
            desc = f"Grey market premium of {r['gmp_pct']:.1f}%"
        else:
            desc = f"Subscription of {r['sub']:.2f}x (typical here: {math.expm1(mu):.1f}x)"
        out.append({"text": f"{desc} {'adds' if pts >= 0 else 'takes off'} {abs(pts):.1f} points", "points": round(pts, 1)})
    return out


def walk_forward(rows: list[dict]) -> dict:
    """Predict each row from strictly earlier listings only. Returns per-candidate predictions."""
    preds: dict[str, dict[int, float]] = {c: {} for c in CANDIDATES}
    for i, r in enumerate(rows):
        train = [t for t in rows[:i] if t["listing_date"] < r["listing_date"]]
        for c in CANDIDATES:
            f = fit(c, train)
            if f is not None and len(train) >= MIN_TRAIN:
                p = predict(f, r)
                if p is not None:
                    preds[c][r["ipo_id"]] = p
    return preds


def _metrics(pairs: list[tuple[float, float]]) -> dict:
    if not pairs:
        return {"n": 0}
    p = np.array([a for a, _ in pairs]); y = np.array([b for _, b in pairs])
    return {"n": len(pairs), "mae": round(float(np.mean(np.abs(p - y))), 2),
            "rmse": round(float(np.sqrt(np.mean((p - y) ** 2))), 2),
            "direction_acc": round(float(np.mean((p > 0) == (y > 0))), 3)}


def backtest(rows: list[dict]) -> dict:
    preds = walk_forward(rows)
    y = {r["ipo_id"]: r["y"] for r in rows}
    common = set.intersection(*(set(preds[c]) for c in CANDIDATES)) if all(preds.values()) else set()
    res = {"common_n": len(common), "candidates": {}, "preds": {c: {str(k): round(v, 2) for k, v in preds[c].items()}
                                                                 for c in CANDIDATES}}
    for c in CANDIDATES:
        own = sorted(preds[c].items(), key=lambda kv: [r["ipo_id"] for r in rows].index(kv[0]))
        errs, cover = [], []
        for k, p in own:   # conformal: interval from errors on strictly earlier test points
            if len(errs) >= 5:
                q = float(np.quantile(errs, COVERAGE))
                cover.append(abs(y[k] - p) <= q)
            errs.append(abs(y[k] - p))
        res["candidates"][c] = {
            "label": LABEL[c],
            "common": _metrics([(preds[c][k], y[k]) for k in common]),
            "own": _metrics([(p, y[k]) for k, p in own]),
            "q80": round(float(np.quantile(errs, COVERAGE)), 2) if len(errs) >= 5 else None,
            "coverage": round(float(np.mean(cover)), 3) if cover else None, "coverage_n": len(cover)}
    return res


def train(session: Session, now: datetime | None = None) -> ModelRun:
    now = now or datetime.now(timezone.utc)
    rows = training_rows(session)
    bt = backtest(rows)
    cands = bt["candidates"]
    scored = [c for c in CANDIDATES if cands[c]["common"].get("n", 0) >= 5]
    chosen = min(scored, key=lambda c: cands[c]["common"]["mae"]) if scored else "recent_avg"
    base = cands["recent_avg"]["common"].get("mae")
    beats = bool(scored) and chosen != "recent_avg" and cands[chosen]["common"]["mae"] < base
    params = {}
    for c in CANDIDATES:
        f = fit(c, rows)
        params[c] = None if f is None else {**f.__dict__, "q80": cands[c]["q80"]}
    params["ranges"] = {k: [min(v), max(v)] for k in ("sub", "gmp_pct")
                        if (v := [r[k] for r in rows if r[k] is not None])}
    note = (f"{len(rows)} past mainboard listings with an outcome; {bt['common_n']} could be scored by every candidate. "
            f"Chosen: {LABEL[chosen]}.")
    if chosen == "gmp_only":
        note += " No model beat simply reading the last reported GMP."
    elif not beats:
        note += " Nothing beat the naive baseline."
    for old in session.scalars(select(ModelRun).where(ModelRun.active.is_(True))):
        old.active = False
    run = ModelRun(version=now.strftime("v%Y%m%d-%H%M%S"), trained_at=now, n_train=len(rows), chosen=chosen,
                   metrics_json=json.dumps(bt), params_json=json.dumps(params), beats_baseline=beats, active=True, note=note)
    session.add(run)
    session.commit()
    return run


def active_run(session: Session) -> ModelRun | None:
    return session.scalars(select(ModelRun).where(ModelRun.active.is_(True)).order_by(ModelRun.trained_at.desc())).first()


def _fitted(params: dict, cand: str) -> Fitted | None:
    p = params.get(cand)
    if not p:
        return None
    return Fitted(**{k: v for k, v in p.items() if k != "q80"})


def _confidence(width: float, stage: str) -> str:
    level = 2 if width <= 15 else 1 if width <= 30 else 0
    if stage != "AFTER_CLOSE":
        level = max(0, level - 1)
    return ("LOW", "MEDIUM", "HIGH")[level]


def estimate_one(session: Session, ipo: Ipo, run: ModelRun, now: datetime) -> dict:
    """Best available estimate for one not-yet-listed IPO. Falls back to simpler candidates
    when the chosen one's inputs are missing, and says so."""
    if ipo.board != Board.MAINBOARD:
        return {"skip": "SME IPOs are not estimated yet: no SME listing history has been loaded."}
    if any(w in ipo.company_name.lower().split() for w in ("invit", "reit")) or "trust" in ipo.company_name.lower():
        return {"skip": "InvITs and REITs trade like yield products; the model learned only from company IPOs."}
    if _price(ipo) is None:
        return {"skip": "Price band not announced yet."}
    params = json.loads(run.params_json)
    inp = latest_inputs(session, ipo, None)
    today = now.astimezone(IST).date()
    if ipo.close_date is not None and today > ipo.close_date:
        stage = "AFTER_CLOSE"
    elif inp["sub"] is not None or (ipo.open_date is not None and today >= ipo.open_date):
        stage = "DURING_BIDDING"
    else:
        stage = "PRE_OPEN"
    order = [run.chosen] + [c for c in ("gmp_sub_ridge", "gmp_only", "sub_ridge", "recent_avg") if c != run.chosen]
    for c in order:
        f = _fitted(params, c)
        q = (params.get(c) or {}).get("q80")
        if f is None or q is None or not _usable(c, inp):
            continue
        g = predict(f, inp)
        price = _price(ipo)
        note = None
        if c != run.chosen:
            note = f"Inputs for the chosen model ({LABEL[run.chosen]}) are missing, so this uses: {LABEL[c]}."
        if stage == "DURING_BIDDING":
            note = (note + " " if note else "") + "Bidding is still open, so inputs will change; the model learned from final figures."
        for k in NEEDS[c]:
            lo, hi = params.get("ranges", {}).get(k, (None, None))
            if lo is not None and not lo <= inp[k] <= hi:
                what = "subscription" if k == "sub" else "GMP"
                note = (note + " " if note else "") + (f"Current {what} ({inp[k]:g}) is outside anything in the history "
                                                       f"({lo:g} to {hi:g}), so treat this as a rough extrapolation.")
                q *= 1.5
        return {"stage": stage, "cand": c, "gain": round(g, 1), "low": round(g - q, 1), "high": round(g + q, 1),
                "gmp_rs": round(g / 100 * price, 1) if price else None, "confidence": _confidence(2 * q, stage),
                "inputs": inp, "drivers": drivers(f, inp), "note": note}
    return {"skip": "Not enough history yet to estimate anything."}


def estimate_all(session: Session, now: datetime | None = None) -> dict:
    """Write a new Estimate for every not-yet-listed IPO whose inputs or model changed."""
    now = now or datetime.now(timezone.utc)
    run = active_run(session)
    if run is None:
        return {"error": "no trained model; run `python -m app.cli train` first"}
    summary = {"written": 0, "unchanged": 0, "skipped": {}}
    for ipo in session.scalars(select(Ipo).where(Ipo.status.in_([IpoStatus.UPCOMING, IpoStatus.OPEN, IpoStatus.CLOSED]))):
        e = estimate_one(session, ipo, run, now)
        if "skip" in e:
            summary["skipped"][ipo.company_name] = e["skip"]
            continue
        last = session.scalars(select(Estimate).where(Estimate.ipo_id == ipo.id).order_by(Estimate.created_at.desc())).first()
        inputs = json.dumps({**e["inputs"], "model": e["cand"]}, sort_keys=True)
        if last and last.model_run_id == run.id and last.inputs_json == inputs:
            summary["unchanged"] += 1
            continue
        session.add(Estimate(ipo_id=ipo.id, model_run_id=run.id, created_at=now, stage=e["stage"], gain_pct=e["gain"],
                             low_pct=e["low"], high_pct=e["high"], gmp_rs=e["gmp_rs"], confidence=e["confidence"],
                             inputs_json=inputs, drivers_json=json.dumps(e["drivers"]), note=e["note"]))
        summary["written"] += 1
    session.commit()
    return summary
