import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts/setup' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


admin = load('install-codex-admin')
client = load('configure-codex-admin')


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.grant = self.root / 'grant'
        self.enterContext(patch.object(admin, 'GRANT', self.grant))
        self.enterContext(patch.object(admin.foundation, 'HOST_ROOT', self.root))
        self.enterContext(patch.object(admin.foundation, 'ROOT_UID', os.getuid()))
        self.validate = self.enterContext(patch.object(admin, 'validate'))

    def test_preview_install_repeat_and_revoke(self):
        admin.update('dev-agent')
        self.assertFalse(self.grant.exists())
        admin.update('dev-agent', apply=True)
        self.assertIn('dev-agent ALL=(ALL:ALL) NOPASSWD: ALL', self.grant.read_text())
        self.assertEqual(self.grant.stat().st_mode & 0o777, 0o440)
        admin.update('dev-agent', apply=True)
        admin.update('dev-agent', revoke=True)
        self.assertTrue(self.grant.exists())
        admin.update('dev-agent', revoke=True, apply=True)
        self.assertFalse(self.grant.exists())
        admin.update('dev-agent', revoke=True, apply=True)

    def test_conflicting_file_and_symlink_rejected(self):
        self.grant.write_text('unmanaged')
        with self.assertRaises(ValueError):
            admin.update('dev-agent', apply=True)
        self.grant.unlink()
        self.grant.symlink_to(self.root / 'missing')
        with self.assertRaises(ValueError):
            admin.update('dev-agent', apply=True)

    def test_unsafe_parent_rejected(self):
        self.root.chmod(0o777)
        with self.assertRaises(ValueError):
            admin.update('dev-agent', apply=True)

    def test_candidate_validation_failure_leaves_no_grant(self):
        self.validate.side_effect = [None, subprocess.CalledProcessError(1, 'visudo')]
        with self.assertRaises(subprocess.CalledProcessError):
            admin.update('dev-agent', apply=True)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_full_policy_failure_rolls_back_new_grant(self):
        self.validate.side_effect = [None, None, subprocess.CalledProcessError(1, 'visudo')]
        with self.assertRaises(subprocess.CalledProcessError):
            admin.update('dev-agent', apply=True)
        self.assertFalse(self.grant.exists())

    def test_identity_mismatch(self):
        record = self.root / 'identity.json'
        record.write_text(json.dumps(dict(schema=1, ready=True, user='dev-agent',
                                         uid=1001, gid=1001, home='/home/dev-agent')))
        with patch.object(admin, 'IDENTITY', record), patch.object(admin.pwd, 'getpwnam',
                return_value=SimpleNamespace(pw_uid=1002, pw_gid=1001, pw_dir='/home/dev-agent')):
            with self.assertRaises(ValueError):
                admin.account_name()


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_preserves_settings_and_backup_and_is_repeatable(self):
        old = 'model = "existing"\napproval_policy = "never"\n[mcp_servers.example]\nurl = "https://example.org"\n'
        path = self.home / 'config.toml'
        path.write_text(old)
        client.configure(self.home)
        self.assertEqual(path.read_text(), old)
        client.configure(self.home, True)
        new = client.tomllib.loads(path.read_text())
        self.assertEqual(new['model'], 'existing')
        self.assertEqual(new['mcp_servers']['example']['url'], 'https://example.org')
        self.assertEqual(new['approvals_reviewer'], 'user')
        self.assertEqual((self.home / 'config.toml.before-qacey-admin').read_text(), old)
        client.configure(self.home, True)

    def test_linked_config_rejected(self):
        (self.home / 'config.toml').symlink_to(self.home / 'missing')
        with self.assertRaises(ValueError):
            client.configure(self.home, True)

    def test_existing_rule_conflict_preserved(self):
        rules = self.home / 'rules'
        rules.mkdir()
        target = rules / 'qacey-admin.rules'
        target.write_text('custom rule')
        with self.assertRaises(ValueError):
            client.configure(self.home, True)
        self.assertEqual(target.read_text(), 'custom rule')
        self.assertFalse((self.home / 'config.toml').exists())

    def test_complex_key_representation_requires_manual_review(self):
        with self.assertRaises(ValueError):
            client.render_config('"approval_policy" = "never"\n')
