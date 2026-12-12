from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
GUEST = ROOT / "infrastructure/kiro-vm/guest-root"


def load(name, path):
    loader = SourceFileLoader(name, str(path))
    module = module_from_spec(spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


guest = load("kiro_patch_status", GUEST / "usr/local/libexec/qacey-kiro-patch-status")
host = load("kiro_host_health", ROOT / "scripts/maintenance/kiro-vm-health.py")
NOW = 2000000000


class KiroPatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        for name, value in [("PERIODIC", self.root), ("RUNTIME", self.root / "runtime.json")]:
            self.enterContext(patch.object(guest, name, value))
        self.ctl = self.enterContext(patch.object(guest, "systemctl_ok",
                                                 side_effect=lambda verb, *args: verb == "is-active"))

    def test_periodic_native_success_stamps_and_timer_failure(self):
        self.assertEqual(guest.apt_status(NOW, NOW - 100), guest.UNKNOWN)
        self.assertEqual(guest.apt_status(NOW, NOW - 3 * guest.DAY), guest.FAILED)
        for name in ("update-stamp", "upgrade-stamp"):
            stamp = self.root / name
            stamp.touch()
            os.utime(stamp, (NOW - 10, NOW - 10))
        self.assertEqual(guest.apt_status(NOW, NOW - 100), guest.HEALTHY)
        os.utime(stamp, (NOW - 3 * guest.DAY, NOW - 3 * guest.DAY))
        self.assertEqual(guest.apt_status(NOW, NOW - 4 * guest.DAY), guest.FAILED)
        self.ctl.side_effect = lambda verb, *args: verb == "is-active" or args[-1] == "apt-daily-upgrade.service"
        self.assertEqual(guest.apt_status(NOW, NOW - 100), guest.FAILED)

    def test_update_state_staleness_and_deferral(self):
        self.assertEqual(guest.runtime_status(NOW, NOW), guest.UNKNOWN)
        self.assertEqual(guest.runtime_status(NOW, NOW - 2 * guest.DAY), guest.FAILED)
        for state, observation, since in [
            ("current", guest.HEALTHY, 0), ("updated", guest.HEALTHY, 0),
            ("deferred", guest.UNKNOWN, NOW - 1), ("deferred", guest.FAILED, NOW - guest.DAY),
            ("rolled_back", guest.FAILED, 0), ("failed", guest.FAILED, 0),
            ("stopped", guest.UNKNOWN, 0), ("unrecognized", guest.FAILED, 0),
        ]:
            with self.subTest(state=state, since=since):
                guest.RUNTIME.write_text(json.dumps(dict(status=state, at=NOW, pending_since=since)))
                self.assertEqual(guest.runtime_status(NOW, NOW), observation)
        guest.RUNTIME.write_text(json.dumps(dict(status="current", at=NOW - 3 * guest.DAY)))
        self.assertEqual(guest.runtime_status(NOW, NOW), guest.FAILED)

    def test_guest_transport_never_consumes_output(self):
        for code in (39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 255):
            with self.subTest(code=code), patch.object(host.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 0, stdout="active\n"),
                subprocess.CompletedProcess([], code)
            ]) as run:
                states = host.guest_status()
                if 40 <= code <= 48:
                    apt, runtime = divmod(code - 40, 3)
                    self.assertEqual(states, ("healthy", host.STATES[apt], host.STATES[runtime]))
                else:
                    self.assertEqual(states, ("failed", "unknown", "unknown"))
                args, kwargs = run.call_args
                self.assertIn("BatchMode=yes", args[0])
                self.assertEqual(args[0][-4:], ["sudo", "-n", "--", "/usr/local/libexec/qacey-kiro-patch-status"])
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                self.assertEqual(set(kwargs["env"]), {"HOME", "PATH", "LC_ALL"})

    def test_stopped_guest_and_overdue_reboot(self):
        with patch.object(host.subprocess, "run", return_value=subprocess.CompletedProcess([], 3, "inactive\n")) as run:
            self.assertEqual(host.guest_status(), ("unknown", "unknown", "unknown"))
            self.assertEqual(run.call_count, 1)
        with patch.object(host, "FIRST_DEFERRED", self.root / "first-deferred"):
            self.assertEqual(host.reboot_status(NOW), "healthy")
            for value, state in [(str(NOW - 3600), "unknown"), (str(NOW - 86400), "failed"),
                                 (str(NOW + 5), "failed"), ("invalid", "failed")]:
                host.FIRST_DEFERRED.write_text(value)
                self.assertEqual(host.reboot_status(NOW), state)

    def test_host_publisher_failure_counts_as_runtime_failure(self):
        for timer, result, ready in (("active", "success", True), ("inactive", "success", False),
                                     ("active", "exit-code", False)):
            with patch.object(host.subprocess, "check_output", side_effect=[timer, result]):
                self.assertEqual(host.publisher_ready(), ready)

    def test_guest_periodic_configuration(self):
        policy = GUEST / "etc/apt/apt.conf.d/90qacey-security"
        output = subprocess.check_output(["apt-config", "-c", str(policy), "shell",
                                          "REBOOT", "Unattended-Upgrade::Automatic-Reboot",
                                          "REFRESH", "APT::Periodic::Update-Package-Lists",
                                          "PATCH", "APT::Periodic::Unattended-Upgrade"], text=True)
        self.assertIn("REBOOT='false'", output)
        self.assertIn("PATCH='always'", output)
        self.assertIn("REFRESH='always'", output)
        for unit, stamp in (("apt-daily", "update-stamp"), ("apt-daily-upgrade", "upgrade-stamp")):
            dropin = GUEST / f"etc/systemd/system/{unit}.service.d/90-qacey-result.conf"
            self.assertIn(f"/var/lib/apt/periodic/{stamp} -nt /run/", dropin.read_text())
        conf = GUEST / "etc/needrestart/conf.d/kiro-crew.conf"
        subprocess.run(["perl", "-c", str(conf)], capture_output=True, check=True)
        self.assertIn(r"qr(^kirocrew\.service$)", conf.read_text())


if __name__ == "__main__":
    unittest.main()
