"""Qualitative findings remain tied to recorded identity and explicit review decisions."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch


HERE = Path(__file__).resolve()
INSTALLED = HERE.parents[4].name == ".agents"
WORKSPACE = HERE.parents[5] if INSTALLED else HERE.parents[4]
SKILLS = WORKSPACE / (".agents/skills" if INSTALLED else "skills")
PATH = SKILLS / 'ship-analyze/insights.py'
spec = importlib.util.spec_from_file_location('insights', PATH)
insights = importlib.util.module_from_spec(spec)
spec.loader.exec_module(insights)


class InsightsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR'])
        self.addCleanup(self.tmp.cleanup)
        self.run = Path(self.tmp.name) / 'run1'
        self.run.mkdir()
        self.write('contract.json', {'run_id': 'run1', 'repos': ['api']})

    def write(self, name, value):
        path = self.run / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def test_explicit_identity_disposition_and_seal(self):
        first = self.write('api/rounds-1/round-1-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 1,
            'source_fingerprint': 'old', 'findings': [{'id': 'f1', 'description': 'plan and producer disagree'}]})
        self.write('api/rounds-1/round-1-applied.json', {'run_id': 'run1', 'repo': 'api', 'round': 1,
            'applied': [{'id': 'f1', 'verified': 'fixed'}]})
        self.write('api/rounds-2/round-2-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 2,
            'source_fingerprint': 'new', 'accepted': True, 'findings': [], 'dispositions': [{'id': 'f1', 'status': 'resolved'}]})
        self.write('completion.json', {'run_id': 'run1', 'artifact_hashes': {str(first): hashlib.sha256(first.read_bytes()).hexdigest()}})
        result = insights.analyze(self.run, {'run_completed': True})
        finding = result['findings'][0]
        self.assertEqual('sealed', finding['seal'])
        self.assertEqual('unsealed', finding['fixes'][0]['seal'])
        self.assertEqual('resolved', finding['dispositions'][0]['status'])
        self.assertEqual('contract-gap', result['observations'][0]['category'])
        first.write_text('{}')
        self.assertNotEqual('sealed', insights.analyze(self.run, {'run_completed': False})['findings'][0]['seal'] if insights.analyze(self.run, {'run_completed': False})['findings'] else 'invalid')

    def test_bound_proof_and_tampering(self):
        self.write('contract.json', {'run_id': 'run1', 'repos': ['api'], 'repo_paths': {'api': '/repo'}})
        payload = {'repo_path': '/repo', 'head': 'abc', 'files': {}}
        fingerprint = insights._state.digest(payload)
        manifest = self.write('api/source.json', {**payload, 'fingerprint': fingerprint})
        proof = self.write('api/proof.json', {'run_id': 'run1', 'repo': 'api', 'status': 'passed',
            'claims': [{'id': 'f1'}], 'before_manifest': str(manifest), 'after_manifest': str(manifest),
            'artifact_hashes': {str(manifest): hashlib.sha256(manifest.read_bytes()).hexdigest()}})
        self.write('api/rounds-1/round-1-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 1,
            'findings': [{'id': 'f1'}]})
        self.write('api/rounds-2/round-2-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 2,
            'source_fingerprint': fingerprint, 'findings': [], 'dispositions': [{'id': 'f1', 'status': 'resolved',
            'evidence_paths': [str(proof)]}]})
        self.write('completion.json', {'run_id': 'run1', 'repos': {'api': {'source_fingerprint': fingerprint}},
            'artifact_hashes': {str(proof): hashlib.sha256(proof.read_bytes()).hexdigest()}})
        item = insights.analyze(self.run, {'run_completed': True})['findings'][0]['dispositions'][0]
        self.assertEqual('match', item['final_fingerprint_binding'])
        self.assertEqual('match-final', item['proof_inspection'][0]['manifest_binding'])
        self.assertEqual('match', item['proof_inspection'][0]['claim_match'])
        manifest.write_text('{}')
        item = insights.analyze(self.run, {'run_completed': True})['findings'][0]['dispositions'][0]
        self.assertEqual('invalid', item['proof_inspection'][0]['embedded_hashes'])
        self.assertNotEqual('match-final', item['proof_inspection'][0]['manifest_binding'])

    def test_duplicate_identity_is_not_joined_and_handoff_is_unverified(self):
        for folder in ('rounds-1', 'rounds-1b'):
            self.write(f'api/{folder}/round-1-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 1,
                'findings': [{'id': 'f1'}]})
        self.write('api/rounds-2/round-2-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 2,
            'findings': [], 'dispositions': [{'id': 'f1', 'status': 'resolved'}]})
        (self.run / 'handoff-note.md').write_text('run1: не деплоить backend отдельно\n')
        result = insights.analyze(self.run, {})
        self.assertTrue(all(item['identity_ambiguous'] and not item['dispositions'] for item in result['findings']))
        self.assertEqual('unverified', result['handoffs'][0]['timing'])
        self.assertEqual('unsealed', result['handoffs'][0]['seal'])
        self.assertEqual(1, result['handoffs'][0]['release_statements'][0]['line'])

    def test_symlinked_handoff_does_not_expose_external_content(self):
        private = Path(self.tmp.name) / 'private.md'
        private.write_text('run1: releasable private-secret\n')
        (self.run / 'handoff-note.md').symlink_to(private)
        result = insights.analyze(self.run, {})
        self.assertEqual([], result['handoffs'])
        self.assertTrue(any('Unreadable or unsafe handoff' in item for item in result['limitations']))

    def test_run_root_alias_keeps_local_artifacts_readable(self):
        alias = Path(self.tmp.name) / 'run-alias'
        alias.symlink_to(self.run, target_is_directory=True)
        self.assertEqual('run1', insights._run_io.read_json(alias / 'contract.json', self.run.resolve())['run_id'])
        private = Path(self.tmp.name) / 'private.json'
        private.write_text('{"secret": "outside"}')
        (self.run / 'linked.json').symlink_to(private)
        self.assertIsNone(insights._run_io.read_json(alias / 'linked.json', self.run.resolve()))

    def test_handoff_swapped_to_symlink_before_open_is_unavailable(self):
        handoff = (self.run / 'handoff-note.md').resolve()
        handoff.write_text('run1: releasable original\n')
        private = Path(self.tmp.name) / 'private.md'
        private.write_text('run1: releasable private-secret\n')
        original_open = insights._run_io._state.capture_open

        @contextmanager
        def swap_before_open(path):
            if path == handoff:
                handoff.unlink()
                handoff.symlink_to(private)
            with original_open(path) as handle:
                yield handle

        with patch.object(insights._run_io._state, 'capture_open', side_effect=swap_before_open):
            result = insights.analyze(self.run, {})
        self.assertEqual([], result['handoffs'])
        self.assertNotIn('private-secret', json.dumps(result))

    def test_accepted_review_does_not_imply_closure(self):
        self.write('api/rounds-1/round-1-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 1,
            'findings': [{'id': 'f1', 'description': 'ordinary issue'}]})
        self.write('api/rounds-2/round-2-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 2,
            'accepted': True, 'findings': [], 'dispositions': []})
        result = insights.analyze(self.run, {})
        self.assertEqual([], result['findings'][0]['dispositions'])
        self.assertEqual([], result['observations'])

    def test_open_findings_include_repo_and_slice_independently(self):
        for directory in ('api', 'api/slices/part'):
            review = self.write(f'{directory}/round-1-findings.json', {'run_id': 'run1', 'repo': 'api',
                'round': 1, 'findings': [{'id': 'api-1', 'severity': 'Warning'}]})
            self.write(f'{directory}/state-1.json', {'review_path': str(review),
                'review_acceptance_path': 'accepted.json' if directory == 'api' else None})
        findings = insights.analyze(self.run, {})['open_findings']
        self.assertEqual([('repo', True), ('slice/part', False)],
                         [(f['scope'], f['accepted_by_user']) for f in findings])

    def test_run_local_symlinks_cannot_substitute_review_or_bound_manifest(self):
        review = self.write('api/review.json', {'run_id': 'run1', 'repo': 'api',
            'round': 1, 'findings': [{'id': 'substituted'}]})
        linked_review = self.run / 'api/linked-review.json'
        linked_review.symlink_to(review)
        self.write('api/state-1.json', {'review_path': str(linked_review)})
        self.assertEqual([], insights.analyze(self.run, {})['open_findings'])

        manifest = self.write('api/source.json', {'repo_path': '/repo', 'head': 'abc', 'files': {}})
        linked_manifest = self.run / 'api/linked-source.json'
        linked_manifest.symlink_to(manifest)
        proof = self.write('api/proof.json', {'run_id': 'run1', 'repo': 'api', 'status': 'passed',
            'claims': [{'id': 'f1'}], 'artifact_hashes': {str(linked_manifest): hashlib.sha256(manifest.read_bytes()).hexdigest()}})
        self.write('api/rounds-1/round-1-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 1,
            'findings': [{'id': 'f1'}]})
        self.write('api/rounds-2/round-2-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 2,
            'findings': [], 'dispositions': [{'id': 'f1', 'status': 'resolved', 'evidence_paths': [str(proof)]}]})
        result = insights.analyze(self.run, {})
        inspection = result['findings'][0]['dispositions'][0]['proof_inspection'][0]
        self.assertEqual('invalid', inspection['embedded_hashes'])

    def test_malformed_historical_state_does_not_hide_later_review(self):
        review = self.write('api/round-1-findings.json', {'run_id': 'run1', 'repo': 'api',
            'round': 1, 'findings': [{'id': 'api-1', 'severity': 'Warning'}]})
        self.write('api/state-1.json', ['invalid state'])
        self.write('api/state-2.json', {'review_path': str(review)})
        result = insights.analyze(self.run, {})
        self.assertEqual(['api-1'], [item['id'] for item in result['open_findings']])

    def test_invalid_repository_list_is_reported(self):
        self.write('contract.json', {'run_id': 'run1', 'repos': None})
        result = insights.analyze(self.run, {})
        self.assertIn('Invalid repository list in contract.', result['limitations'])

    def test_deferral_is_visible_in_open_findings_and_history(self):
        review = self.write('api/round-1-findings.json', {'run_id': 'run1', 'repo': 'api',
            'round': 1, 'findings': [{'id': 'api-1', 'severity': 'Suggestion'}]})
        decision = self.write('deferral.json', {'finding_id': 'api-1', 'reason': 'Later task', 'review_round': 1})
        self.write('api/state-1.json', {'review_path': str(review), 'deferral_applied': True,
            'review_deferral_paths': [str(decision)], 'deferred_finding_ids': ['api-1']})
        result = insights.analyze(self.run, {})
        self.assertEqual('Later task', result['open_findings'][0]['deferral']['reason'])
        self.assertTrue(result['review_deferrals'][0]['active'])
        self.write('api/state-2.json', {'review_path': str(review)})
        result = insights.analyze(self.run, {})
        self.assertFalse(result['review_deferrals'][0]['active'])
        self.assertIsNone(result['open_findings'][0]['deferral'])

    def test_foreign_run_and_invalid_contract(self):
        self.write('api/rounds-1/round-1-findings.json', {'run_id': 'other', 'repo': 'api', 'round': 1, 'findings': []})
        result = insights.analyze(self.run, {})
        self.assertTrue(any('mismatched' in s for s in result['limitations']))
        self.write('contract.json', {'run_id': 'other', 'repos': ['api']})
        self.assertEqual([], insights.analyze(self.run, {})['findings'])

    def test_mismatching_hash_and_unverified_certificate(self):
        path = self.write('api/rounds-1/round-1-findings.json', {'run_id': 'run1', 'repo': 'api', 'round': 1,
            'findings': [{'id': 'f1'}]})
        self.write('completion.json', {'run_id': 'run1', 'artifact_hashes': {str(path): '0' * 64}})
        self.assertEqual('invalid-seal', insights.analyze(self.run, {'run_completed': True})['findings'][0]['seal'])
        self.write('completion.json', {'run_id': 'run1', 'artifact_hashes': {str(path): hashlib.sha256(path.read_bytes()).hexdigest()}})
        self.assertEqual('hash-matches-unverified-certificate', insights.analyze(self.run, {'run_completed': False})['findings'][0]['seal'])


if __name__ == '__main__':
    unittest.main()
