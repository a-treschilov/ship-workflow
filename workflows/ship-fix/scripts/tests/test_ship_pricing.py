import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

path = Path(__file__).resolve().parents[4] / 'skills/ship-analyze/pricing.py'
spec = importlib.util.spec_from_file_location('ship_pricing', path)
pricing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pricing)


class PricingTests(unittest.TestCase):
    def test_project_prices_override_builtin_model(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.agents/model-pricing.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'gpt-6.2-sol': {
                'input_tokens': 11, 'cache_read_input_tokens': 12,
                'cache_creation_input_tokens': 13, 'output_tokens': 14}}))
            rates = pricing.rates_for(directory)
            item = {'models': ['gpt-6.2-sol'], 'usage': {
                'input_tokens': 10, 'cache_read_input_tokens': 20,
                'cache_creation_input_tokens': 30, 'output_tokens': 40}}
            result = pricing.calculate([item], 1, True, rates)
            self.assertAlmostEqual((10 * 11 + 20 * 12 + 30 * 13 + 40 * 14) / 1_000_000,
                                   result['estimated_usd'])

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
