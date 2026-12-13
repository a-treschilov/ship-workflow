"""Model configuration text parsing without generated role files."""

import importlib.util
from pathlib import Path
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "agent_models.py"
spec = importlib.util.spec_from_file_location("agent_models_unit", SCRIPT)
agent_models = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_models)


class AgentModelConfigUnitTests(unittest.TestCase):
    def setUp(self):
        self.models = dict(zip(agent_models.ROLES, (
            "zai/glm-5.3-flash", "gpt-6.2-sol", "gpt-6.2-sol", "anthropic/claude-opus-5-5",
        )))

    def config_text(self, available=()):
        mappings = "".join(f'  {role}: "{model}"\n' for role, model in self.models.items())
        catalog = "".join(f'  - "{item}"\n' for item in available)
        return f"models:\n{mappings}available_models:\n{catalog}"

    def test_parse_canonical_models_and_cached_claude_aliases(self):
        aliases = {"zai/glm-5.3-flash": "ocx-claude-zai--glm-5.3-flash[1m]",
                   "gpt-6.2-sol": "ocx-claude-native--gpt-6.2-sol[1m]",
                   "anthropic/claude-opus-5-5": "claude-opus-5-5[1m]"}
        ids = list(aliases)
        alias_section = "claude_aliases:\n" + "".join(
            f'  {model}: "{alias}"\n' for model, alias in aliases.items()
        )
        self.assertEqual((self.models, ids, aliases), agent_models.parse_config_text(self.config_text(ids) + alias_section))

    def test_legacy_role_prefix_is_preserved_as_model_assignments(self):
        text = self.config_text(sorted(set(self.models.values())))
        for role in agent_models.ROLES:
            text = text.replace(f"  {role}:", f"  old-{role}:")
        models, _, _ = agent_models.parse_config_text(text)
        self.assertEqual(self.models, models)

    def test_reject_duplicate_unknown_missing_and_empty_entries(self):
        for body, expected in (
            ("  implementer: a\n  implementer: b\n", "duplicate"),
            ("  other: model\n", "unknown"),
            ("  implementer: ''\n", "empty"),
            ('  implementer: "bad id"\n', "invalid model ID"),
            ("  implementer: model\n", "missing"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                agent_models.parse_config_text("models:\n" + body + "available_models:\n")

    def test_catalog_parser_rejects_duplicate_and_invalid_entries(self):
        for catalog, expected in (
            ('  - "one"\n  - "one"\n', "duplicate available"),
            ("  nope\n", "invalid available_models"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                agent_models.parse_config_text(self.config_text() + catalog)
