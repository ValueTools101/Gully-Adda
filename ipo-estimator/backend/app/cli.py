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


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=get_settings().log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="ipo")
    sub = p.add_subparsers(required=True)
    sub.add_parser("discover", help="refresh the upcoming IPO list from enabled sources").set_defaults(fn=cmd_discover)
    v = sub.add_parser("validate-csv", help="check a manual upcoming-IPO CSV without importing")
    v.add_argument("path")
    v.set_defaults(fn=cmd_validate_csv)
    sub.add_parser("list", help="print IPOs in the database").set_defaults(fn=cmd_list)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
