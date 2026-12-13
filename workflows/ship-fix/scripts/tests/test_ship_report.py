"""Canonical accounting and historical certification must survive presentation."""

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve()
INSTALLED = HERE.parents[4].name == ".agents"
WORKSPACE = HERE.parents[5] if INSTALLED else HERE.parents[4]
SKILLS = WORKSPACE / (".agents/skills" if INSTALLED else "skills")
DIRECTORY = SKILLS / "ship-analyze"


def load(name):
    spec = importlib.util.spec_from_file_location("test_" + name, DIRECTORY / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


report = load("report")
analyzer = load("analyze")


class ReportTests(unittest.TestCase):
    def test_transcript_skips_non_object_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            transcript = Path(temporary) / 'transcript.jsonl'
            transcript.write_text('[]\nnull\n42\n{"type":"assistant","message":{"content":[]}}\n')
            self.assertEqual(1, len(list(analyzer.iter_jsonl(transcript))))
            self.assertEqual([], analyzer.scan_main_transcript(transcript)['results'])

    def test_transcript_skips_malformed_tool_fields_and_keeps_valid_events(self):
        records = [
            {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': [], 'name': 'Bash', 'input': {}},
                {'type': 'tool_use', 'id': 'bad', 'name': 'Bash', 'input': {'command': 1}},
                {'type': 'tool_use', 'id': 'questions', 'name': 'AskUserQuestion', 'input': {'questions': 2}},
                {'type': 'tool_use', 'id': 'good', 'name': 'Bash', 'input': {'command': 'go test ./...'}},
            ]}},
            {'message': {'content': [{'type': 'tool_result', 'tool_use_id': []}]}, 'toolUseResult': {'stdout': ''}},
        ]
        with tempfile.TemporaryDirectory() as temporary:
            transcript = Path(temporary) / 'transcript.jsonl'
            transcript.write_text(''.join(json.dumps(record) + '\n' for record in records))
            result = analyzer.scan_main_transcript(transcript)
        self.assertEqual(['go test ./...'], [gate['command'] for gate in result['gates']])

    def test_legacy_subagent_transcript_retains_review_summary(self):
        with tempfile.TemporaryDirectory() as temporary:
            session = Path(temporary) / 'session.jsonl'
            directory = session.parent / session.stem / 'subagents'
            directory.mkdir(parents=True)
            (directory / 'agent-one.meta.json').write_text(json.dumps({'agentType': 'reviewer'}))
            (directory / 'agent-one.jsonl').write_text(json.dumps({
                'type': 'assistant', 'message': {'model': 'example', 'content':
                    '1 findings: 0 Critical, 1 Warning, 0 Suggestion'}}) + '\n')
            models, reports = analyzer.scan_subagents(session)
        self.assertEqual({'reviewer': {'example': 1}}, models)
        self.assertEqual(1, reports[0]['findings']['by_severity']['Warning'])

    def test_cli_continues_after_invalid_finding_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            run = root / 'plans/.fix-runs/sample'
            (run / 'api').mkdir(parents=True)
            (run / 'run.json').write_text(json.dumps({'run_id': 'sample'}))
            (run / 'contract.json').write_text(json.dumps({'schema_version': 2, 'run_id': 'sample',
                                                          'workflow': 'fix', 'repos': ['api']}))
            (run / 'api/round-1-findings.json').write_text(json.dumps({
                'findings': [{'id': 'one', 'status': [], 'category': 'logic'}]}))
            (run / 'api/round-2-findings.json').write_text(json.dumps({'findings': []}))
            result = subprocess.run([sys.executable, '-I', '-B', str(DIRECTORY / 'analyze.py'),
                                     '--workspace', str(root), '--workflow', 'fix', '--run', 'sample', '--no-cost'],
                                    capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            rounds = json.loads(result.stdout)['accuracy']['api']['rounds']
            self.assertTrue(rounds['1']['findings']['invalid'])
            self.assertIsNone(rounds['1']['findings']['total'])
            self.assertEqual(0, rounds['2']['findings']['total'])

    def test_invalid_finding_fields_leave_round_unavailable(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = Path(temporary)
            repo = run / 'api'
            repo.mkdir()
            (repo / 'round-1-findings.json').write_text(json.dumps({
                'findings': [{'id': 'one', 'status': [], 'category': 'logic'}]}))
            result = analyzer.scan_run_history(run)
            self.assertTrue(result['api']['rounds']['1']['findings']['invalid'])
            self.assertIsNone(result['api']['final_open'])

    def test_analysis_does_not_read_run_artifact_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            run = root / 'plans/.fix-runs/sample'
            (run / 'api').mkdir(parents=True)
            private_meta = root / 'private-meta.json'
            private_meta.write_text(json.dumps({'run_id': 'sample', 'plan_path': 'private-meta-secret',
                                                'schema_version': 2, 'usage_schema_version': 1,
                                                'workflow': 'fix', 'repos': ['api']}))
            private_state = root / 'private-state.json'
            private_state.write_text(json.dumps({'status': 'private-state-secret'}))
            (run / 'run.json').symlink_to(private_meta)
            (run / 'api/state-1.json').symlink_to(private_state)
            (run / 'contract.json').write_text(json.dumps({'schema_version': 2, 'run_id': 'sample',
                                                          'workflow': 'fix', 'repos': ['api']}))
            result = subprocess.run([sys.executable, '-I', '-B', str(DIRECTORY / 'analyze.py'),
                                     '--workspace', str(root), '--workflow', 'fix', '--run', 'sample', '--no-cost'],
                                    capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertNotIn('private-meta-secret', result.stdout)
            self.assertNotIn('private-state-secret', result.stdout)
            report_data = json.loads(result.stdout)
            self.assertIsNone(report_data['plan_path'])
            self.assertIsNone(report_data['telemetry']['repo_status']['api']['status'])

    def test_latest_run_handles_naive_start_time(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = root / 'old'
            current = root / 'current'
            old.mkdir()
            current.mkdir()
            (old / 'run.json').write_text(json.dumps({'started_at': '2020-01-01T00:00:00'}))
            (current / 'run.json').write_text(json.dumps({'started_at': '2099-01-01T00:00:00Z'}))
            with patch.object(analyzer, 'RUNS_DIR', root):
                selected, _ = analyzer.resolve_run('latest')
            self.assertEqual(current, selected)




    def test_exact_run_name_precedes_ambiguous_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'run').mkdir()
            (root / 'run-other').mkdir()
            with patch.object(analyzer, 'RUNS_DIR', root):
                self.assertEqual('run', analyzer.resolve_run('run')[0].name)
                with self.assertRaises(SystemExit):
                    analyzer.resolve_run('ru')

    def test_explicit_workspace_reports_missing_run(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-I", "-B", str(DIRECTORY / "analyze.py"),
                                     "--workspace", directory, "--run", "missing"],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("no run directory matching", result.stderr)
            self.assertIn(directory, result.stderr)
















if __name__ == "__main__":
    unittest.main()
