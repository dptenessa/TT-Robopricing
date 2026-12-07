"""Import the latest consolidated monthly Google Ads file into Intelligence.

Place google_adwords_YYYYMMDD.csv in project-root inputs/google_adwords/. The
destination aliases are read from project-root inputs/travel_demand/.
"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
INTELLIGENCE = ROOT / "automation" / "intelligence"
sys.path.insert(0, str(INTELLIGENCE))
from import_monthly_google_ads import import_latest

if __name__ == "__main__":
    import_latest(
        INTELLIGENCE / "events.db",
        ROOT / "inputs" / "travel_demand",
        ROOT / "inputs" / "google_adwords",
        ROOT / "START_HERE" / "google_ads_keywords" / "keyword_destination_map.csv",
    )
