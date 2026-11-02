"""Compatibility entry point for the consolidated monthly Google Ads file."""
from __future__ import annotations

import argparse
from pathlib import Path

from import_monthly_google_ads import import_latest

ROOT = Path(__file__).resolve().parents[2]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Import the latest consolidated monthly Google Ads CSV")
    parser.add_argument("--database", type=Path, default=Path(__file__).resolve().parent / "events.db")
    parser.add_argument("--input-dir", type=Path, default=Path(__file__).resolve().parent / "inputs" / "travel_demand")
    parser.add_argument("--ads-dir", type=Path, default=ROOT / "inputs" / "google_adwords")
    parser.add_argument("--keyword-map", type=Path,
                        default=ROOT / "START_HERE" / "google_ads_keywords" / "keyword_destination_map.csv")
    args = parser.parse_args(argv)
    return 0 if import_latest(args.database, args.input_dir, args.ads_dir,
                              args.keyword_map if args.keyword_map.is_file() else None) is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
