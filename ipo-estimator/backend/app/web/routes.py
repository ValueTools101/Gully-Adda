"""Family website: server-rendered pages, installable on a phone home screen,
last-viewed pages available offline (static/sw.js)."""
from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from .. import DISCLAIMER
from ..adapters import REGISTRY, load_all
from ..config import get_app_config, get_settings
from ..db import get_session
from ..models import (
    IpoMetric, AnchorInvestor, Board, GmpObservation, Ipo, IpoStatus, ListingOutcome, SubscriptionSnapshot,
)
from ..services.merge import compute_status, field_conflicts, today_ist
from . import auth

IST = ZoneInfo("Asia/Kolkata")
HERE = Path(__file__).parent
TEMPLATES_DIR = Path(__file__).parents[2] / "templates"   # CSV templates
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SUB_ORDER = ["QIB", "NII", "BNII", "SNII", "RETAIL", "EMPLOYEE", "SHAREHOLDER", "TOTAL"]
SessionDep = Annotated[Session, Depends(get_session)]

templates = Jinja2Templates(directory=str(HERE / "templates"))


# ---------------------------------------------------------------------------
# formatting (Indian conventions, IST)
# ---------------------------------------------------------------------------
def _group_in(n: int) -> str:
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts) + "," + tail


def fmt_num(v: Any, decimals: int = 2, trim: bool = False) -> str:
    """Indian digit grouping. trim=True drops a zero fraction (₹410, not ₹410.00)."""
    if v is None:
        return "—"
    v = float(v)
    sign = "−" if v < 0 else ""
    s = f"{abs(v):.{decimals}f}"
    whole, _, frac = s.partition(".")
    if trim and frac and set(frac) == {"0"}:
        frac = ""
    return f"{sign}{_group_in(int(whole))}{'.' + frac if frac else ''}"


def fmt_rs(v: Any, decimals: int = 2) -> str:
    if v is None:
        return "—"
    return f"{'−' if float(v) < 0 else ''}₹{fmt_num(abs(float(v)), decimals, trim=True)}"


def fmt_band(lo: Any, hi: Any) -> str:
    if hi is None and lo is None:
        return "—"
    if lo is None or hi is None or abs(float(lo) - float(hi)) < 0.005:
        return fmt_rs(hi if hi is not None else lo)
    return f"{fmt_rs(lo)} – {fmt_rs(hi)}"


def fmt_cr(v: Any) -> str:
    return "—" if v is None else f"₹{fmt_num(v, 2, trim=True)} Cr"


def fmt_pct(v: Any, sign: bool = True) -> str:
    if v is None:
        return "—"
    out = f"{v:+.2f}%" if sign else f"{v:.2f}%"
    return out.replace("-", "−")


def fmt_date(d: Any) -> str:
    if d is None:
        return "—"
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return d.strftime("%d %b %Y").lstrip("0")


def fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    return dt.astimezone(IST).strftime("%d %b %Y, %H:%M IST").lstrip("0")


def fmt_ago(dt: datetime | None) -> str:
    if dt is None:
        return "never"
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < 90:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 86400 * 2:
        return f"{int(secs // 3600)} h ago"
    return f"{int(secs // 86400)} days ago"


templates.env.filters.update(band=fmt_band, num=fmt_num, rs=fmt_rs, cr=fmt_cr, pct=fmt_pct, d=fmt_date, dt=fmt_dt, ago=fmt_ago)
templates.env.globals.update(DISCLAIMER=DISCLAIMER)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
class LoginRequired(Exception):
    pass


def require_login(request: Request) -> None:
    if not auth.is_logged_in(request):
        raise LoginRequired()


Login = Depends(require_login)


def render(request: Request, name: str, ctx: dict[str, Any] | None = None, status: int = 200) -> HTMLResponse:
    base = {"request": request, "now": datetime.now(timezone.utc), "demo_mode": get_settings().demo_mode,
            "logged_in": auth.is_logged_in(request), "csrf": auth.csrf_token(request) if auth.is_logged_in(request) else ""}
    resp = templates.TemplateResponse(request, name, base | (ctx or {}), status_code=status)
    resp.headers["Cache-Control"] = "private, no-store" if name == "login.html" else "private, max-age=0"
    return resp


def _visible(q):
    return q if get_settings().demo_mode else q.where(Ipo.is_demo.is_(False))


