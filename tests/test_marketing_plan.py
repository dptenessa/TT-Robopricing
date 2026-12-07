import json
import sys
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'automation'))
from market_insights import _marketing_plan_html, _marketing_plan_payload


class MarketingPlanTest(unittest.TestCase):
    def test_payload_uses_four_months_names_and_fresh_sales_led_pack(self):
        primary = {
            'Plan': 'Unlimited',
            'Days': 10,
            'ProductCandidate': 'Unlimited 10 days',
            'SkuSalesUnits': 12,
            'CurrentPrice': 20.0,
            'BenchmarkPrice': 18.0,
            'GapPct': 1 / 9,
            'ProposedPrice': 14.0,
            'DiscountPct': 0.30,
            'Currency': 'USD',
        }
        risky_primary = {
            'Plan': 'Standard',
            'Days': 15,
            'ProductCandidate': 'Standard 15 days',
            'SkuSalesUnits': 8,
            'CurrentPrice': 18.0,
            'BenchmarkPrice': 22.0,
            'GapPct': -0.18,
            'Currency': 'USD',
        }
        row = {
            'Origin': 'US',
            'OriginName': 'United States',
            'DestinationISO': 'JP',
            'Country': 'Japan',
            'PlanningMonth': '2026-12',
            'ProfileScores': {'conservative': 72.5, 'balanced': 72.5, 'exploratory': 84.0},
            'CampaignPriorityScore': 72.5,
            'SalesUnits': 20,
            'SalesAsOf': '2026-12-11',
            'ProductChoicesByProfile': {
                'conservative': {'primary': primary},
                'balanced': {'primary': primary},
                'exploratory': {'primary': risky_primary},
            },
        }

        payload = _marketing_plan_payload(
            pd.DataFrame([row]),
            {'JP': 'Japan'},
            date(2026, 12, 12),
        )

        self.assertEqual(
            [month['key'] for month in payload['months']],
            ['2026-12', '2027-01', '2027-02', '2027-03'],
        )
        self.assertEqual(payload['origins'], [{'code': 'US', 'name': 'United States'}])
        self.assertEqual(payload['routes'][0]['destination_name'], 'Japan')
        self.assertEqual(payload['routes'][0]['pack'], 'Unlimited 10 days')
        self.assertEqual(payload['routes'][0]['plan'], 'Unlimited')
        self.assertEqual(payload['routes'][0]['duration_days'], 10)
        self.assertEqual(payload['routes'][0]['pack_sales'], 12)
        self.assertAlmostEqual(payload['routes'][0]['gap_pct'], 1 / 9)
        self.assertEqual(
            payload['routes'][0]['profile_scores'],
            {'conservative': 72.5, 'balanced': 72.5, 'exploratory': 84.0},
        )
        self.assertEqual(payload['routes'][0]['profiles']['exploratory']['pack'], 'Standard 15 days')
        self.assertEqual(payload['routes'][0]['profiles']['exploratory']['duration_days'], 15)
        self.assertEqual(payload['routes'][0]['profiles']['exploratory']['pack_sales'], 8)
        self.assertNotIn('suggested_offer', payload['routes'][0])
        self.assertNotIn('proposed_price', payload['routes'][0])

        row['SalesAsOf'] = '2026-11-27'
        stale_payload = _marketing_plan_payload(
            pd.DataFrame([row]),
            {'JP': 'Japan'},
            date(2026, 12, 12),
        )
        self.assertIsNone(stale_payload['routes'][0]['pack_sales'])
        self.assertIsNone(stale_payload['routes'][0]['route_sales'])

    def test_html_embeds_data_safely_and_exposes_export_and_aggregation_controls(self):
        row = {
            'Origin': 'DE',
            'OriginName': 'Germany',
            'DestinationISO': 'JP',
            'Country': '</script><script>alert(1)</script>',
            'PlanningMonth': '2026-11',
            'ProfileScores': {'balanced': 50},
            'SalesUnits': 5,
            'ProductChoicesByProfile': {'balanced': {'primary': {
                'ProductCandidate': 'Standard 10 days',
                'Currency': 'EUR',
                'CurrentPrice': 10,
                'BenchmarkPrice': 11,
            }}},
        }

        html = _marketing_plan_html(pd.DataFrame([row]), as_of=date(2026, 11, 25))
        embedded = html.split('id="marketing-plan-data">', 1)[1].split('</script>', 1)[0]
        payload = json.loads(embedded)

        self.assertEqual(payload['routes'][0]['destination_name'], '</script><script>alert(1)</script>')
        self.assertNotIn('</script><script>alert(1)</script>', embedded)
        self.assertIn('marketing-aggregate', html)
        self.assertIn('marketing-export-csv', html)
        self.assertIn('marketing-print', html)
        self.assertIn('marketing-offer', html)
        self.assertIn('marketing-global-offer', html)
        self.assertIn('id="marketing-profile"', html)
        self.assertIn('value="conservative">Sales-led', html)
        self.assertIn('value="exploratory">Risky · demand-led', html)
        self.assertIn('profilePriority(route)>=data.minimum_priority', html)
        self.assertIn('profileSelect.addEventListener(\'change\',render)', html)
        self.assertNotIn('function addOfferEditor', html)
        top_opportunity = html.split('function addOpportunity(parent,route){', 1)[1].split(
            'function renderAggregate(){', 1
        )[0]
        self.assertNotIn('route.pack', top_opportunity)
        self.assertNotIn('route.gap_pct', top_opportunity)
        self.assertIn('route.origin_name', html)
        self.assertIn("'N/A vs competitor benchmark'", html)
        self.assertIn("' days':'", html)

    def test_empty_plan_still_has_current_and_forward_months(self):
        payload = _marketing_plan_payload(pd.DataFrame(), as_of=date(2026, 11, 25))

        self.assertEqual(len(payload['months']), 4)
        self.assertEqual(payload['origins'], [])
        self.assertEqual(payload['routes'], [])


if __name__ == '__main__':
    unittest.main()
