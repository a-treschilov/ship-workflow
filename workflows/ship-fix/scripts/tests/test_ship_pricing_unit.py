"""Isolated usage-pricing calculations."""

import importlib.util
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[4] / 'skills/ship-analyze/pricing.py'
spec = importlib.util.spec_from_file_location('ship_pricing_unit', path)
pricing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pricing)


class PricingUnitTests(unittest.TestCase):
    def test_codex_cache_write_is_not_counted_twice(self):
        item = {'host': 'codex', 'models': ['gpt-6.2-sol'], 'usage': {
            'input_tokens': 100, 'cache_read_input_tokens': 20,
            'cache_creation_input_tokens': 30, 'output_tokens': 10}}
        result = pricing.calculate([item], 1, True, pricing.RATES)
        self.assertAlmostEqual((70 * 2 + 20 * .1 + 30 * 2.5 + 10 * 10) / 1e6, result['estimated_usd'])

    def test_partial_and_unknown_models(self):
        item = {'models': ['unknown'], 'usage': {field: 0 for field in pricing.FIELDS}}
        result = pricing.calculate([item], 1, True, pricing.RATES)
        self.assertIsNone(result['estimated_usd'])
        self.assertIsNone(result['known_usd'])
        self.assertFalse(result['complete'])

    def test_long_context_is_charged_per_request(self):
        item = {'models': ['gpt-6.2-sol'], 'usage': {
            'input_tokens': 272001, 'cache_read_input_tokens': 0,
            'cache_creation_input_tokens': 0, 'output_tokens': 1}}
        result = pricing.calculate([item], 1, True, pricing.RATES)
        self.assertAlmostEqual((272001 * 4 + 15) / 1e6, result['estimated_usd'])
