"""Build a read-only snapshot of run artifacts."""

import hashlib
import json
from pathlib import Path
import re


def snapshot(run, workflow, name, cache, read_json, run_files):
    warnings = []
    meta = read_json(run / 'run.json', warnings, cache)
    contract = read_json(run / 'contract.json', warnings, cache)
    phases, states, artifacts, schedules = {}, [], [], []
    files = run_files(run, warnings)
    for path, info in files:
        rel = path.relative_to(run).as_posix()
        artifacts.append({'id': rel, 'size': info.st_size})
        if path.parent.name == 'telemetry' and path.suffix == '.json':
            event = read_json(path, warnings, cache)
            if 'at' in event and event['at'] is not None and not isinstance(event['at'], str):
                warnings.append(f'{path.name}: invalid phase time (data unavailable)')
                event = {**event, 'at': None}
            phase_id = event.get('phase_id')
            if isinstance(phase_id, str) and event.get('event') in ('phase-start', 'phase-end'):
                phases.setdefault(phase_id, {})[event['event']] = event
        elif re.fullmatch(r'state-\d+\.json', path.name):
            state = read_json(path, warnings, cache)
            states.append({'path': rel, 'sequence': int(path.stem.split('-')[-1]), 'data': state})
        elif path.name == 'slices-approved.json':
            schedule = read_json(path, warnings, cache)
            schedules.append({'path': rel, 'data': schedule})
    bindings = contract.get('slice_schedules')
    for binding in (bindings if isinstance(bindings, dict) else {}).values():
        if not isinstance(binding, dict) or not isinstance(binding.get('path'), str):
            continue
        path = Path(binding['path'])
        if not path.is_absolute():
            path = run / path
        resolved = path.resolve()
        known = next((item for item, _ in files if item.resolve() == resolved), None)
        if known is not None and all(item['path'] != known.relative_to(run).as_posix() for item in schedules):
            schedules.append({'path': known.relative_to(run).as_posix(), 'data': read_json(known, warnings, cache)})
    timeline = []
    for phase_id, events in phases.items():
        start, end = events.get('phase-start'), events.get('phase-end')
        source = start or end
        timeline.append({'id': phase_id, 'phase': source.get('phase'), 'repo': source.get('repo'),
                         'slice_id': source.get('slice_id'), 'start': start, 'end': end})
    timeline.sort(key=lambda p: (not bool((p['start'] or p['end']).get('at')),
                                 (p['start'] or p['end']).get('at') or '', p['id']))
    states.sort(key=lambda s: (s['path'].rsplit('/', 1)[0], s['sequence']))
    latest = {}
    for item in states:
        latest[item['path'].rsplit('/', 1)[0]] = item['data']
    repos = contract.get('repos') or meta.get('repos') or []
    if not isinstance(repos, list):
        repos = []
    summary = {'repos': [{'name': repo, 'state': latest.get(repo, {})}
                         for repo in repos if isinstance(repo, str)],
               'slices': [{'path': path, 'state': value} for path, value in latest.items()
                          if '/slices/' in path]}
    signature = hashlib.sha256(json.dumps([(path.relative_to(run).as_posix(), info.st_mtime_ns, info.st_size)
                                           for path, info in files]).encode()).hexdigest()
    result = {'workflow': workflow, 'id': name, 'meta': meta, 'contract': contract, 'phases': timeline,
              'states': states, 'schedules': schedules, 'artifacts': artifacts, 'warnings': warnings, 'signature': signature, 'summary': summary,
              'completion': read_json(run / 'completion.json', warnings, cache) if (run / 'completion.json').is_file() else None}
    return result
