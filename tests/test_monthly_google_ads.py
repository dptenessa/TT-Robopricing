"""Synthetic tests for consolidated Google Ads monthly deliveries."""
import csv
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INTEL = ROOT / "automation" / "intelligence"
sys.path.insert(0, str(INTEL))
from import_monthly_google_ads import import_latest, latest_file, normalize, validate_file

FIELDS = ["origin_country", "original_keyword", "google_normalized_keyword", "extraction_date",
          "avg_volume_last_12_months", "year_month", "search_volume"]


class MonthlyAdsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="monthly-ads-test-")
        self.root = Path(self.tmp.name)
        self.ads = self.root / "inputs" / "google_adwords"
        self.inputs = self.root / "travel_demand"
        self.ads.mkdir(parents=True)
        self.inputs.mkdir(parents=True)
        (self.inputs / "destination_aliases.csv").write_text(
            "destination_iso2,country_name,aliases\nAF,Afghanistan,afghanistan\nJP,Japan,japan\nTR,Turkey,turkey\n"
            "CG,Congo,congo\nCD,Democratic Republic of the Congo,congo\n",
            encoding="utf-8")
        (self.inputs / "origin_market_weights.csv").write_text(
            "origin_iso2,market_weight\nAU,100\nGB,100\nZZ,100\n",
            encoding="utf-8")
        self.db = self.root / "events.db"

    def tearDown(self):
        self.tmp.cleanup()

    def write_delivery(self, stamp, rows, name=None):
        path = self.ads / (name or f"google_adwords_{stamp.replace('-', '')}.csv")
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS, delimiter=";")
            writer.writeheader()
            for origin, original, normalized, avg, month, volume in rows:
                writer.writerow(dict(origin_country=origin, original_keyword=original,
                    google_normalized_keyword=normalized, extraction_date=stamp,
                    avg_volume_last_12_months=avg, year_month=month, search_volume=volume))
        return path

    def rows(self, origin="AU", keyword="flights Japan", normalized="", avg="100"):
        return [(origin, keyword, normalized, avg, "2026-01", "0"),
                (origin, keyword, normalized, avg, "2026-02", ""),
                (origin, keyword, normalized, avg, "2026-04", "40")]

    def import_file(self):
        return import_latest(self.db, self.inputs, self.ads)

    def test_real_sample_format_and_latest_date_selection(self):
        sample = ROOT / "inputs" / "google_adwords" / "google_adwords_20261029.csv"
        extraction, imported, warnings, _, source_origins = validate_file(sample, ROOT / "inputs" / "travel_demand")
        self.assertEqual(extraction, "2026-10-29")
        self.assertTrue(imported)
        self.assertTrue(source_origins)
        self.write_delivery("2026-10-28", self.rows())
        latest = self.write_delivery("2026-10-30", self.rows())
        self.assertEqual(latest_file(self.ads), latest)

    def test_distinct_arabic_keywords_keep_separate_annual_averages(self):
        rows = self.rows("AE", "السفر إلى أرمينيا", "", "100")
        rows += self.rows("AE", "السفر إلى جورجيا", "", "200")
        source = self.write_delivery("2026-10-29", rows)

        _, _, warnings, _, _ = validate_file(source, self.inputs)

        self.assertNotEqual(normalize("السفر إلى أرمينيا"), "")
        self.assertNotEqual(
            normalize("السفر إلى أرمينيا"),
            normalize("السفر إلى جورجيا"),
        )
        self.assertEqual(normalize("Córdoba"), normalize("Cordoba"))
        self.assertFalse(any("Conflicting repeated annual average" in warning for warning in warnings))

    def test_original_keyword_resolves_when_normalized_keyword_is_blank(self):
        source = self.write_delivery("2026-10-29", self.rows("GB", "afghanistan flights"))

        _, accepted, warnings, _, _ = validate_file(source, self.inputs)

        self.assertEqual({row["destination"] for row in accepted}, {"AF"})
        self.assertFalse(any("unmatched destination mapping" in warning for warning in warnings))

    def test_dynamic_origin_uk_mapping_repeated_average_missing_and_zero(self):
        rows = self.rows("UK") + self.rows("ZZ", "holiday Japan", "Japan", "50")
        self.write_delivery("2026-10-29", rows)
        self.import_file()
        with sqlite3.connect(self.db) as db:
            history = db.execute("SELECT origin_iso2,keyword,year,month,monthly_searches,avg_monthly_searches FROM google_ads_keywords ORDER BY origin_iso2,month").fetchall()
            baseline = db.execute("SELECT origin_iso2,baseline_value FROM demand_observations WHERE signal_type='baseline_search' ORDER BY origin_iso2").fetchall()
        self.assertEqual({r[0] for r in history}, {"GB", "ZZ"})
        self.assertEqual(len(history), 6)
        self.assertIn(("GB", "flights Japan", 2026, 1, 0.0, 100.0), history)
        self.assertIn(("GB", "flights Japan", 2026, 2, None, 100.0), history)
        self.assertNotIn(("GB", "flights Japan", 2026, 3, None, 100.0), history)
        self.assertEqual(baseline, [("GB", 100.0), ("ZZ", 50.0)])

    def test_duplicate_observations_are_idempotent_and_conflicts_rejected(self):
        rows = self.rows()
        self.write_delivery("2026-10-29", rows + [rows[0]])
        self.import_file()
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_ads_keywords").fetchone()[0], 3)
        self.import_file()
        bad = self.rows() + [("AU", "flights Japan", "", "100", "2026-01", "99")]
        self.write_delivery("2026-10-30", bad)
        with self.assertRaisesRegex(ValueError, "Conflicting duplicate"):
            self.import_file()
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_ads_keywords").fetchone()[0], 3)

    def test_normalized_collision_dedupes_identical_and_excludes_conflicts(self):
        base = [("AU", "flights Japan", "Japan flights", "100", m, v) for _, _, _, _, m, v in self.rows()]
        collision = [("AU", "Japan flights", "Japan flights", "100", m, v) for _, _, _, _, m, v in base]
        self.write_delivery("2026-10-29", base + collision)
        self.import_file()
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_ads_keywords").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT baseline_value FROM demand_observations").fetchone()[0], 100)
        self.root = Path(self.tmp.name)  # retain the same fixture, issue a new dated revision
        bad_collision = [("AU", "Japan flights", "Japan flights", "130", m, v) for _, _, _, _, m, v in base]
        self.write_delivery("2026-10-30", base + bad_collision)
        result = self.import_file()
        self.assertTrue(any("conflicting metrics" in warning for warning in result["warnings"]))
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_ads_keywords WHERE observed_date='2026-10-30'").fetchone()[0], 0)

    def test_unmatched_ambiguous_latest_invalid_and_history_preservation(self):
        first = self.rows("UK") + self.rows("ZZ", "unknown destination", "", "30")
        self.write_delivery("2026-10-29", first)
        result = self.import_file()
        self.assertTrue(any("unmatched" in warning for warning in result["warnings"]))
        later = self.rows("AU", "holiday Congo", "", "20") + self.rows("AU", "holiday nowhere", "", "10")
        self.write_delivery("2026-10-30", later)
        result = self.import_file()
        self.assertTrue(any("ambiguous" in warning for warning in result["warnings"]))
        with sqlite3.connect(self.db) as db:
            self.assertGreater(db.execute("SELECT COUNT(*) FROM google_ads_keywords WHERE origin_iso2='GB'").fetchone()[0], 0)
            old_count = db.execute("SELECT COUNT(*) FROM google_ads_keywords").fetchone()[0]
        invalid = self.write_delivery("2026-10-30", self.rows())
        text = invalid.read_text(encoding="utf-8").replace("2026-10-30", "2026-10-29")
        invalid.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "disagrees"):
            self.import_file()
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_ads_keywords").fetchone()[0], old_count)

    def test_new_delivery_keeps_absent_origin_history_and_same_date_rewrite_rejected(self):
        original = self.rows("GB") + self.rows("ZZ", "holiday Japan", "", "50")
        path = self.write_delivery("2026-10-29", original)
        self.import_file()
        self.write_delivery("2026-10-30", self.rows("GB"))
        self.import_file()
        with sqlite3.connect(self.db) as db:
            self.assertGreater(db.execute("SELECT COUNT(*) FROM google_ads_keywords WHERE origin_iso2='ZZ'").fetchone()[0], 0)
        # An already imported extraction cannot be silently rewritten in place.
        (self.ads / "google_adwords_20261030.csv").unlink()
        path.write_text(path.read_text(encoding="utf-8").replace(";100;", ";101;"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed after import"):
            self.import_file()

    def test_retention_keeps_monthly_ads_observations(self):
        self.write_delivery("2026-10-29", self.rows())
        self.import_file()
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO demand_observations VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("2026-01-01", "AU", "JP", "search_momentum", 10, None, 10, "Google Trends", .5, "{}"))
        sys.path.insert(0, str(ROOT / "automation"))
        from intelligence_maintenance import clean_database
        clean_database(self.db, self.root / "retention-backup.db", as_of=__import__('datetime').date(2027, 1, 1))
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_ads_keywords").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM demand_observations WHERE source='Google Ads Monthly File'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM demand_observations WHERE source='Google Trends'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
