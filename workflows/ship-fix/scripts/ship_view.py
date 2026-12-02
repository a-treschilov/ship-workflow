#!/usr/bin/env python3
"""Read-only local browser for installed ship/fix run artifacts."""
import argparse
import importlib.util
import json
import mimetypes
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import webbrowser

ASSETS = Path(__file__).resolve().parent.parent / 'view'
_state_spec = importlib.util.spec_from_file_location('ship_view_state', Path(__file__).resolve().with_name('ship_state.py'))
_state = importlib.util.module_from_spec(_state_spec)
_state_spec.loader.exec_module(_state)
_snapshot_spec = importlib.util.spec_from_file_location("ship_view_snapshot", ASSETS / "snapshot.py")
_snapshot = importlib.util.module_from_spec(_snapshot_spec)
_snapshot_spec.loader.exec_module(_snapshot)


def read_json(path, warnings, cache=None):
    try:
        with _state.capture_open(path) as handle:
            data = json.loads(handle.read().decode('utf-8'))
        if not isinstance(data, dict):
            raise ValueError('expected object')
        if cache is not None:
            cache[path] = data
        return data
    except (OSError, ValueError) as error:
        cached = cache is not None and path in cache and not path.is_symlink() and path.is_file()
        suffix = ' (showing last readable version of this file)' if cached else ' (data unavailable)'
        warnings.append(f'{path.name}: {error}{suffix}')
        if cached:
            return cache[path]
        return {}


def run_files(run, warnings):
    """List regular run-local files with one metadata observation per file."""
    files = []
    for path in run.rglob('*'):
        try:
            info = path.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and path.resolve().is_relative_to(run):
                files.append((path, info))
        except OSError as error:
            warnings.append(f'{path.name}: {error} (data unavailable)')
    return sorted(files, key=lambda item: item[0])


class Viewer:
    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()
        self.json_cache = {}
        self.analyses = {}
        self.lock = threading.Lock()

    def runs(self):
        result = []
        for workflow in ('ship', 'fix'):
            root = (self.workspace / 'plans' / f'.{workflow}-runs').resolve()
            if not root.is_dir():
                continue
            for run in root.iterdir():
                if not run.is_dir() or run.is_symlink():
                    continue
                if not (any((run / name).is_file() for name in ('run.json', 'contract.json', 'scope.json', 'brief.md'))
                        or any(run.glob('telemetry/*-start.json'))
                        or any(run.glob('*/state-*.json'))
                        or any(run.glob('*/round-*-findings.json'))):
                    continue
                warnings = []
                meta = read_json(run / 'run.json', warnings)
                contract = read_json(run / 'contract.json', warnings)
                times = [info.st_mtime for _, info in run_files(run, warnings)]
                latest = {}
                for path in run.glob('*/state-*.json'):
                    match = re.fullmatch(r'state-(\d+)\.json', path.name)
                    if match and not path.is_symlink():
                        repo = path.parent.name
                        if repo not in latest or int(match[1]) > latest[repo][0]:
                            latest[repo] = (int(match[1]), read_json(path, []).get('status'))
                result.append({'workflow': workflow, 'id': run.name, 'run_id': meta.get('run_id', run.name),
                               'goal': meta.get('goal') or meta.get('description') or meta.get('plan_path') or contract.get('goal') or contract.get('objective') or run.name,
                               'statuses': [item[1] for item in latest.values() if item[1]],
                               'updated': max(times, default=run.stat().st_mtime), 'warnings': warnings})
        return sorted(result, key=lambda x: x['updated'], reverse=True)

    def resolve(self, workflow, name):
        if workflow not in ('ship', 'fix') or not name or name in ('.', '..') or '/' in name or '\\' in name:
            raise ValueError('Invalid run')
        root = (self.workspace / 'plans' / f'.{workflow}-runs').resolve()
        path = root / name
        if path.is_symlink() or not path.is_dir() or not path.resolve().is_relative_to(root):
            raise ValueError('Run not found')
        return path.resolve()

    def snapshot(self, workflow, name):
        return _snapshot.snapshot(self.resolve(workflow, name), workflow, name, self.json_cache, read_json, run_files)

    def analysis(self, workflow, name, signature):
        self.resolve(workflow, name)
        key = (workflow, name)
        with self.lock:
            entry = self.analyses.get(key, {})
            now = time.time()
            if not entry.get('running') and (not entry or now - entry.get('started', 0) >= 10):
                entry = dict(entry, running=True, started=now)
                self.analyses[key] = entry
                threading.Thread(target=self._analyze, args=(key, signature), daemon=True).start()
            return dict(entry, stale=entry.get('signature') != signature)

    def _analyze(self, key, signature):
        workflow, name = key
        analyzer = self.workspace / '.agents/skills/ship-analyze/analyze.py'
        try:
            proc = subprocess.run([sys.executable, '-I', '-B', str(analyzer), '--workspace', str(self.workspace),
                                   '--workflow', workflow, '--run', name], capture_output=True, text=True, timeout=120)
            if proc.returncode:
                raise ValueError(proc.stderr.strip() or 'Analysis failed')
            data = json.loads(proc.stdout)
            if not isinstance(data, dict) or not isinstance(data.get('run_dir'), str) or not data['run_dir']:
                raise ValueError('Analyzer returned an invalid run directory')
            if Path(data['run_dir']).resolve() != self.resolve(workflow, name):
                raise ValueError('Analyzer resolved a different run')
            result = {'data': data, 'error': None}
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            result = {'data': None, 'error': str(error)}
        with self.lock:
            self.analyses[key].update(result, running=False, signature=signature, computed_at=time.time())

    def artifact(self, workflow, name, rel):
        run = self.resolve(workflow, name)
        if not isinstance(rel, str) or not rel:
            raise ValueError('Invalid artifact')
        candidate = Path(os.path.abspath(run / rel))
        if not candidate.is_relative_to(run):
            raise ValueError('Invalid artifact')
        try:
            with _state.capture_open(candidate) as handle:
                if os.fstat(handle.fileno()).st_size > 2_000_000:
                    raise ValueError('Artifact exceeds 2 MB')
                content = handle.read(2_000_001)
        except FileNotFoundError as error:
            raise ValueError('Artifact not found') from error
        except OSError as error:
            raise ValueError('Invalid artifact') from error
        if len(content) > 2_000_000:
            raise ValueError('Artifact exceeds 2 MB')
        return content.decode('utf-8', errors='replace')


