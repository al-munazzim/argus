import importlib.util
import unittest
from pathlib import Path

GATE = Path(__file__).resolve().parents[1] / 'scripts' / 'hermes_work_gate.py'

class GateTests(unittest.TestCase):
    def test_idle_skips_model(self):
        spec = importlib.util.spec_from_file_location('argus_work_gate', GATE)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.to_hermes({'wake': False, 'item': None}), {'wakeAgent': False})

    def test_wake_passes_single_work_item(self):
        spec = importlib.util.spec_from_file_location('argus_work_gate', GATE)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        item = {'id': 'cryptoadvance/specter-desktop#2767', 'fingerprint': '["open","2026-12-03T14:12:30Z"]'}
        self.assertEqual(module.to_hermes({'wake': True, 'item': item}), {'wakeAgent': True, 'item': item})
