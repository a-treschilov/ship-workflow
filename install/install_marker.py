"""Record settings and files owned by an installation."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys


def write_marker(marker, ref, commit, host, root, backup, switching, source):
    root, backup, source = Path(root), Path(backup), Path(source)
    old_marker = backup / '.agents/.ship-version'
    old_version = json.loads(old_marker.read_text()) if old_marker.is_file() else {}
    old_owned = old_version.get('managed_settings', {})
    owned = {} if switching else dict(old_owned)
    names = (['.claude/settings.json'] if host == 'claude' else
             ['.codex/hooks.json'] if host == 'codex' else ['.claude/settings.json', '.codex/hooks.json'])
    for name in names:
        after_path, before_path = root / name, backup / name
        if not after_path.is_file():
            continue
        after = json.loads(after_path.read_text())
        before = json.loads(before_path.read_text()) if before_path.is_file() else {}
        previous = old_owned.get(name, {})
        hooks = {}
        for event, entries in after.get('hooks', {}).items():
            old_entries = before.get('hooks', {}).get(event, [])
            previous_owned = previous.get('hooks', {}).get(event, [])
            added = [entry for entry in entries if entry not in old_entries or entry in previous_owned]
            if added:
                hooks[event] = added
        rules = after.get('permissions', {}).get('allow', [])
        old_rules = before.get('permissions', {}).get('allow', [])
        previous_rules = previous.get('allow', [])
        owned[name] = {'hooks': hooks, 'allow': [rule for rule in rules if rule not in old_rules or rule in previous_rules]}

    files = dict(old_version.get('managed_files', {}))
    relatives = [f'.agents/roles/{role.name}' for role in (source / 'roles').glob('*.md')]
    relatives += ['.agents/platforms/claude/roles.json', '.agents/platforms/codex/roles.json']
    if (source / 'workflows/ship-fix/view/ship-view').is_file():
        relatives.append('ship-view')
    else:
        files.pop('ship-view', None)
    for relative in relatives:
        path = root / relative
        if path.is_file() and not path.is_symlink():
            files[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    record = {'schema_version': 1, 'ref': ref, 'commit': commit, 'host': host,
              'managed_settings': owned, 'managed_files': files,
              'installed_at': datetime.now(timezone.utc).isoformat()}
    Path(marker).write_text(json.dumps(record) + '\n')


if __name__ == '__main__':
    marker, ref, commit, host, root, backup, switching, source = sys.argv[1:]
    write_marker(marker, ref, commit, host, root, backup, switching == '1', source)
