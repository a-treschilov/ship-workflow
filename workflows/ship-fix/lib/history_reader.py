"""Read sequential repository and slice lifecycle histories."""

import json
import hashlib
from pathlib import Path
import re


class HistoryReader:
    """Apply inherited read policy and validate event ordering."""

    def __init__(self, state, artifacts, guarded_names):
        self.state = state
        self.artifacts = artifacts
        self.guarded_names = guarded_names

    def guarded_history(self, directory, value, *, pinned=False):
        return self._guarded_events(directory, value, pinned=pinned, include_hash=False)

    def snapshot(self, directory, value):
        return self._guarded_events(directory, value, pinned=True, include_hash=True)

    def _guarded_events(self, directory, value, *, pinned, include_hash):
        directory = Path(directory).absolute()
        events = []
        names = (self.guarded_names(directory, value, pinned=True) if pinned
                 else self.guarded_names(directory, value))
        for name in names:
            match = re.fullmatch(r"state-(\d+)\.json", name)
            if match:
                path = directory / name
                policies = self.artifacts.read_policy(value)
                guarded = self.state.guard_excluded_paths(path, policies, pinned=bool(policies) or pinned)
                if pinned:
                    self.state.require(guarded == path, "Lifecycle history cannot contain symlinks")
                elif not policies:
                    guarded = guarded.resolve()
                with self.state.capture_open(guarded) as handle:
                    data = handle.read()
                record = json.loads(data)
                self.state.require(isinstance(record, dict), "Malformed lifecycle event")
                event = (int(match[1]), path, record)
                if include_hash:
                    event += (hashlib.sha256(data).hexdigest(),)
                events.append(event)
        events.sort()
        self.state.require(
            [event[0] for event in events] == list(range(1, len(events) + 1)),
            "Broken lifecycle event sequence",
        )
        return events

    def history(self, directory, value=None):
        if value is not None and self.artifacts.read_policy(value):
            return self.guarded_history(directory, value)
        events = []
        for path in self.artifacts.guard_path(directory, value).glob("state-*.json"):
            match = re.fullmatch(r"state-(\d+)\.json", path.name)
            if match:
                record = self.state.load(self.artifacts.guard_path(path, value))
                self.state.require(isinstance(record, dict), "Malformed lifecycle event")
                events.append((int(match[1]), path, record))
        events.sort()
        self.state.require(
            [e[0] for e in events] == list(range(1, len(events) + 1)), "Broken lifecycle event sequence"
        )
        return events

    def prior_lifecycle_event(self, events):
        """Return the event before the latest non-registration lifecycle state."""
        lifecycle = [item for item in events if not item[2].get("fix_requirement_amendment_applied")]
        self.state.require(len(lifecycle) >= 2, "Missing preceding lifecycle state")
        return lifecycle[-2]