def _stale(ipo: Ipo) -> bool:
    hours = get_app_config().freshness.ipo_list_stale_after_hours
    return ipo.last_seen_at is None or datetime.now(timezone.utc) - ipo.last_seen_at > timedelta(hours=hours)


def _latest_gmp(session: Session, ipo_ids: list[int]) -> dict[int, GmpObservation]:
    out: dict[int, GmpObservation] = {}
    if not ipo_ids:
        return out
    for g in session.scalars(select(GmpObservation).where(GmpObservation.ipo_id.in_(ipo_ids))
                             .order_by(GmpObservation.observed_at)).all():
        out[g.ipo_id] = g
    return out


def _latest_total_sub(session: Session, ipo_ids: list[int]) -> dict[int, SubscriptionSnapshot]:
    out: dict[int, SubscriptionSnapshot] = {}
    if not ipo_ids:
        return out
    for s in session.scalars(select(SubscriptionSnapshot).where(
            SubscriptionSnapshot.ipo_id.in_(ipo_ids), SubscriptionSnapshot.category == "TOTAL")
            .order_by(SubscriptionSnapshot.captured_at)).all():
        out[s.ipo_id] = s
    return out


def _card(ipo: Ipo, gmp: GmpObservation | None, sub: SubscriptionSnapshot | None) -> dict[str, Any]:
    price = ipo.issue_price or ipo.price_band_high
    gmp_pct = None
    if gmp is not None:
        gmp_pct = gmp.gmp_pct if gmp.gmp_pct is not None else (
            gmp.gmp_rs / price * 100 if gmp.gmp_rs is not None and price else None)
    return {
        "ipo": ipo, "status": compute_status(ipo, today_ist()), "stale": _stale(ipo),
        "min_investment": ipo.lot_size * price if ipo.lot_size and price else None,
        "gmp": gmp, "gmp_pct": gmp_pct, "sub": sub,
    }


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
def install(app: FastAPI) -> None:
    settings = get_settings()
    # Without a configured secret, sign with a throwaway key: nobody can log in
    # (the login page explains why), and no forgeable default exists.
    secret = settings.session_secret if not auth.web_configured() else secrets.token_urlsafe(32)
    app.add_middleware(SessionMiddleware, secret_key=secret, session_cookie="ipo_session",
                       max_age=auth.SESSION_DAYS * 86400, same_site="lax", https_only=settings.cookie_secure)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.exception_handler(LoginRequired)
    async def _to_login(request: Request, _: LoginRequired):
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                                "frame-ancestors 'none'; form-action 'self'")
        return resp

    @app.get("/robots.txt", include_in_schema=False)
    def robots() -> Response:
        return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")

    @app.get("/sw.js", include_in_schema=False)
    def service_worker() -> Response:
        r = FileResponse(HERE / "static" / "sw.js", media_type="text/javascript")
        r.headers["Cache-Control"] = "no-cache"
        r.headers["Service-Worker-Allowed"] = "/"
        return r

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest() -> Response:
        return FileResponse(HERE / "static" / "manifest.webmanifest", media_type="application/manifest+json")

    # -- login ------------------------------------------------------------
    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/"):
        return render(request, "login.html", {"next": _safe_next(next), "problem": auth.web_configured()})

    @app.post("/login", response_class=HTMLResponse)
    def login_submit(request: Request, password: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/"):
        problem = auth.web_configured()
        client = auth.client_key(request)
        if problem:
            return render(request, "login.html", {"next": _safe_next(next), "problem": problem}, 503)
        if auth.guard.check(client, password):
            auth.log_in(request)
            return RedirectResponse(_safe_next(next), status_code=303)
        wait = auth.guard.locked_for(client)
        msg = (f"Too many wrong attempts. Try again in {int(wait // 60) + 1} minutes." if wait
               else "Wrong password.")
        return render(request, "login.html", {"next": _safe_next(next), "error": msg}, 401)

    @app.post("/logout")
    def logout(request: Request, csrf: Annotated[str, Form()] = ""):
        auth.check_csrf(request, csrf)
        request.session.clear()
        r = RedirectResponse("/login?logged_out=1", status_code=303)
        r.headers["Clear-Site-Data"] = '"cache", "storage"'
        return r

    # -- dashboard --------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse, dependencies=[Login])
    def dashboard(request: Request, session: SessionDep, board: Board | None = None):
        q = _visible(select(Ipo))
        if board:
            q = q.where(Ipo.board == board)
        ipos = session.scalars(q).all()
        ids = [i.id for i in ipos]
        gmp, sub = _latest_gmp(session, ids), _latest_total_sub(session, ids)
        today = today_ist()
        groups: dict[str, list[dict[str, Any]]] = {"OPEN": [], "UPCOMING": [], "CLOSED": [], "LISTED": []}
        ests = _latest_estimates(session, ids)
        outs = {o.ipo_id: o for o in session.scalars(select(ListingOutcome).where(ListingOutcome.ipo_id.in_(ids)))} if ids else {}
        for ipo in ipos:
            c = _card(ipo, gmp.get(ipo.id), sub.get(ipo.id))
            c["est"] = _estimate_view(ests[ipo.id]) if ipo.id in ests else None
            c["out"] = outs.get(ipo.id)
            st = c["status"].value
            if st == "LISTED" and (ipo.listing_date is None or (today - ipo.listing_date).days > 30):
                continue
            if st in groups:
                groups[st].append(c)
        far = date.max
        groups["OPEN"].sort(key=lambda c: c["ipo"].close_date or far)
        groups["UPCOMING"].sort(key=lambda c: c["ipo"].open_date or far)
        groups["CLOSED"].sort(key=lambda c: c["ipo"].listing_date or far)
        groups["LISTED"].sort(key=lambda c: c["ipo"].listing_date or date.min, reverse=True)
        return render(request, "dashboard.html", {"groups": groups, "board": board.value if board else None})

    # -- detail -----------------------------------------------------------------------
    @app.get("/ipo/{ipo_id}", response_class=HTMLResponse, dependencies=[Login])
    def ipo_detail(request: Request, ipo_id: int, session: SessionDep):
        ipo = session.get(Ipo, ipo_id)
        if ipo is None or (ipo.is_demo and not get_settings().demo_mode):
            raise HTTPException(404, "IPO not found")
        snaps = session.scalars(select(SubscriptionSnapshot).where(SubscriptionSnapshot.ipo_id == ipo.id)
                                .order_by(SubscriptionSnapshot.captured_at)).all()
        times = sorted({s.captured_at for s in snaps})
        sub_rows = [{"at": t, "src": next(s.source for s in snaps if s.captured_at == t),
                     "vals": {s.category: s.times_subscribed for s in snaps if s.captured_at == t}} for t in times]
        cats = [c for c in SUB_ORDER if any(c in r["vals"] for r in sub_rows)]
        gmps = session.scalars(select(GmpObservation).where(GmpObservation.ipo_id == ipo.id)
                               .order_by(GmpObservation.observed_at.desc())).all()
        anchors = session.scalars(select(AnchorInvestor).where(AnchorInvestor.ipo_id == ipo.id)
                                  .order_by(AnchorInvestor.amount_cr.desc().nulls_last())).all()
        outcome = session.scalar(select(ListingOutcome).where(ListingOutcome.ipo_id == ipo.id))
        facts, figures = _metrics_view(session, ipo.id)
        from ..models import Estimate
        history = session.scalars(select(Estimate).where(Estimate.ipo_id == ipo.id).order_by(Estimate.created_at.desc())).all()
        model = _model_view(session)
        skip = None
        if not history and model and outcome is None:
            from ..ml.baseline import estimate_one
            skip = estimate_one(session, ipo, model["run"], datetime.now(timezone.utc)).get("skip")
        latest = {}
        for fs in ipo.field_sources:
            cur = latest.get(fs.field)
            if cur is None or fs.fetched_at > cur.fetched_at:
                latest[fs.field] = fs
        prov = sorted(ipo.field_sources, key=lambda f: (f.field, -get_app_config().source(f.source).priority))
        return render(request, "detail.html", {
            "c": _card(ipo, gmps[0] if gmps else None, None), "ipo": ipo, "sub_rows": sub_rows[::-1],
            "cats": cats, "gmps": gmps, "anchors": anchors, "outcome": outcome, "provenance": prov,
            "conflicts": field_conflicts(ipo), "refs": ipo.source_refs,
            "anchor_total": sum(a.amount_cr or 0 for a in anchors) if anchors else None,
            "facts": facts, "figures": figures,
            "est": _estimate_view(history[0]) if history else None, "history": history, "model": model, "skip": skip,
            "backtest_pred": (model["preds"].get(str(ipo.id)) if model else None),
        })

    # -- past IPOs --------------------------------------------------------------------
    @app.get("/past", response_class=HTMLResponse, dependencies=[Login])
    def past(request: Request, session: SessionDep, board: Board | None = None):
        q = _visible(select(Ipo, ListingOutcome).join(ListingOutcome, ListingOutcome.ipo_id == Ipo.id))
        if board:
            q = q.where(Ipo.board == board)
        rows = session.execute(q.order_by(ListingOutcome.listing_date.desc().nulls_last()).limit(300)).all()
        gmp = _last_gmp_before_listing(session, [i.id for i, _ in rows])
        model = _model_view(session)
        items = []
        for ipo, out in rows:
            g = gmp.get(ipo.id)
            g_pct = None
            if g is not None:
                g_pct = g.gmp_pct if g.gmp_pct is not None else (
                    g.gmp_rs / ipo.issue_price * 100 if g.gmp_rs is not None and ipo.issue_price else None)
            items.append({"ipo": ipo, "out": out, "gmp_pct": g_pct,
                          "pred": model["preds"].get(str(ipo.id)) if model else None})
        gains = [i["out"].listing_gain_pct for i in items if i["out"].listing_gain_pct is not None]
        summary = None
        if gains:
            srt = sorted(gains)
            summary = {"n": len(gains), "positive": sum(g > 0 for g in gains),
                       "median": srt[len(srt) // 2] if len(srt) % 2 else (srt[len(srt) // 2 - 1] + srt[len(srt) // 2]) / 2}
        return render(request, "past.html", {"items": items, "board": board.value if board else None,
                                             "summary": summary, "model": model})

    # -- status -----------------------------------------------------------------------
    @app.get("/status", response_class=HTMLResponse, dependencies=[Login])
    def status(request: Request, session: SessionDep):
        from ..api.main import last_runs
        from ..services.quality import build_report
        load_all()
        cfg = get_app_config()
        srcs = [{"name": n, "adapter": c.adapter or n, "enabled": c.enabled, "priority": c.priority,
                 "url": c.options.get("url"),
                 "terms": REGISTRY[c.adapter or n].terms_note if (c.adapter or n) in REGISTRY else ""}
                for n, c in cfg.sources.items() if (c.adapter or n) in REGISTRY]
        jobs = sorted(last_runs(session).values(), key=lambda j: (j["job"], j["source"] or ""))
        for j in jobs:
            for k in ("last_success", "last_failure"):
                j[k] = fmt_dt(datetime.fromisoformat(j[k])) if j[k] else None
        return render(request, "status.html", {"jobs": jobs, "sources": srcs,
                                               "report": build_report(session), "model": _model_view(session)})

    # -- data: imports and quality ---------------------------------------------------
    @app.get("/data", response_class=HTMLResponse, dependencies=[Login])
    def data_page(request: Request, session: SessionDep):
        from ..importers import KINDS
        from ..services.quality import build_report
        return render(request, "data.html", {"kinds": KINDS, "templates": _template_files(),
                                             "report": build_report(session), "result": None})

    @app.post("/data/import", response_class=HTMLResponse, dependencies=[Login])
    async def data_import(request: Request, session: SessionDep, kind: Annotated[str, Form()],
                          file: Annotated[UploadFile, File()], csrf: Annotated[str, Form()] = "",
                          strict: Annotated[bool, Form()] = False):
        from ..importers import KINDS, import_csv
        from ..services.quality import build_report
        auth.check_csrf(request, csrf)
        if kind not in KINDS:
            raise HTTPException(400, "unknown import type")
        raw = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "file larger than 10 MB")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(400, "file is not UTF-8 text; save it as 'CSV UTF-8'") from None
        res = import_csv(session, kind, text, get_app_config(), strict=strict)
        return render(request, "data.html", {"kinds": KINDS, "templates": _template_files(),
                                             "report": build_report(session), "result": res,
                                             "filename": file.filename})

    @app.get("/data/templates/{name}", dependencies=[Login])
    def template_file(name: str):
        if name not in _template_files():
            raise HTTPException(404)
        return FileResponse(TEMPLATES_DIR / name, media_type="text/csv", filename=name)


def _template_files() -> list[str]:
    return sorted(p.name for p in TEMPLATES_DIR.glob("*.csv"))


def _safe_next(n: str) -> str:
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"


def _last_gmp_before_listing(session: Session, ipo_ids: list[int]) -> dict[int, GmpObservation]:
    return _latest_gmp(session, ipo_ids)  # importer and discovery already refuse GMP on/after listing day


def fmt_metric(value: float | None, unit: str) -> str:
    if value is None:
        return "—"
    return {"cr": fmt_cr, "rs": fmt_rs, "pct": lambda v: fmt_pct(v, sign=False),
            "x": lambda v: f"{v:.2f}x", "num": lambda v: fmt_num(v, 0)}.get(unit, fmt_num)(value)


def _period_key(p: str) -> tuple:
    import re
    m = re.search(r"(\d{4})", p)
    year = int(m.group(1)) if m else 0
    sub = 2 if p.startswith("FY") else 1   # full year after its half-year
    return (-year, -sub, p)


CONF_CLASS = {"LOW": "conf-low", "MEDIUM": "conf-med", "HIGH": "conf-high"}
STAGE_LABEL = {"PRE_OPEN": "before bidding", "DURING_BIDDING": "during bidding", "AFTER_CLOSE": "after bidding closed"}


def _latest_estimates(session: Session, ipo_ids: list[int]) -> dict[int, Any]:
    from ..models import Estimate
    out: dict[int, Any] = {}
    if not ipo_ids:
        return out
    for e in session.scalars(select(Estimate).where(Estimate.ipo_id.in_(ipo_ids)).order_by(Estimate.created_at)):
        out[e.ipo_id] = e
    return out


def _model_view(session: Session) -> dict | None:
    import json as _json
    from ..ml.baseline import LABEL, active_run
    run = active_run(session)
    if run is None:
        return None
    bt = _json.loads(run.metrics_json)
    cands = [{"key": k, **v} for k, v in bt["candidates"].items()]
    return {"run": run, "label": LABEL[run.chosen], "cands": cands, "common_n": bt["common_n"],
            "preds": bt["preds"].get(run.chosen, {}), "chosen": bt["candidates"][run.chosen],
            "baseline": bt["candidates"]["recent_avg"], "gmp": bt["candidates"]["gmp_only"]}


def _estimate_view(e) -> dict:
    import json as _json
    inp = _json.loads(e.inputs_json)
    return {"e": e, "inputs": inp, "drivers": _json.loads(e.drivers_json), "conf_class": CONF_CLASS.get(e.confidence, ""),
            "stage": STAGE_LABEL.get(e.stage, e.stage)}


def _metrics_view(session: Session, ipo_id: int):
    """Text facts, and figure groups [{label, period, rows:[...], conflict}] in a stable order."""
    from ..importers import METRICS
    order = {k: i for i, k in enumerate(METRICS)}
    rows = session.scalars(select(IpoMetric).where(IpoMetric.ipo_id == ipo_id)).all()
    facts = sorted((r for r in rows if METRICS.get(r.metric, ("", "text"))[1] == "text"),
                   key=lambda r: (order.get(r.metric, 99), r.source))
    groups: dict[tuple, list[IpoMetric]] = {}
    for r in rows:
        if METRICS.get(r.metric, ("", "text"))[1] != "text":
            groups.setdefault((r.metric, r.period), []).append(r)
    figures = []
    for (metric, period), rs in sorted(groups.items(), key=lambda kv: (order.get(kv[0][0], 99), _period_key(kv[0][1]))):
        label, unit = METRICS[metric]
        vals = [r.value for r in rs if r.value is not None]
        conflict = len(vals) > 1 and (max(vals) - min(vals)) > max(abs(max(vals)) * 0.01, 0.01)
        figures.append({"label": label, "period": period.replace("AS_OF_", "as of "), "conflict": conflict,
                        "rows": [{"value": fmt_metric(r.value, unit), "source": r.source, "url": r.source_url,
                                  "note": r.note, "at": r.observed_at} for r in sorted(rs, key=lambda r: r.source)]})
    return [{"label": METRICS.get(f.metric, (f.metric,))[0], "text": f.text_value, "source": f.source,
             "url": f.source_url, "note": f.note, "at": f.observed_at} for f in facts], figures
