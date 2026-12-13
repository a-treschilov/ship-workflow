"""Model alias selection without catalog-file setup."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

from ocx_catalog_fixtures import OcxResponseFixture


SCRIPT = Path(__file__).resolve().parents[1] / "ocx_models.py"
spec = importlib.util.spec_from_file_location("ocx_models_unit", SCRIPT)
ocx_models = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ocx_models)


class OcxCatalogUnitTests(OcxResponseFixture, unittest.TestCase):
    def test_alias_decoding_handles_escaped_routes_and_unmarked_models(self):
        self.assertEqual("openrouter/anthropic/claude-opus", ocx_models.canonical_claude_id(
            "ocx-claude2-openrouter--anthropic~sclaude-opus[1m]"))
        self.assertEqual("zai/glm-5-turbo", ocx_models.canonical_claude_id("ocx-claude-zai--glm-5-turbo"))

    @patch.object(ocx_models, "urlopen")
    def test_unmatched_alias_catalog_is_rejected(self, urlopen):
        urlopen.side_effect = [self.response(["gpt-6.2-sol"]), self.response(["claude-other-model"])]
        with self.assertRaisesRegex(ValueError, "no matching Claude aliases"):
            ocx_models.fetch_catalog()
