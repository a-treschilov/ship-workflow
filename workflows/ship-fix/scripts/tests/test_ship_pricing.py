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
