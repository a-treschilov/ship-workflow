"""Contract loading honors inherited exclusions before opening its bytes."""

from contextlib import contextmanager
from pathlib import Path
import unittest
from unittest.mock import patch

from lifecycle_context import workflow
from lifecycle_fixtures import LifecycleFixture


class ContractInheritedPolicyTests(LifecycleFixture, unittest.TestCase):
    def test_allowed_contract_is_loaded_with_inherited_policy(self):
        policy = ((str(self.run), ("private.json",)),)
        value = workflow.contract(self.contract, inherited_policy=policy)
        self.assertEqual(self.c["run_id"], value["run_id"])
        self.assertEqual(policy, workflow.read_policy(value))

    def test_excluded_contract_is_not_opened(self):
        path = Path(self.contract).resolve()
        policy = ((str(path.parent), (path.name,)),)
        with patch.object(workflow.state, "capture_open", wraps=workflow.state.capture_open) as opened:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.contract(path, inherited_policy=policy)
            opened.assert_not_called()

    def test_replacing_contract_with_excluded_symlink_cannot_redirect_open(self):
        path = Path(self.contract).resolve()
        secret = self.run.resolve() / "private.json"
        secret.write_text('{"secret": "must not be read"}')
        policy = ((str(self.run.resolve()), (secret.name,)),)
        original_open = workflow.state.capture_open
        replaced = []

        @contextmanager
        def substitute(candidate, *args, **kwargs):
            if Path(candidate) == path and not replaced:
                path.unlink()
                path.symlink_to(secret)
                replaced.append(True)
            with original_open(candidate, *args, **kwargs) as handle:
                yield handle

        with patch.object(workflow.state, "capture_open", side_effect=substitute):
            with self.assertRaisesRegex(ValueError, "Missing absolute file"):
                workflow.contract(path, inherited_policy=policy)
        self.assertEqual([True], replaced)


if __name__ == "__main__":
    unittest.main()