def handler(viewer):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            def arg(key):
                return query.get(key, [''])[0]
            try:
                if parsed.path == '/api/runs':
                    self.send_json(viewer.runs())
                elif parsed.path == '/api/run':
                    self.send_json(viewer.snapshot(arg('workflow'), arg('id')))
                elif parsed.path == '/api/analysis':
                    self.send_json(viewer.analysis(arg('workflow'), arg('id'), arg('signature')))
                elif parsed.path == '/api/artifact':
                    self.send_json({'content': viewer.artifact(arg('workflow'), arg('id'), arg('path'))})
                elif parsed.path in ('/', '/app.js', '/api.js', '/common.js', '/activity.js',
                                     '/analytics.js', '/overview.js', '/style.css'):
                    path = ASSETS / ('index.html' if parsed.path == '/' else parsed.path[1:])
                    body = path.read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'text/plain')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)
            except (ValueError, OSError) as error:
                self.send_json({'error': str(error)}, 400)

        def send_json(self, data, status=200):
            body = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', default=os.environ.get('SHIP_ROOT') or os.getcwd())
    parser.add_argument('--port', type=int)
    parser.add_argument('--no-open', action='store_true')
    args = parser.parse_args()
    workspace = Path(args.workspace).expanduser().resolve()
    if not (workspace / '.agents').is_dir():
        parser.error('project root must contain .agents')
    viewer = Viewer(workspace)
    try:
        server = ThreadingHTTPServer(('127.0.0.1', args.port if args.port is not None else 8765), handler(viewer))
    except OSError:
        if args.port is not None:
            raise
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(viewer))
    url = f'http://127.0.0.1:{server.server_port}/'
    print(f'Run Explorer: {url} (Ctrl+C to stop)', flush=True)
    if not args.no_open:
        try:
            webbrowser.open(url)
        except webbrowser.Error:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
