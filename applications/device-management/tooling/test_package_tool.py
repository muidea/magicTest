#!/usr/bin/env python3
"""Offline unit tests for device-management packaging and source integrity."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_tool


class DeviceManagementPackageTests(unittest.TestCase):
    def test_source_validation_and_package_integrity(self):
        profile = package_tool.validate_source(package_tool.MODEL_ROOT)
        self.assertEqual(profile['key'], 'device-management')
        pkg_dir = package_tool.MODEL_ROOT / 'package'
        if not (pkg_dir / 'package.zip').is_file():
            self.skipTest('package.zip not built yet')
        checks = json.loads((pkg_dir / 'source-checks.json').read_text(encoding='utf-8'))
        self.assertEqual(checks['entityCount'], 6)
        self.assertEqual(checks['fieldCount'], 108)
        self.assertEqual(checks['pageCount'], 12)
        self.assertEqual(checks['dataSourceCount'], 15)
        self.assertEqual(checks['sourceSHA256'], package_tool.source_fingerprints())
        sums = (pkg_dir / 'SHA256SUMS').read_text(encoding='utf-8').strip().split()[0]
        self.assertEqual(sums, hashlib.sha256((pkg_dir / 'package.zip').read_bytes()).hexdigest())


if __name__ == '__main__':
    unittest.main()
