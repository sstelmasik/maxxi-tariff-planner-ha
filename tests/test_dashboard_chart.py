"""Offline chart tests: modeled demand and battery SVG."""

import unittest
from datetime import UTC, datetime, timedelta

import fake_ha

fake_ha.install()

from custom_components.maxxi_tariff_planner.core.dashboard_chart import (
    price_chart,
)


class DashboardChartTests(unittest.TestCase):
    def setUp(self):
        midnight = datetime(2026, 12, 2, 23, tzinfo=UTC)
        self.report = {
            'kind': 'maxxi_dry_run_v1', 'status': 'simulated',
            'read_only': True, 'device_commands_generated': False,
            'proposal': 'whole_day_candidate_selected',
            'battery_options': {'usable_capacity_kwh': 8},
            'slots': [
                {'start': (midnight + timedelta(minutes=15 * i)).isoformat(),
                 'end': (midnight + timedelta(minutes=15 * (i + 1))).isoformat(),
                 'mode': mode, 'price_eur_per_kwh': 0.4, 'pv_kwh': 0,
                 'pv_charge_dc_kwh': 0, 'load_kwh': 0.4,
                 'grid_household_kwh': grid,
                 'battery_start_kwh': start, 'battery_end_kwh': end}
                for i, (mode, grid, start, end) in enumerate((
                    ('hold', 0.4, 6, 6), ('self_consumption', 0, 6, 4),
                ))
            ],
        }

    def render(self):
        return price_chart(self.report, 'Europe/Berlin', show_windows=True)

    def test_demand_and_battery_align_with_hold_and_last_boundary(self):
        html = self.render()
        self.assertIn('Modeled household demand', html)
        self.assertIn('Modeled grid use by house', html)
        self.assertIn('Modeled battery energy', html)
        self.assertIn('Wh / 15 min', html)
        self.assertIn('>kWh</text>', html)
        self.assertIn('excludes battery charging', html)
        self.assertEqual(html.count('class="chart-band hold"'), 2)
        self.assertEqual(html.count('viewBox="0 0 794 255"'), 2)
        self.assertIn('class="chart-model model-grid" d="M 58.00 18.00 H 384.00 V 218.00 H 710.00"', html)
        self.assertIn('points="58.00,68.00 384.00,68.00 710.00,118.00"', html)

    def test_invalid_model_series_does_not_hide_valid_series(self):
        self.report['slots'][1]['grid_household_kwh'] = -1
        self.report['slots'][1]['battery_end_kwh'] = float('inf')
        html = self.render()
        self.assertIn('class="chart-model model-load"', html)
        self.assertNotIn('class="chart-model model-grid"', html)
        self.assertNotIn('class="chart-model model-battery"', html)
        self.assertIn('class="chart-step"', html)

    def test_legacy_draft_keeps_price_and_solar(self):
        for row in self.report['slots']:
            for key in ('load_kwh', 'grid_household_kwh', 'battery_start_kwh', 'battery_end_kwh'):
                del row[key]
        html = self.render()
        self.assertNotIn('id="model-title"', html)
        self.assertIn('Grid price', html)
        self.assertIn('Solar forecast', html)
