"""Check that the decomposed device-management model preserves its reviewed effect and capabilities."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from common.platform_paths import resolve_app_model_root
from validate_threshold_candidate import validate

APP_ROOT = Path(__file__).resolve().parents[1]
MODEL_ROOT = resolve_app_model_root('device-management')


class ThresholdDraftBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='threshold-definition-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        shutil.copytree(MODEL_ROOT / 'definition', self.root / 'definition')
        shutil.copytree(APP_ROOT / 'fixtures/threshold-v3', self.root / 'fixtures/threshold-v3')

    def edit(self, name, change):
        path = self.root / name
        value = json.loads(path.read_text(encoding='utf-8'))
        change(value)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')

    def test_valid_decomposed_model_passes(self):
        facts = validate(self.root, self.root)
        self.assertEqual(facts['entities'], 6)
        self.assertEqual(facts['fields'], 108)
        self.assertEqual(facts['pages'], 12)
        self.assertEqual(facts['dataSources'], 15)
        self.assertEqual(facts['standardExposedOperations'], 24)
        self.assertEqual(facts['activeBlocks'], 8)

    def test_rejects_missing_maintenance_assertion_or_check(self):
        self.edit('definition/application/entities/maintenance.json',
                  lambda value: value['writeRules'].__setitem__('assertions', []))
        with self.assertRaisesRegex(ValueError, 'alarm-matches-device'):
            validate(self.root, self.root)

        tmp = tempfile.TemporaryDirectory(prefix='threshold-checks-test-')
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        shutil.copytree(MODEL_ROOT / 'definition', root / 'definition')
        shutil.copytree(APP_ROOT / 'fixtures/threshold-v3', root / 'fixtures/threshold-v3')
        mpath = root / 'definition/application/entities/maintenance.json'
        mdata = json.loads(mpath.read_text(encoding='utf-8'))
        mdata['writeRules']['checks'] = []
        mpath.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'completedAt'):
            validate(root, root)

    def test_rejects_unreviewed_binding(self):
        self.edit('definition/application/entities/telemetry.json',
                  lambda value: value.update(blockInfo=[{'key': 'bad', 'scriptKey': 'telemetry.evaluateThresholds'}]))
        with self.assertRaises(Exception):
            validate(self.root, self.root)

    def test_rejects_alarm_create_even_with_twenty_four_operations(self):
        def change_alarm(value):
            for op in value['serviceExpose']['capabilities']:
                if op['key'] == 'create':
                    op['enabled'] = True

        def change_maint(value):
            for op in value['serviceExpose']['capabilities']:
                if op['key'] == 'create':
                    op['enabled'] = False

        self.edit('definition/application/entities/alarm.json', change_alarm)
        self.edit('definition/application/entities/maintenance.json', change_maint)
        with self.assertRaisesRegex(ValueError, 'must not expose alarm creation'):
            validate(self.root, self.root)

    def test_rejects_rule_drift_between_binding_and_oracle(self):
        self.edit('fixtures/threshold-v3/cases.json', lambda value: value['rules'][0].update(upper=80))
        with self.assertRaisesRegex(ValueError, 'rules disagree'):
            validate(self.root, self.root)

    def test_rejects_injected_alarm_fixture(self):
        self.edit('fixtures/threshold-v3/bootstrap.json', lambda value: value['alarm'].append({'code': 'FAKE-ALARM'}))
        with self.assertRaisesRegex(ValueError, 'no injected alarms'):
            validate(self.root, self.root)

    def test_rejects_empty_or_reserved_catalog(self):
        for bad in ('', '  ', 'inner', 'INNER'):
            with self.subTest(catalog=bad):
                tmp = tempfile.TemporaryDirectory(prefix='threshold-catalog-test-')
                self.addCleanup(tmp.cleanup)
                root = Path(tmp.name)
                shutil.copytree(self.root / 'definition', root / 'definition')
                shutil.copytree(self.root / 'fixtures', root / 'fixtures')
                path = root / 'definition/application/metadata.json'
                data = json.loads(path.read_text(encoding='utf-8'))
                data['catalog'] = bad
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'catalog'):
                    validate(root, root)


if __name__ == '__main__':
    unittest.main()
