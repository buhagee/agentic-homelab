"""Exercise the separate delivery worker without SMTP or production state."""
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('watchdog_notify', ROOT / 'scripts/maintenance/watchdog_notify.py')
notify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notify)


class WatchdogMailTests(unittest.TestCase):
    def setUp(self):
        # CI may run as a non-root user and /tmp is sticky/world-writable.
        # Test production ancestor validation separately; use a disposable
        # private home for the integration test and patch only the ancestors.
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'watchdog-incidents.sqlite'
        self.path.touch(mode=0o600)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE watchdog_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, phase TEXT, reason TEXT, created_utc INTEGER)')
            db.executemany('INSERT INTO watchdog_outbox(phase,reason,created_utc) VALUES (?,?,?)',
                           [('failed', 'recovering-hung-application', 100),
                            ('recovered', 'automatic', 200)])
        self.mail = []

    def drain(self, deliver):
        # Allow normal fixture ancestors without changing actual system files.
        # The actual private directory and file/lock checks are not mocked.
        original = Path.lstat
        root = self.root
        uid = os.geteuid()
        def metadata(path):
            if path in root.parents:
                from types import SimpleNamespace
                return SimpleNamespace(st_mode=0o40755, st_uid=uid)
            return original(path)
        with patch.object(Path, 'lstat', metadata):
            return notify.drain(self.path, deliver, uid=uid)

    def count(self):
        with sqlite3.connect(self.path) as db:
            return db.execute('SELECT count(*) FROM watchdog_outbox').fetchone()[0]

    def test_smtp_failure_retains_pair_then_no_duplicates(self):
        def fail(*args):
            raise OSError('unavailable')
        with self.assertRaises(OSError):
            self.drain(fail)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.drain(lambda s, b: self.mail.append((s, b))), 2)
        self.assertEqual(self.drain(lambda s, b: self.mail.append((s, b))), 0)
        self.assertEqual([s for s, _ in self.mail],
                         ['Qacey OpenChamber watchdog failed', 'Qacey OpenChamber watchdog recovered'])
        self.assertIn('Automatic recovery succeeded', self.mail[1][1])

    def test_smtp_runs_without_database_write_lock_and_limit_is_two(self):
        def deliver(subject, body):
            if not self.mail:
                with sqlite3.connect(self.path, timeout=0.1) as db:
                    db.execute('INSERT INTO watchdog_outbox(phase,reason,created_utc) VALUES (?,?,?)',
                               ('failed', 'app-failed-manual-review', 300))
            self.mail.append(subject)
        self.assertEqual(self.drain(deliver), 2)
        self.assertEqual(self.count(), 1)

    def test_reject_symlink_database(self):
        real = self.path.with_name('other')
        self.path.rename(real)
        self.path.symlink_to(real)
        with self.assertRaises(ValueError):
            self.drain(lambda *_: self.fail('unexpected delivery'))

    def test_second_delivery_worker_cannot_replay_inflight_mail(self):
        import fcntl
        lock = self.path.with_name('watchdog-mail.lock')
        lock.touch(mode=0o600)
        with lock.open('r+b') as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.drain(lambda *_: self.fail('duplicate delivery')), 0)
        self.assertEqual(self.count(), 2)
