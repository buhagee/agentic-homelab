"""Renovate refreshes only release data even after it has edited the version."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from test_update_native_runtime import make_tar_gz

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('refresh_native_release', ROOT / 'scripts/maintenance/refresh-openchamber-release.py')
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


class RefreshNativeReleaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assets = self.root / 'infrastructure/dev-agent'
        self.runtime = self.assets / 'runtime/openchamber'
        self.runtime.mkdir(parents=True)
        self.release = self.assets / 'release.json'
        self.release.write_text(json.dumps({'schema': 1, 'openchamber': {'version': '2.8.2'},
                                           'opencode': {'version': '2.4.3'}}))
        self.probe = self.assets / 'deployment_probe.py'
        self.probe.write_text('# unchanged privileged code\n')
        (self.runtime / 'package-lock.json').write_bytes(b'old-lock')

    def test_opencode_refresh_downloads_both_exact_assets_without_editing_probe(self):
        payload = make_tar_gz([('opencode', b'synthetic payload')])
        def download(url, path):
            path.write_bytes(payload)
            return hashlib.sha256(payload).hexdigest()
        with patch.object(refresh.updater, 'download_file', side_effect=download) as call:
            refresh.refresh(self.root, '2.4.3', opencode=True)
        self.assertEqual(call.call_count, 2)
        result = json.loads(self.release.read_text())
        self.assertEqual(set(result['opencode']['assets']), {'x64', 'arm64'})
        self.assertEqual(result['opencode']['assets']['arm64']['sha256'], hashlib.sha256(payload).hexdigest())
        self.assertEqual(self.probe.read_text(), '# unchanged privileged code\n')
        self.assertEqual((self.runtime / 'package-lock.json').read_bytes(), b'old-lock')

    def test_openchamber_refresh_checks_manifest_and_updates_only_lock_data(self):
        manifest = b'{"name":"@openchamber/web","version":"2.8.2"}'
        payload = make_tar_gz([('package/package.json', manifest)])
        def download(url, path):
            path.write_bytes(payload)
            return hashlib.sha256(payload).hexdigest()
        with patch.object(refresh.updater, 'download_file', side_effect=download), \
             patch.object(refresh.updater, 'generate_lockfile', return_value=b'new-lock'):
            refresh.refresh(self.root, '2.8.2')
        result = json.loads(self.release.read_text())
        self.assertEqual(result['openchamber']['manifest_sha256'], hashlib.sha256(manifest).hexdigest())
        self.assertEqual((self.runtime / 'package-lock.json').read_bytes(), b'new-lock')
        self.assertEqual(self.probe.read_text(), '# unchanged privileged code\n')

    def test_invalid_version_never_downloads(self):
        with patch.object(refresh.updater, 'download_file') as call, self.assertRaises(ValueError):
            refresh.refresh(self.root, '2.4.3;bad', opencode=True)
        call.assert_not_called()
