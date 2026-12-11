"""Run creation and setup telemetry without project dependencies."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'ship_state.py'


class RunSetupTests(unittest.TestCase):
    def test_invalid_read_excludes_never_falls_back_to_unrestricted_setup(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            repo = Path(directory) / 'repo'
            run = repo / 'private/run'
            run.mkdir(parents=True)
            (run / 'run.json').write_text(json.dumps({'schema_version': 2, 'workflow': 'fix',
                                                       'run_id': 'run', 'repos': ['api']}))
            contract = run / 'contract.json'
            contract.write_text(json.dumps({'repo_paths': {'api': str(repo)},
                                            'read_excludes': {'api': ['private'], 'bad': ['hidden']}}))
            result = subprocess.run(['python3', '-I', '-B', str(SCRIPT), 'validate-run',
                                     '--contract', str(contract), '--attempt-id', 'first'],
                                    capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertFalse((run / 'telemetry').exists())
            self.assertFalse((run / 'setup-seals').exists())

    def test_init_is_valid_exclusive_and_reports_actual_start(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            root = Path(directory)
            run = root / 'plans/.fix-runs/new-run'
            args = ['python3', '-I', '-B', str(SCRIPT), 'init-run', '--run-dir', str(run),
                    '--workflow', 'fix', '--repo', 'api', '--description', 'Repair a problem', '--session-id', '']
            result = subprocess.run(args, cwd=root, text=True, capture_output=True)
            self.assertEqual(0, result.returncode, result.stderr)
            metadata = json.loads((run / 'run.json').read_text())
            self.assertEqual(('new-run', 'fix', ['api'], ''),
                             (metadata['run_id'], metadata['workflow'], metadata['repos'], metadata['session_id']))
            before = (run / 'run.json').read_bytes()
            again = subprocess.run(args, cwd=root, text=True, capture_output=True)
            self.assertNotEqual(0, again.returncode)
            self.assertEqual(before, (run / 'run.json').read_bytes())
            self.assertEqual(['run.json'], [p.name for p in run.iterdir()])
            (run / 'contract.json').write_text('{')
            validation = subprocess.run(['python3', '-I', '-B', str(SCRIPT), 'validate-run',
                                         '--contract', str(run / 'contract.json'), '--attempt-id', 'first'],
                                        cwd=root, text=True, capture_output=True)
            self.assertNotEqual(0, validation.returncode)
            end = json.loads((run / 'telemetry/setup-first-end.json').read_text())
            self.assertEqual(('setup', 'failed'), (end['phase'], end['status']))

    def test_init_binds_optional_autonomous_bootstrap(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            root = Path(directory)
            run = root / 'plans/.fix-runs/new-run'
            args = ['python3', '-I', '-B', str(SCRIPT), 'init-run', '--run-dir', str(run), '--workflow', 'fix',
                    '--repo', 'api', '--description', 'Repair a problem', '--autonomy-bootstrap-sha256', 'not-a-hash']
            failed = subprocess.run(args, cwd=root, text=True, capture_output=True)
            self.assertNotEqual(0, failed.returncode)
            self.assertFalse(run.exists())
            args[-1] = 'a' * 64
            result = subprocess.run(args, cwd=root, text=True, capture_output=True)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual('a' * 64, json.loads((run / 'run.json').read_text())['autonomy_bootstrap_sha256'])

    def test_init_requires_complete_nonfuture_bootstrap_authorization(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            root = Path(directory)
            run = root / 'plans/.fix-runs/new-run'
            base = ['python3', '-I', '-B', str(SCRIPT), 'init-run', '--run-dir', str(run), '--workflow', 'fix',
                    '--repo', 'api', '--description', 'Repair a problem']
            digest = ['--autonomy-bootstrap-sha256', 'a' * 64]
            approved = ['--autonomy-bootstrap-approved-at', '2026-01-01T00:00:00Z']
            authorization = ['--autonomy-bootstrap-authorization', 'Proceed autonomously']
            for options in (approved + authorization, digest + approved, digest + authorization,
                            digest + ['--autonomy-bootstrap-approved-at', '2999-01-01T00:00:00Z'] + authorization):
                result = subprocess.run(base + options, cwd=root, text=True, capture_output=True)
                self.assertNotEqual(0, result.returncode)
                self.assertFalse(run.exists())
            result = subprocess.run(base + digest + approved + authorization, cwd=root, text=True, capture_output=True)
            self.assertEqual(0, result.returncode, result.stderr)
            metadata = json.loads((run / 'run.json').read_text())
            self.assertEqual(('2026-01-01T00:00:00Z', 'Proceed autonomously'),
                             (metadata['autonomy_bootstrap_approved_at'], metadata['autonomy_bootstrap_authorization']))

    def test_invalid_run_location_or_missing_plan_does_not_create_run(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            root = Path(directory)
            run = root / 'plans/.ship-runs/new-run'
            args = ['python3', '-I', '-B', str(SCRIPT), 'init-run', '--run-dir', str(run),
                    '--workflow', 'ship', '--repo', 'api', '--description', 'Ship plan']
            result = subprocess.run(args, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertFalse(run.exists())
            args[args.index(str(run))] = str(root / 'other-run')
            result = subprocess.run(args, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertFalse((root / 'other-run').exists())

    def test_session_entry_records_known_and_unknown_identifiers(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            root = Path(directory)
            run = root / 'plans/.fix-runs/new-run'
            init = ['python3', '-I', '-B', str(SCRIPT), 'init-run', '--run-dir', str(run),
                    '--workflow', 'fix', '--repo', 'api', '--description', 'Repair a problem', '--session-id', '']
            subprocess.run(init, cwd=root, check=True, capture_output=True)
            command = ['python3', '-I', '-B', str(SCRIPT), 'usage-session', '--run-dir', str(run),
                       '--event', 'enter', '--host', 'claude', '--session-id', 'session-2']
            result = subprocess.run(command, cwd=root, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            session = json.loads(result.stdout)
            self.assertEqual('session-2', session['session_id'])
            artifact = json.loads((run / 'usage.json').read_text())
            self.assertIn(session, artifact['observations'].values())
            command[-1] = ''
            result = subprocess.run(command, cwd=root, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual('Host session ID unavailable', json.loads(result.stdout)['reason'])

    def test_dispatch_records_returned_identity_against_existing_start(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            root = Path(directory)
            run = root / 'plans/.fix-runs/new-run'
            init = ['python3', '-I', '-B', str(SCRIPT), 'init-run', '--run-dir', str(run),
                    '--workflow', 'fix', '--repo', 'api', '--description', 'Repair', '--session-id', '']
            subprocess.run(init, cwd=root, check=True, capture_output=True)
            (run / 'telemetry').mkdir()
            (run / 'telemetry/review-start.json').write_text(json.dumps({
                'schema_version': 2, 'run_id': 'new-run', 'phase_id': 'review', 'event': 'phase-start',
                'workflow': 'fix', 'phase': 'review', 'repo': 'api', 'session_id': 'session-1',
                'at': '2026-11-29T00:00:00Z'}))
            command = ['python3', '-I', '-B', str(SCRIPT), 'usage-dispatch', '--run-dir', str(run),
                       '--phase-id', 'review', '--agent-id', 'agent-1', '--session-id', 'session-1', '--host', 'codex']
            env = dict(os.environ, SHIP_ANALYZE_TRANSCRIPTS=str(root / 'no-logs'),
                       SHIP_ANALYZE_CODEX_TRANSCRIPTS=str(root / 'no-logs'))
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            binding = json.loads(result.stdout)
            self.assertEqual('agent-1', binding['agent_id'])
            self.assertIn('tool_use_id', binding['missing'])
            stored = json.loads((run / 'usage.json').read_text())
            self.assertIn(binding, stored['observations'].values())
            command[command.index('session-1')] = 'wrong-session'
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('conflicts', result.stderr)

    def test_usage_session_honors_bootstrap_read_exclusions(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            root = Path(directory).resolve()
            run = root / 'plans/.fix-runs/new-run'
            init = ['python3', '-I', '-B', str(SCRIPT), 'init-run', '--run-dir', str(run),
                    '--workflow', 'fix', '--repo', 'api', '--description', 'Repair', '--session-id', '']
            subprocess.run(init, cwd=root, check=True, capture_output=True)
            policy = json.dumps({'repo_paths': {'api': str(root)}, 'read_excludes': {'api': ['plans/.fix-runs']}})
            command = ['python3', '-I', '-B', str(SCRIPT), 'usage-session', '--run-dir', str(run),
                       '--event', 'enter', '--host', 'codex', '--read-policy', policy]
            result = subprocess.run(command, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('read_excludes', result.stderr)
            self.assertFalse((run / 'usage.json').exists())

    def test_precontract_slicer_requires_exact_bootstrap_policy(self):
        with tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR']) as directory:
            root = Path(directory).resolve()
            run = root / 'plans/.fix-runs/new-run'
            init = ['python3', '-I', '-B', str(SCRIPT), 'init-run', '--run-dir', str(run),
                    '--workflow', 'fix', '--repo', 'api', '--description', 'Repair', '--session-id', '']
            subprocess.run(init, cwd=root, check=True, capture_output=True)
            draft = {'slicer_draft': True, 'repo_paths': {'api': str(root)}, 'read_excludes': {'api': ['private']}}
            (run / 'slicer-draft.json').write_text(json.dumps(draft))
            command = ['python3', '-I', '-B', str(SCRIPT), 'usage-session', '--run-dir', str(run),
                       '--event', 'enter', '--host', 'codex']
            result = subprocess.run(command, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('require the slicer read policy', result.stderr)
            result = subprocess.run([*command, '--read-policy', '{}'], cwd=root, capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('differs from the draft', result.stderr)
            policy = json.dumps({'repo_paths': draft['repo_paths'], 'read_excludes': draft['read_excludes']})
            env = dict(os.environ, SHIP_ANALYZE_TRANSCRIPTS=str(root / 'no-logs'),
                       SHIP_ANALYZE_CODEX_TRANSCRIPTS=str(root / 'no-logs'))
            result = subprocess.run([*command, '--read-policy', policy], cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)


if __name__ == '__main__':
    unittest.main()
