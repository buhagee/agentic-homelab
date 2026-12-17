import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
ASSETS = ROOT / "infrastructure/kiro-vm"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


publisher = load("kiro_publisher", ASSETS / "maintenance/publish-release.py")
receiver = load("kiro_receiver", ASSETS / "guest-root/usr/local/sbin/qacey-kiro-receive-release")
vm = load("kiro_seed", ROOT / "scripts/setup/kiro-vm.py")


class MaintenanceTests(unittest.TestCase):
    def test_seed_includes_the_enrolled_guest_files(self):
        paths = [str(target) for _, target in vm.guest_files(include_desktop=True)]
        self.assertEqual(len(paths), len(set(paths)))
        tracked = subprocess.check_output(["git", "ls-files", "infrastructure/kiro-vm/guest-root"],
                                          cwd=ROOT, text=True).splitlines()
        self.assertEqual(set(paths) - {"/etc/qacey-kiro/release.json"},
                         {"/" + str(Path(p).relative_to("infrastructure/kiro-vm/guest-root")) for p in tracked})
        seed = vm.render_seed((ASSETS / "user-data").read_text(), "test-public-key", "test-desktop-public-key")
        for path in paths:
            self.assertEqual(seed.count(f"  - path: {path}\n"), 1)
        self.assertEqual(seed.count("test-public-key"), 1)

    def test_receiver_validates_then_atomically_publishes(self):
        good = (ASSETS / "release.json").read_bytes()
        pin = receiver.parse(good)
        with tempfile.TemporaryDirectory() as tmp, patch.object(receiver, "TARGET", Path(tmp) / "release.json"):
            receiver.receive(good)
            first = receiver.TARGET.stat()
            self.assertEqual(first.st_mode & 0o777, 0o644)
            receiver.receive(good)
            self.assertEqual(first.st_ino, receiver.TARGET.stat().st_ino)
            for invalid in (json.dumps({**pin, "version": "shell-statement"}).encode(),
                            json.dumps({**pin, "extra": True}).encode(), b"x" * 2048):
                with self.assertRaises(ValueError):
                    receiver.receive(invalid)
            self.assertEqual(json.loads(receiver.TARGET.read_bytes()), pin)
            receiver.TARGET.write_bytes(b"{")
            receiver.receive(good)
            self.assertEqual(json.loads(receiver.TARGET.read_bytes()), pin)

    def test_publish_requires_an_active_guest_and_deployed_main(self):
        sha = "1" * 40
        with tempfile.TemporaryDirectory() as tmp:
            with (patch.object(publisher, "HOLD", Path(tmp) / "hold"),
                  patch.object(publisher, "deployed_sha", return_value=sha),
                  patch.object(subprocess, "check_output") as read,
                  patch.object(publisher.urllib.request, "urlopen") as fetch,
                  patch.object(subprocess, "run") as command):
                read.side_effect = ["shut off"]
                publisher.publish()
                fetch.assert_not_called()
                read.side_effect = ["running", "2" * 40 + "\trefs/heads/main"]
                publisher.publish()
                fetch.assert_not_called()
                read.side_effect = ["running", sha + "\trefs/heads/main"]
                fetch.return_value = io.BytesIO(b"release data")
                publisher.publish()
                self.assertIn(sha, fetch.call_args.args[0])
                self.assertEqual(command.call_args.kwargs["input"], b"release data")
                self.assertEqual(command.call_args.args[0][-1], "sudo -n -- /usr/local/sbin/qacey-kiro-receive-release")
