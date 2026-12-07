import sys
import unittest
from pathlib import Path
from datetime import date
import json
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'automation'))
from market_insights import _campaign_briefs_html, _campaign_product_choices


def product(plan, days, gap):
    result = {
        'Plan': plan,
        'Days': days,
        'ProductCandidate': f'{plan} {days} days',
        'GapPct': gap,
        'CompetitiveScore': 90,
        'ProposedPrice': 10.0,
        'DiscountPct': 0.0,
        'Currency': 'USD',
        'PriceEligible': True,
        'PriceBlockReason': '',
    }
    result.update({
        'GB': 2,
        'CurrentPrice': 10.0,
        'CostFloor': 3.0,
        'BenchmarkPrice': 10.0 / (1 + gap),
        'BenchmarkMethod': 'comparable pack',
        'PriceRoomPct': 0.7,
        'ProposedRoomPct': 0.7,
        'CountryMovement': {},
        'CompetitorMovement28d': None,
        'RaisedProviders': '',
        'PackMovementEvidence': {},
        'ComparableOffers': [],
        'ExistingPromo': False,
    })
    return result


class CampaignProductChoicesTest(unittest.TestCase):
    def setUp(self):
        self.options = [
            product('Standard', 7, -0.20),
            product('Max', 30, 0.02),
            product('Standard', 15, -0.149),
        ]

    def test_sales_led_primary_and_competitive_secondary(self):
        choices = _campaign_product_choices(
            self.options,
            {('Standard', 7): 12, ('Max', 30): 40, ('Standard', 15): 2},
            {('Standard', 7): 100, ('Max', 30): 5, ('Standard', 15): 50},
            route_units=60,
            sales_fresh=True,
        )

        for profile in ('conservative', 'balanced'):
            self.assertEqual(choices[profile]['primary']['ProductCandidate'], 'Max 30 days')
            self.assertEqual(choices[profile]['secondary']['ProductCandidate'], 'Standard 7 days')
        self.assertEqual(choices['exploratory']['primary']['ProductCandidate'], 'Max 30 days')
        self.assertEqual(choices['exploratory']['secondary']['ProductCandidate'], 'Standard 7 days')

    def test_unsafe_best_seller_stays_primary_and_safe_alternative_is_separate(self):
        unsafe_best_seller = product('Unlimited', 10, 0.05)
        unsafe_best_seller.update({
            'ProposedPrice': None,
            'PriceEligible': False,
            'PriceBlockReason': 'Current net price is below the cost floor',
        })
        safe_alternative = product('Standard', 30, -0.02)
        choices = _campaign_product_choices(
            [unsafe_best_seller, safe_alternative],
            {('Unlimited', 10): 14, ('Standard', 30): 1},
            {},
            route_units=20,
            sales_fresh=True,
        )

        for profile in ('conservative', 'balanced'):
            self.assertEqual(choices[profile]['primary']['ProductCandidate'], 'Unlimited 10 days')
            self.assertFalse(choices[profile]['primary']['PriceEligible'])
            self.assertEqual(choices[profile]['secondary']['ProductCandidate'], 'Standard 30 days')
            self.assertEqual(choices[profile]['secondary_basis'], 'price_safe')

    def test_risk_profile_promotes_competitive_alternative_only_below_sales_cutoff(self):
        choices = _campaign_product_choices(
            self.options,
            {('Standard', 7): 2, ('Max', 30): 3},
            {},
            route_units=9,
            sales_fresh=True,
        )
        self.assertEqual(choices['balanced']['primary']['ProductCandidate'], 'Max 30 days')
        self.assertEqual(choices['exploratory']['primary']['ProductCandidate'], 'Standard 7 days')
        self.assertEqual(choices['exploratory']['secondary']['ProductCandidate'], 'Max 30 days')

        choices_at_cutoff = _campaign_product_choices(
            self.options,
            {('Standard', 7): 2, ('Max', 30): 3},
            {},
            route_units=10,
            sales_fresh=True,
        )
        self.assertEqual(choices_at_cutoff['exploratory']['primary']['ProductCandidate'], 'Max 30 days')

    def test_destination_sales_then_competitive_fallback(self):
        destination_choices = _campaign_product_choices(
            self.options, {}, {('Standard', 7): 30, ('Max', 30): 20},
            route_units=0, sales_fresh=True,
        )
        self.assertEqual(destination_choices['balanced']['primary']['ProductCandidate'], 'Standard 7 days')

        price_choices = _campaign_product_choices(
            self.options, {}, {}, route_units=0, sales_fresh=True,
        )
        self.assertEqual(price_choices['balanced']['primary']['ProductCandidate'], 'Standard 7 days')

    def test_stale_sales_do_not_trigger_risk_exception(self):
        choices = _campaign_product_choices(
            self.options,
            {('Standard', 7): 2, ('Max', 30): 3},
            {},
            route_units=0,
            sales_fresh=False,
        )
        self.assertEqual(choices['exploratory']['primary']['ProductCandidate'], 'Standard 7 days')
        self.assertTrue(choices['exploratory']['primary']['ProductSelectionNote'].startswith('No route or destination'))

    def test_competitive_alternative_must_meet_full_advantage_threshold(self):
        options = [product('Standard', 7, 0.0), product('Standard', 15, -0.149)]
        choices = _campaign_product_choices(
            options, {('Standard', 7): 20, ('Standard', 15): 5}, {},
            route_units=25, sales_fresh=True,
        )
        self.assertIsNone(choices['balanced']['secondary'])

        options[1]['GapPct'] = -0.15
        choices = _campaign_product_choices(
            options, {('Standard', 7): 20, ('Standard', 15): 5}, {},
            route_units=25, sales_fresh=True,
        )
        self.assertEqual(choices['balanced']['secondary']['ProductCandidate'], 'Standard 15 days')

    def test_duration_preference_only_breaks_equal_sales(self):
        options = [product('Standard', 30, -0.10), product('Standard', 15, -0.10)]
        choices = _campaign_product_choices(
            options, {('Standard', 30): 10, ('Standard', 15): 10}, {},
            route_units=20, sales_fresh=True,
        )
        self.assertEqual(choices['balanced']['primary']['ProductCandidate'], 'Standard 15 days')

    def test_report_switches_product_and_download_brief_by_profile(self):
        sales_primary = product('Max', 30, 0.02)
        sales_primary.update({
            'SkuSalesUnits': 3,
            'DestinationSkuUnits': 3,
            'ProductSalesBasis': 'route SKU',
            'ProductSelectionNote': 'Selected as the highest-selling eligible package.',
        })
        competitive = product('Standard', 7, -0.20)
        competitive.update({
            'SkuSalesUnits': 2,
            'DestinationSkuUnits': 10,
            'ProductSalesBasis': 'route SKU',
            'ProductSelectionNote': 'Higher-risk choice because it is strongly under benchmark.',
        })
        choices = {
            'conservative': {'primary': sales_primary, 'secondary': competitive},
            'balanced': {'primary': sales_primary, 'secondary': competitive},
            'exploratory': {'primary': competitive, 'secondary': sales_primary},
        }
        row = dict(sales_primary)
        row.update({
            'Origin': 'DE',
            'OriginName': 'Germany',
            'Country': 'Japan',
            'DestinationISO': 'JP',
            'SalesUnits': 9,
            'CampaignPriorityScore': 50,
            'ProfileScores': {'conservative': 48, 'balanced': 50, 'exploratory': 55},
            'PrioritySignals': {'sales': 50, 'ads': 40, 'trends': 30, 'context': 50,
                                'competitive': 90, 'movement': 0, 'room': 70},
            'ProductChoicesByProfile': choices,
            'SalesAsOf': '2026-11-23',
            'ScoreDate': '2026-11-23',
            'Coverage': 70,
            'SimFactor': 1,
            'Why': ['9 completed route units in the last 60 days.',
                    sales_primary['ProductSelectionNote'],
                    'Google Ads baseline 40/100 supports travel-search demand.',
                    'Sales trajectory confirmed.'],
            'EventDetails': [],
            'PlanningNotes': [],
        })

        html = _campaign_briefs_html(pd.DataFrame([row]), 'fixture', as_of=date(2026, 11, 24))
        self.assertIn('data-product-profiles="conservative balanced"', html)
        self.assertIn('data-product-profiles="exploratory"', html)
        self.assertIn('function selectedCampaignBrief', html)
        data = html.split('<script type="application/json" id="campaign-briefs">', 1)[1].split('</script>', 1)[0]
        briefs = json.loads(data)
        self.assertIn('Product: Max 30 days', briefs['campaign-1']['balanced'])
        self.assertIn('Product: Standard 7 days', briefs['campaign-1']['exploratory'])

    def test_report_blocks_price_for_unpriceable_sales_primary(self):
        primary = product('Unlimited', 10, 0.05)
        primary.update({
            'ProposedPrice': None,
            'DiscountPct': None,
            'PriceEligible': False,
            'PriceBlockReason': 'Current net price is below the cost floor',
            'SkuSalesUnits': 14,
            'DestinationSkuUnits': 14,
            'ProductSalesBasis': 'route SKU',
            'ProductSelectionNote': 'Selected as the highest-selling package on this route.',
        })
        alternative = product('Lite', 30, 0.0)
        alternative.update({
            'SkuSalesUnits': 0,
            'DestinationSkuUnits': 1,
            'ProductSalesBasis': 'destination SKU',
            'ProductSelectionNote': 'Price-safe alternative.',
        })
        choices = {
            profile: {'primary': primary, 'secondary': alternative, 'secondary_basis': 'price_safe'}
            for profile in ('conservative', 'balanced', 'exploratory')
        }
        row = dict(primary)
        row.update({
            'Origin': 'US',
            'OriginName': 'United States',
            'Country': 'Japan',
            'DestinationISO': 'JP',
            'SalesUnits': 20,
            'CampaignPriorityScore': 50,
            'ProfileScores': {'conservative': 48, 'balanced': 50, 'exploratory': 55},
            'PrioritySignals': {'sales': 50, 'ads': 40, 'trends': 30, 'context': 50,
                                'competitive': 0, 'movement': 0, 'room': 0},
            'ProductChoicesByProfile': choices,
            'SalesAsOf': '2026-11-23',
            'ScoreDate': '2026-11-23',
            'Coverage': 70,
            'SimFactor': 1,
            'Why': ['20 completed route units in the last 60 days.',
                    primary['ProductSelectionNote'],
                    'Google Ads baseline 40/100 supports travel-search demand.',
                    'Sales trajectory confirmed.'],
            'EventDetails': [],
            'PlanningNotes': [],
        })

        html = _campaign_briefs_html(pd.DataFrame([row]), 'fixture', as_of=date(2026, 11, 24))
        self.assertIn('Unlimited 10 days · No safe campaign price', html)
        self.assertIn('Price/promotion blocked: Current net price is below the cost floor', html)
        self.assertIn('Price-safe alternative: Lite 30 days', html)
        data = html.split('<script type="application/json" id="campaign-briefs">', 1)[1].split('</script>', 1)[0]
        briefs = json.loads(data)
        self.assertIn('No price/promotion proposed', briefs['campaign-1']['balanced'])
        self.assertNotIn('Proposed customer price: None', briefs['campaign-1']['balanced'])
        self.assertIn('Secondary package: Lite 30 days', briefs['campaign-1']['balanced'])


if __name__ == '__main__':
    unittest.main()
