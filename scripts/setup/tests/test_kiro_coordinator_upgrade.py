import fcntl
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[3] / "infrastructure/kiro-vm/maintenance/upgrade-reboot.py"
spec = importlib.util.spec_from_file_location("kiro_reboot_upgrade", SCRIPT)
up = importlib.util.module_from_spec(spec)
spec.loader.exec_module(up)


class CoordinatorUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lib = self.root / "lib"
        self.lib.mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.target = self.lib / "reboot-coordinator.py"
        self.target.write_bytes(b"old")
        self.target.chmod(0o644)
        self.enterContext(patch.object(up, "TARGET", self.target))
        self.enterContext(patch.object(up, "STATE", self.state))
        self.enterContext(patch.object(up, "RECEIPT", self.root / "pending"))
        # Temporary directories sit under /tmp. Exercise the same ownership tests
        # starting at the test root, without imposing root mode on shared /tmp.
        def dirs(path):
            for part in (self.root, *[p for p in reversed(path.parents) if self.root in p.parents], path):
                up.trusted(part, up.stat.S_ISDIR)
        self.enterContext(patch.object(up, "check_dirs", side_effect=dirs))
        self.active = "active"
        self.service = "inactive"
        self.prop = self.enterContext(patch.object(up, "prop", side_effect=self.unit))
        self.commands = self.enterContext(patch.object(up, "systemctl"))

    def unit(self, name, key):
        if key == "DropInPaths":
            return str(up.DROPS["reboot-service.conf" if name == up.SERVICE else "reboot-timer.conf"])
        if key == "NeedDaemonReload":
            return "no"
        if key == "Job":
            return ""
        return self.active if name == up.TIMER else self.service

    def test_preview_preservation_and_idempotence(self):
        deferred = self.state / "first-deferred"
        deferred.write_text("1234")
        up.upgrade(b"old", b"new", False)
        self.commands.assert_not_called()
        self.assertFalse((self.state / "coordinator.lock").exists())
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual(up.upgrade(b"old", b"new", True), "installed")
        self.assertEqual([call.args for call in self.commands.call_args_list],
                         [("stop", up.TIMER), ("start", up.TIMER)])
        inode = self.target.stat().st_ino
        self.commands.reset_mock()
        self.assertEqual(up.upgrade(b"old", b"new", True), "already current")
        self.commands.assert_not_called()
        self.assertEqual(inode, self.target.stat().st_ino)
        self.assertEqual(deferred.read_text(), "1234")

    def test_inactive_timer_kept_inactive_and_lock_contention_aborts(self):
        self.active = "inactive"
        lock = self.state / "coordinator.lock"
        lock.touch(mode=0o600)
        with lock.open("r+") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                up.upgrade(b"old", b"new", True)
        self.assertEqual(self.target.read_bytes(), b"old")
        up.upgrade(b"old", b"new", True)
        self.commands.assert_not_called()

    def test_concurrent_initializer_cannot_toggle_the_timer(self):
        directory = os.open(self.lib, os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                up.upgrade(b"old", b"new", True)
        finally:
            os.close(directory)
        self.commands.assert_not_called()

    def test_live_or_drifted_files_and_symlinks_are_refused(self):
        with self.assertRaisesRegex(ValueError, "both reviewed"):
            up.upgrade(b"foreign", b"new", True)
        up.RECEIPT.touch()
        with self.assertRaisesRegex(ValueError, "pending"):
            up.upgrade(b"old", b"new", True)
        up.RECEIPT.unlink()
        self.service = "activating"
        with self.assertRaisesRegex(ValueError, "outstanding"):
            up.upgrade(b"old", b"new", True)
        self.service = "inactive"
        self.target.rename(self.lib / "elsewhere")
        self.target.symlink_to(self.lib / "elsewhere")
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            up.upgrade(b"old", b"new", True)
        self.commands.assert_not_called()

    def test_post_install_failure_restores_previous_file_and_timer(self):
        real_sync = os.fsync
        def fail_once(fd):
            if up.stat.S_ISDIR(os.fstat(fd).st_mode) and self.target.read_bytes() == b"new":
                raise OSError("simulated directory sync failure")
            return real_sync(fd)
        with patch.object(up.os, "fsync", side_effect=fail_once):
            with self.assertRaisesRegex(OSError, "sync failure"):
                up.upgrade(b"old", b"new", True)
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual(self.commands.call_args.args, ("start", up.TIMER))

    def test_timer_restart_failure_rolls_back(self):
        self.commands.side_effect = [None, subprocess.CalledProcessError(1, "start"), None, None]
        with self.assertRaises(subprocess.CalledProcessError):
            up.upgrade(b"old", b"new", True)
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual(self.commands.call_args.args, ("start", up.TIMER))

    def test_detached_commit_verification_and_changed_overrides(self):
        repo = self.root / "repo"
        src = repo / up.SRC
        src.mkdir(parents=True)
        command = ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "-C", repo]
        def git(*args):
            return subprocess.check_output([*command, *args], stderr=subprocess.DEVNULL).decode().strip()
        git("init", "-q")
        for name in (*up.DROPS, self.target.name, "upgrade-reboot.py"):
            (src / name).write_text(name)
        git("add", ".")
        git("commit", "-qm", "old")
        old = git("rev-parse", "HEAD")
        (src / self.target.name).write_text("new")
        git("commit", "-qam", "new")
        new = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/main", new)
        (repo / ".git").chmod(0o755)
        drops = {name: self.root / name for name in up.DROPS}
        for name, path in drops.items():
            path.write_text(name)
            path.chmod(0o644)
        with patch.object(up, "ROOT", repo), patch.object(up, "DROPS", drops):
            with self.assertRaisesRegex(ValueError, "detached"):
                up.revisions(old)
            git("switch", "--detach", new)
            self.assertEqual(up.revisions(old), (new, self.target.name.encode(), b"new"))
            drops["reboot-service.conf"].write_text("operator edit")
            with self.assertRaisesRegex(ValueError, "separate migration"):
                up.revisions(old)
            drops["reboot-service.conf"].write_text("reboot-service.conf")
            (src / "reboot-service.conf").write_text("new override")
            with self.assertRaisesRegex(ValueError, "clean"):
                up.revisions(old)
            git("commit", "-qam", "changed drop-in")
            git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
            with self.assertRaisesRegex(ValueError, "separate migration"):
                up.revisions(old)


if __name__ == "__main__":
    unittest.main()
