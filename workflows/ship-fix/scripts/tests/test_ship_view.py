"""Viewer uses recorded boundaries and never writes run artifacts."""
import importlib.util
import json
import os
from contextlib import contextmanager
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode

SCRIPT = Path(__file__).resolve().parents[1] / 'ship_view.py'
spec = importlib.util.spec_from_file_location('ship_view', SCRIPT)
view = importlib.util.module_from_spec(spec)
spec.loader.exec_module(view)


class ViewerTests(unittest.TestCase):
    def test_invalid_analyzer_response_finishes_and_can_retry(self):
        key = ('ship', 'example')
        self.viewer.analyses[key] = {'running': True}
        for output in ('[]', '{"run_dir": null}', '{}'):
            self.viewer.analyses[key]['running'] = True
            result = SimpleNamespace(returncode=0, stdout=output, stderr='')
            with patch.object(view.subprocess, 'run', return_value=result):
                self.viewer._analyze(key, 'signature')
            self.assertFalse(self.viewer.analyses[key]['running'])
            self.assertIn('invalid run directory', self.viewer.analyses[key]['error'])

    def test_invalid_phase_time_keeps_snapshot_available(self):
        self.save('telemetry/invalid.json', {'event': 'phase-start', 'phase_id': 'invalid', 'at': 123})
        data = self.viewer.snapshot('ship', 'example')
        self.assertEqual(['p1', 'invalid'], [phase['id'] for phase in data['phases']])
        self.assertIsNone(data['phases'][1]['start']['at'])
        self.assertTrue(any('invalid.json' in warning for warning in data['warnings']))

    def test_http_run_survives_invalid_phase_time(self):
        self.save('telemetry/invalid.json', {'event': 'phase-start', 'phase_id': 'invalid', 'at': 123})
        server = ThreadingHTTPServer(('127.0.0.1', 0), view.handler(self.viewer))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        query = urlencode({'workflow': 'ship', 'id': 'example'})
        with urlopen(f'http://127.0.0.1:{server.server_port}/api/run?{query}') as response:
            data = json.load(response)
        self.assertEqual(['p1', 'invalid'], [phase['id'] for phase in data['phases']])
        self.assertIsNone(data['phases'][1]['start']['at'])
        self.assertEqual('blocked', data['states'][0]['data']['status'])
        self.assertTrue(any('invalid.json' in warning for warning in data['warnings']))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ['SHIP_TEST_TMPDIR'])
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / '.agents').mkdir()
        self.run = self.root / 'plans/.ship-runs/example'
        self.run.mkdir(parents=True)
        self.save('run.json', {'run_id': 'example', 'goal': 'Example'})
        self.save('contract.json', {'schema_version': 2, 'repos': ['api']})
        self.save('telemetry/start.json', {'event': 'phase-start', 'phase_id': 'p1', 'repo': 'api', 'phase': 'implement', 'at': '2026-01-01T00:00:00Z'})
        self.save('api/state-2.json', {'status': 'blocked'})
        self.viewer = view.Viewer(self.root)

    def save(self, name, value):
        p = self.run / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(value))

    def test_catalog_and_open_phase_and_state(self):
        before = {p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()}
        self.assertEqual(['blocked'], self.viewer.runs()[0]['statuses'])
        data = self.viewer.snapshot('ship', 'example')
        self.assertEqual('p1', data['phases'][0]['id'])
        self.assertIsNone(data['phases'][0]['end'])
        self.assertEqual('blocked', data['states'][0]['data']['status'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.run.rglob('*') if p.is_file()})

    def test_summary_uses_latest_state_and_tracks_slices(self):
        self.save('api/state-1.json', {'status': 'ready'})
        self.save('api/slices/part/state-1.json', {'status': 'accepted'})
        data = self.viewer.snapshot('ship', 'example')
        self.assertEqual('blocked', data['summary']['repos'][0]['state']['status'])
        self.assertEqual('accepted', data['summary']['slices'][0]['state']['status'])

    def test_partial_json_retains_previous_file_then_recovers(self):
        first = self.viewer.snapshot('ship', 'example')
        path = self.run / 'telemetry/start.json'
        path.write_text('{')
        partial = self.viewer.snapshot('ship', 'example')
        self.assertEqual(first['phases'], partial['phases'])
        self.assertIn('last readable version', partial['warnings'][0])
        self.save('telemetry/end.json', {'event': 'phase-end', 'phase_id': 'p1', 'status': 'passed'})
        partial = self.viewer.snapshot('ship', 'example')
        self.assertEqual('passed', partial['phases'][0]['end']['status'])
        self.save('telemetry/start.json', {'event': 'phase-start', 'phase_id': 'p1', 'phase': 'implement'})
        self.assertEqual('passed', self.viewer.snapshot('ship', 'example')['phases'][0]['end']['status'])

    def test_initially_invalid_run_metadata_does_not_freeze_other_artifacts(self):
        (self.run / 'run.json').write_text('{')
        first = self.viewer.snapshot('ship', 'example')
        self.assertIn('data unavailable', first['warnings'][0])
        self.save('telemetry/end.json', {'event': 'phase-end', 'phase_id': 'p1', 'status': 'passed'})
        second = self.viewer.snapshot('ship', 'example')
        self.assertEqual('passed', second['phases'][0]['end']['status'])
        self.assertNotEqual(first['signature'], second['signature'])

    def test_metadata_symlink_does_not_expose_files_outside_run(self):
        private = self.root / 'private.json'
        private.write_text(json.dumps({'description': 'outside run'}))
        (self.run / 'run.json').unlink()
        (self.run / 'run.json').symlink_to(private)
        snapshot = self.viewer.snapshot('ship', 'example')
        self.assertEqual({}, snapshot['meta'])
        self.assertTrue(any('run.json' in warning for warning in snapshot['warnings']))
        self.assertNotEqual('outside run', self.viewer.runs()[0]['goal'])

    def test_artifact_swap_to_symlink_is_rejected_at_open(self):
        artifact = (self.run / 'api/state-2.json').resolve()
        private = self.root / 'private.json'
        private.write_text('outside run')
        original_open = view._state.capture_open

        @contextmanager
        def swap_before_open(path):
            if path == artifact:
                artifact.unlink()
                artifact.symlink_to(private)
            with original_open(path) as handle:
                yield handle

        with patch.object(view._state, 'capture_open', side_effect=swap_before_open):
            with self.assertRaisesRegex(ValueError, 'Invalid artifact'):
                self.viewer.artifact('ship', 'example', 'api/state-2.json')

    def test_disappearing_file_does_not_abort_snapshot(self):
        disappearing = (self.run / 'api/disappearing.json').resolve()
        disappearing.write_text('{}')
        original_stat = Path.stat

        def remove_during_scan(path, *, follow_symlinks=True):
            if path == disappearing and not follow_symlinks:
                disappearing.unlink()
                raise FileNotFoundError('disappeared during scan')
            return original_stat(path, follow_symlinks=follow_symlinks)

        with patch.object(Path, 'stat', remove_during_scan):
            snapshot = self.viewer.snapshot('ship', 'example')
        self.assertEqual('p1', snapshot['phases'][0]['id'])
        self.assertEqual('blocked', snapshot['states'][0]['data']['status'])
        self.assertTrue(any('disappearing.json' in warning for warning in snapshot['warnings']))

    def test_artifact_growing_after_stat_remains_bounded(self):
        artifact = self.run / 'growing.log'
        artifact.write_bytes(b'x' * 2_000_001)
        original_fstat = os.fstat

        def report_small_size(fd):
            info = original_fstat(fd)
            return SimpleNamespace(st_mode=info.st_mode, st_size=0)

        with patch.object(view.os, 'fstat', side_effect=report_small_size):
            with self.assertRaisesRegex(ValueError, 'exceeds 2 MB'):
                self.viewer.artifact('ship', 'example', 'growing.log')

    def test_http_rejects_external_artifacts_and_serves_static(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), view.handler(self.viewer))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'
        self.assertIn(b'Run Explorer', urlopen(base + '/').read())
        for asset in ('app.js', 'api.js', 'common.js', 'activity.js', 'analytics.js', 'overview.js'):
            with urlopen(base + '/' + asset) as response:
                self.assertEqual(200, response.status)
                self.assertIn('javascript', response.headers['Content-Type'])
        query = urlencode({'workflow': 'ship', 'id': 'example', 'path': '../../secret'})
        with self.assertRaises(HTTPError):
            urlopen(base + '/api/artifact?' + query)
        (self.run / 'link').symlink_to(self.root / '.agents', target_is_directory=True)
        with self.assertRaises(ValueError):
            self.viewer.artifact('ship', 'example', 'link/anything')

    def test_legacy_run_without_contract_updates(self):
        (self.run / 'contract.json').unlink()
        self.viewer.snapshot('ship', 'example')
        self.save('telemetry/end.json', {'event': 'phase-end', 'phase_id': 'p1', 'status': 'passed'})
        self.assertEqual('passed', self.viewer.snapshot('ship', 'example')['phases'][0]['end']['status'])

    def test_catalog_excludes_snapshot_and_keeps_legacy_history(self):
        root = self.run.parent
        snapshot = root / 'composite-helper-baseline'
        snapshot.mkdir()
        (snapshot / 'baseline.json').write_text('{}')
        legacy = root / 'legacy'
        (legacy / 'api').mkdir(parents=True)
        (legacy / 'api/round-1-findings.json').write_text('{}')
        scoped = root / 'legacy-scope'
        scoped.mkdir()
        (scoped / 'scope.json').write_text('{}')
        self.assertEqual({'example', 'legacy', 'legacy-scope'}, {item['id'] for item in self.viewer.runs()})


if __name__ == '__main__':
    unittest.main()
