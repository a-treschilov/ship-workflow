"""Viewer analysis result decisions without run artifacts."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "ship_view.py"
spec = importlib.util.spec_from_file_location("ship_view_unit", path)
view = importlib.util.module_from_spec(spec)
spec.loader.exec_module(view)


class ViewerUnitTests(unittest.TestCase):
    def setUp(self):
        self.viewer = view.Viewer("/project")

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
