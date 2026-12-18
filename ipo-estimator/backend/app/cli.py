"""Command line: python -m app.cli <command>"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .config import get_app_config, get_settings


def _http():
    from .adapters.http import PoliteHttpClient
    return PoliteHttpClient(get_app_config().http)


def cmd_discover(_: argparse.Namespace) -> int:
    from .db import session_factory
    from .services.discovery import run_discovery
    http = _http()
    try:
        with session_factory()() as s:
            run = run_discovery(s, get_app_config(), http=http)
            print(json.dumps({"status": run.status.value, "error": run.error, "sources": (run.details or {}).get("sources")}, indent=2))
            return 0 if run.status.value != "FAILED" else 1
    finally:
        http.close()


def cmd_validate_csv(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone
    from .adapters.manual_csv import parse_manual_csv
    records, errors = parse_manual_csv(Path(args.path).read_text(encoding="utf-8"), "manual_csv",
                                       datetime.now(timezone.utc))
    print(f"{len(records)} valid rows, {len(errors)} problems")
    for e in errors:
        print(f"  row {e['row']} [{e['column'] or '-'}]: {e['error']}")
    return 1 if errors else 0


def cmd_list(_: argparse.Namespace) -> int:
    from sqlalchemy import select
    from .db import session_factory
    from .models import Ipo
    with session_factory()() as s:
        for i in s.scalars(select(Ipo).order_by(Ipo.open_date)).all():
            band = f"{i.price_band_low}-{i.price_band_high}" if i.price_band_high else "band n/a"
            print(f"{i.id:>4} {i.status.value:<9} {(i.board.value if i.board else '?'):<9} "
                  f"{i.open_date or 'TBA'} -> {i.close_date or 'TBA'}  {band:<14} {i.company_name}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    from .db import session_factory
    from .importers import import_csv
    text = Path(args.path).read_text(encoding="utf-8")
    with session_factory()() as s:
        res = import_csv(s, args.kind, text, get_app_config(), strict=args.strict)
    print(f"{args.kind}: {res.rows_read} rows read, {res.imported} new, {res.updated} updated, "
          f"{len(res.errors)} problems, {'committed' if res.committed else 'NOTHING IMPORTED'}")
    for e in res.errors[:100]:
        print(f"  row {e['row']} [{e['column'] or '-'}]: {e['error']}")
    if len(res.errors) > 100:
        print(f"  ... {len(res.errors) - 100} more (see job_runs.details)")
    return 0 if res.committed and not res.errors else 1


def cmd_quality(args: argparse.Namespace) -> int:
    from .db import session_factory
    from .services.quality import build_report, to_markdown
    with session_factory()() as s:
        report = build_report(s)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "quality_report.json").write_text(json.dumps(report, indent=2, default=str))
    (out / "quality_report.md").write_text(to_markdown(report))
    print(to_markdown(report))
    print(f"written to {out}/quality_report.md and .json")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=get_settings().log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="ipo")
    sub = p.add_subparsers(required=True)
    sub.add_parser("discover", help="refresh the upcoming IPO list from enabled sources").set_defaults(fn=cmd_discover)
    v = sub.add_parser("validate-csv", help="check a manual upcoming-IPO CSV without importing")
    v.add_argument("path")
    v.set_defaults(fn=cmd_validate_csv)
    sub.add_parser("list", help="print IPOs in the database").set_defaults(fn=cmd_list)
    from .importers import KINDS
    im = sub.add_parser("import", help="import a historical CSV (ipos first, then the rest)")
    im.add_argument("kind", choices=KINDS)
    im.add_argument("path")
    im.add_argument("--strict", action="store_true", help="reject the whole file if any row is bad")
    im.set_defaults(fn=cmd_import)
    q = sub.add_parser("quality-report", help="write the data quality report")
    q.add_argument("--out", default="./data/reports")
    q.set_defaults(fn=cmd_quality)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
