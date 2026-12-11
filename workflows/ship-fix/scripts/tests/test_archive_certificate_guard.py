"""Prevent post-completion archive writes from invalidating certified evidence."""

import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from lifecycle_context import workflow


MODULE = Path(__file__).resolve().parents[2] / "lib/archive_certificate_guard.py"
spec = importlib.util.spec_from_file_location("test_archive_certificate_guard", MODULE)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class ArchiveCertificateGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "src").mkdir()
        (self.repo / "docs").mkdir()
        self.contract = self.root / "run/contract.json"
        self.value = {"repos": ["api"], "repo_paths": {"api": str(self.repo)},
                      "criteria": [{"id": "ac-1", "repos": ["api"]}],
                      "preflight_checks": {}, "pre_review_checks": {}, "required_gates": {}}
        self.access = Mock()
        self.access.state = workflow.state
        self.access.require.side_effect = workflow.require
        self.access.guard_path.side_effect = lambda path, _value: Path(path)
        self.access.read_policy.return_value = ()
        self.access.history.return_value = [(1, self.root / "run/api/state-1.json",
                                             {"status": "verified", "scope": ["src/*.py"], "source_scope": ["docs/contract.md"]})]
        self.access.source_names.return_value = workflow.state.PathNames(self.repo)
        self.access.in_scope.side_effect = workflow.in_scope

    def eligible(self, path):
        return guard.eligible(path, self.contract, self.value, workflow=self.access)

    def test_permits_unrelated_metadata_but_rejects_source_and_check_inputs(self):
        self.assertTrue(self.eligible(self.repo / "plans/plan.md"))
        self.assertFalse(self.eligible(self.repo / "src/service.py"))
        self.assertFalse(self.eligible(self.repo / "docs/contract.md"))
        self.value["required_gates"] = {"api": [{"input_paths": [str(self.repo / "README.md")]}]}
        self.assertFalse(self.eligible(self.repo / "README.md"))
        self.value["deliverables"] = {"api": [{"path": str(self.repo / "package.bin")}]}
        self.assertFalse(self.eligible(self.repo / "package.bin"))

    def test_refuses_slice_dependencies_and_checks_recorded_cross_repo_inputs(self):
        self.value["slice_schedules"] = {"api": {"schedule": "x"}}
        self.assertFalse(self.eligible(self.repo / "README.md"))
        web = self.root / "web"
        web.mkdir()
        self.value["repos"].append("web")
        self.value["repo_paths"]["web"] = str(web)
        self.access.absolute_file.side_effect = lambda path, _value: Path(path)
        self.access.guarded_load.return_value = {"dependency_manifests": {"web": "/run/web-manifest.json"}}
        self.access.manifest.return_value = {"files": {"docs/spec.md": {"kind": "file"}}}
        latest = {"gate_evidence_paths": ["/run/gate.json"]}
        self.assertTrue(guard.dependency_overlap(web / "docs/spec.md", self.value, latest, workflow=self.access))
        self.assertFalse(guard.dependency_overlap(web / "README.md", self.value, latest, workflow=self.access))


if __name__ == "__main__":
    unittest.main()
