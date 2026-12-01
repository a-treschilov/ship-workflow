"""Durability and idempotency of the run-local usage store."""

import importlib.util
import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("ship_usage_store", Path(__file__).resolve().parents[1] / "ship_usage_store.py")
store = importlib.util.module_from_spec(spec)
spec.loader.exec_module(store)
hook_spec = importlib.util.spec_from_file_location("usage_hook", Path(__file__).resolve().parents[2] / "hooks/usage_hook.py")
hook = importlib.util.module_from_spec(hook_spec)
hook_spec.loader.exec_module(hook)
state_spec = importlib.util.spec_from_file_location("usage_test_state", Path(__file__).resolve().parents[1] / "ship_state.py")
state = importlib.util.module_from_spec(state_spec)
state_spec.loader.exec_module(state)


def publish_concurrently(root, index):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        store.merge_locked(root, "run-1", [{"request_id": "request-" + str(index)}])
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class UsageStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_retry_is_idempotent_and_new_observation_is_preserved(self):
        first = {"phase_id": "review-1", "request_id": "r1", "output_tokens": 4}
        second = {"phase_id": "review-2", "request_id": "r2", "output_tokens": 9}
        self.assertTrue(store.merge_locked(self.root, "run-1", [first]))
        artifact = self.root / "usage.json"
        original = artifact.read_bytes()
        self.assertFalse(store.merge_locked(self.root, "run-1", [first]))
        self.assertEqual(original, artifact.read_bytes())
        self.assertTrue(store.merge_locked(self.root, "run-1", [second]))
        self.assertEqual([first, second], sorted(json.loads(artifact.read_text())["observations"].values(),
                                                 key=lambda item: item["phase_id"]))

    def test_failed_replace_keeps_old_bytes_and_cleans_temporary_file(self):
        store.merge_locked(self.root, "run-1", [{"request_id": "r1"}])
        before = (self.root / "usage.json").read_bytes()
        with patch.object(store.os, "replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                store.merge_locked(self.root, "run-1", [{"request_id": "r2"}])
        self.assertEqual(before, (self.root / "usage.json").read_bytes())
        self.assertEqual(["usage.json"], sorted(p.name for p in self.root.iterdir()))

    def test_parallel_publishers_keep_all_observations(self):
        context = multiprocessing.get_context("spawn")
        workers = [context.Process(target=publish_concurrently, args=(self.root, index)) for index in range(12)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
            self.assertEqual(0, worker.exitcode)
        data = json.loads((self.root / "usage.json").read_text())
        self.assertEqual(12, len(data["observations"]))

    def test_replacement_closure_and_unsupported_schema_refuse_writes(self):
        store.merge_locked(self.root, "run-1", [{"request_id": "r1"}])
        artifact = self.root / "usage.json"
        before = artifact.read_bytes()
        (self.root / "setup-replacement.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "replaced"):
            store.merge_locked(self.root, "run-1", [{"request_id": "r2"}])
        self.assertEqual(before, artifact.read_bytes())
        (self.root / "setup-replacement.json").unlink()
        artifact.write_text('{"schema_version": 99, "run_id": "run-1", "observations": {}}')
        with self.assertRaisesRegex(ValueError, "unsupported"):
            store.merge_locked(self.root, "run-1", [{"request_id": "r2"}])

    def test_corrupt_existing_observation_refuses_update(self):
        store.merge_locked(self.root, "run-1", [{"request_id": "r1"}])
        artifact = self.root / "usage.json"
        value = json.loads(artifact.read_text())
        next(iter(value["observations"].values()))["request_id"] = "altered"
        artifact.write_text(json.dumps(value))
        before = artifact.read_bytes()
        with self.assertRaisesRegex(ValueError, "hash"):
            store.merge_locked(self.root, "run-1", [{"request_id": "r2"}])
        self.assertEqual(before, artifact.read_bytes())

    def test_host_hooks_bind_exact_marker_without_copying_message(self):
        scripts = self.root / '.agents/workflows/ship-fix/scripts'
        shutil.copytree(Path(__file__).resolve().parents[1], scripts, ignore=shutil.ignore_patterns('tests', '__pycache__'))
        shutil.copytree(Path(__file__).resolve().parents[2] / 'lib', scripts.parent / 'lib',
                        ignore=shutil.ignore_patterns('__pycache__'))
        config = Path(__file__).resolve().parents[4] / 'install/templates/agent-models.yaml'
        shutil.copy(config, self.root / '.agents/agent-models.yaml')
        run = self.root / 'plans/.fix-runs/run-1'
        (run / 'telemetry').mkdir(parents=True)
        (run / 'run.json').write_text(json.dumps({'schema_version': 2, 'run_id': 'run-1', 'workflow': 'fix',
                                                   'repos': ['api'], 'usage_schema_version': 1}))
        for host in ('claude', 'codex'):
            phase = host + '-phase'
            (run / f'telemetry/{phase}-start.json').write_text(json.dumps({'run_id': 'run-1',
                'phase_id': phase, 'event': 'phase-start', 'session_id': 'session-1'}))
            task = 'private task\nSHIP_USAGE=' + json.dumps({'run_dir': str(run), 'phase_id': phase})
            payload = {'hook_event_name': 'PostToolUse', 'cwd': str(self.root), 'session_id': 'session-1',
                       'tool_name': 'Agent' if host == 'claude' else 'collaboration.spawn_agent',
                       'tool_use_id': host + '-call', 'tool_input': {('prompt' if host == 'claude' else 'message'): task},
                       'tool_response': ({'agentId': 'agent-1'} if host == 'claude' else {'agent_id': 'thread-1'})}
            payload['tool_input']['subagent_type' if host == 'claude' else 'agent_type'] = 'reviewer'
            with patch.object(hook.sys, 'stderr'):
                self.assertTrue(hook.record(payload, host))
        data = json.loads((run / 'usage.json').read_text())
        bindings = [item for item in data['observations'].values() if item['kind'] == 'phase_binding']
        self.assertEqual({'agent-1', 'thread-1'}, {item['agent_id'] for item in bindings})
        self.assertEqual({'inherit'}, {item['configured_model'] for item in bindings})
        self.assertNotIn('private task', json.dumps(data))
        payload['tool_input']['message'] = 'private task'
        self.assertFalse(hook.record(payload, 'codex'))
        payload['tool_input']['message'] = task
        payload['agent_id'] = 'nested-agent'
        self.assertFalse(hook.record(payload, 'codex'))
        reference = {'run_dir': str(run), 'phase_id': 'claude-phase'}
        resumed = {'hook_event_name': 'PreToolUse', 'tool_name': 'SendMessage', 'cwd': str(self.root),
                   'session_id': 'session-1', 'tool_use_id': 'resume-call',
                   'tool_input': {'content': 'SHIP_USAGE=' + json.dumps(reference), 'recipient': 'agent-1'}}
        self.assertTrue(hook.record(resumed, 'claude'))
        data = json.loads((run / 'usage.json').read_text())
        self.assertTrue(any(item.get('tool_use_id') == 'resume-call' and item.get('agent_id') == 'agent-1'
                            for item in data['observations'].values()))

    def test_stop_captures_only_matching_open_agent_phase(self):
        scripts = self.root / '.agents/workflows/ship-fix/scripts'
        shutil.copytree(Path(__file__).resolve().parents[1], scripts, ignore=shutil.ignore_patterns('tests', '__pycache__'))
        shutil.copytree(Path(__file__).resolve().parents[2] / 'lib', scripts.parent / 'lib',
                        ignore=shutil.ignore_patterns('__pycache__'))
        run = self.root / 'plans/.fix-runs/run-1'
        (run / 'telemetry').mkdir(parents=True)
        (run / 'run.json').write_text(json.dumps({'run_id': 'run-1', 'usage_schema_version': 1}))
        (run / 'telemetry/review-start.json').write_text('{}')
        store.merge_locked(run, 'run-1', [{'kind': 'phase_binding', 'host': 'codex', 'phase_id': 'review',
                                           'session_id': 'session-1', 'agent_id': 'agent-1'}])
        payload = {'hook_event_name': 'SubagentStop', 'cwd': str(self.root), 'session_id': 'session-1',
                   'agent_id': 'agent-1'}
        def load_fixture(name, _path):
            return state if name == 'usage_stop_state' else store
        with patch.object(hook, 'load', side_effect=load_fixture), patch.object(state, 'capture_usage_locked') as capture:
            self.assertEqual(1, hook.record_stop(payload, 'codex'))
            capture.assert_called_once()
            payload['agent_id'] = 'unrelated-agent'
            self.assertEqual(0, hook.record_stop(payload, 'codex'))
            (run / 'telemetry/review-end.json').write_text('{}')
            payload['agent_id'] = 'agent-1'
            self.assertEqual(0, hook.record_stop(payload, 'codex'))

    def test_claude_stop_binds_pre_dispatch_tool_id_from_metadata(self):
        scripts = self.root / '.agents/workflows/ship-fix/scripts'
        shutil.copytree(Path(__file__).resolve().parents[1], scripts, ignore=shutil.ignore_patterns('tests', '__pycache__'))
        shutil.copytree(Path(__file__).resolve().parents[2] / 'lib', scripts.parent / 'lib',
                        ignore=shutil.ignore_patterns('__pycache__'))
        run = self.root / 'plans/.fix-runs/run-1'
        (run / 'telemetry').mkdir(parents=True)
        (run / 'run.json').write_text(json.dumps({'run_id': 'run-1', 'usage_schema_version': 1}))
        (run / 'telemetry/review-start.json').write_text(json.dumps({
            'run_id': 'run-1', 'phase_id': 'review', 'event': 'phase-start', 'session_id': 'session-1'}))
        prompt = 'SHIP_USAGE=' + json.dumps({'run_dir': str(run), 'phase_id': 'review'})
        dispatch = {'hook_event_name': 'PreToolUse', 'tool_name': 'Agent', 'cwd': str(self.root),
                    'session_id': 'session-1', 'tool_use_id': 'call-1', 'tool_input': {'prompt': prompt}}
        self.assertTrue(hook.record(dispatch, 'claude'))
        transcript = self.root / 'sessions/session-1/subagents/agent-author.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.with_suffix('.meta.json').write_text(json.dumps({'toolUseId': 'call-1'}))
        stopped = {'hook_event_name': 'SubagentStop', 'cwd': str(self.root), 'session_id': 'session-1',
                   'agent_id': 'author', 'agent_transcript_path': str(transcript)}
        def load_fixture(name, _path):
            return state if name == 'usage_stop_state' else store
        with patch.object(hook, 'load', side_effect=load_fixture), patch.object(state, 'capture_usage_locked') as capture:
            self.assertEqual(1, hook.record_stop(stopped, 'claude'))
            capture.assert_called_once()
        data = json.loads((run / 'usage.json').read_text())
        self.assertTrue(any(item.get('agent_id') == 'author' and item.get('tool_use_id') == 'call-1'
                            for item in data['observations'].values()))

    def test_precontract_dispatch_requires_matching_marker_policy(self):
        scripts = self.root / '.agents/workflows/ship-fix/scripts'
        shutil.copytree(Path(__file__).resolve().parents[1], scripts, ignore=shutil.ignore_patterns('tests', '__pycache__'))
        shutil.copytree(Path(__file__).resolve().parents[2] / 'lib', scripts.parent / 'lib',
                        ignore=shutil.ignore_patterns('__pycache__'))
        run = self.root / 'plans/.ship-runs/run-1'
        (run / 'telemetry').mkdir(parents=True)
        (run / 'run.json').write_text(json.dumps({'run_id': 'run-1', 'usage_schema_version': 1}))
        policy = {'repo_paths': {'api': str(self.root)}, 'read_excludes': {'api': ['private']}}
        (run / 'slicer-draft.json').write_text(json.dumps({'slicer_draft': True, **policy}))
        (run / 'telemetry/slicer-proposal-one-start.json').write_text(json.dumps({
            'run_id': 'run-1', 'phase_id': 'slicer-proposal-one', 'event': 'phase-start', 'session_id': 'session-1'}))
        reference = {'run_dir': str(run), 'phase_id': 'slicer-proposal-one'}
        payload = {'hook_event_name': 'PreToolUse', 'tool_name': 'Agent', 'cwd': str(self.root),
                   'session_id': 'session-1', 'tool_use_id': 'call-1',
                   'tool_input': {'prompt': 'SHIP_USAGE=' + json.dumps(reference)}}
        self.assertFalse(hook.record(payload, 'claude'))
        payload['tool_input']['prompt'] = 'SHIP_USAGE=' + json.dumps({**reference, 'read_policy': {}})
        with self.assertRaisesRegex(ValueError, 'read policy'):
            hook.record(payload, 'claude')
        payload['tool_input']['prompt'] = 'SHIP_USAGE=' + json.dumps({**reference, 'read_policy': policy})
        self.assertTrue(hook.record(payload, 'claude'))
        data = json.loads((run / 'usage.json').read_text())
        self.assertTrue(any(item.get('tool_use_id') == 'call-1' for item in data['observations'].values()))
        self.assertNotIn('read_policy', json.dumps(data))

    def test_interrupt_captures_active_session_without_open_agent(self):
        scripts = self.root / '.agents/workflows/ship-fix/scripts'
        shutil.copytree(Path(__file__).resolve().parents[1], scripts, ignore=shutil.ignore_patterns('tests', '__pycache__'))
        shutil.copytree(Path(__file__).resolve().parents[2] / 'lib', scripts.parent / 'lib',
                        ignore=shutil.ignore_patterns('__pycache__'))
        run = self.root / 'plans/.fix-runs/run-1'
        run.mkdir(parents=True)
        (run / 'run.json').write_text(json.dumps({'run_id': 'run-1', 'usage_schema_version': 1}))
        store.merge_locked(run, 'run-1', [{'kind': 'session', 'host': 'codex', 'event': 'enter',
                                           'session_id': 'session-1', 'at': '2026-11-29T00:00:00+00:00'}])
        payload = {'hook_event_name': 'Interrupt', 'cwd': str(self.root), 'session_id': 'session-1'}
        def load_fixture(name, _path):
            return state if name == 'usage_stop_state' else store
        with patch.object(hook, 'load', side_effect=load_fixture), patch.object(state, 'capture_usage_locked') as capture:
            self.assertEqual(1, hook.record_stop(payload, 'codex'))
            capture.assert_called_once()
            (run / 'completion.json').write_text('{}')
            self.assertEqual(0, hook.record_stop(payload, 'codex'))
        artifact = json.loads((run / 'usage.json').read_text())
        self.assertTrue(any(item.get('kind') == 'session_observation' for item in artifact['observations'].values()))


if __name__ == "__main__":
    unittest.main()
