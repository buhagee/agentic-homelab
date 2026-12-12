import importlib.machinery
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock


ASSETS = Path(__file__).resolve().parents[3] / "infrastructure/kiro-vm"
GUEST = ASSETS / "guest-root"


def script(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(GUEST / path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


manager = script("kiro_release_update", "usr/local/sbin/qacey-kiro-update")
installer = script("kiro_release_stage", "usr/local/libexec/qacey-kiro-stage")


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.pin = {"version": "1.2.4", "installer_version": "1.2.3", "installer_sha256": "a" * 64}
        self.state = {"MainPID": "100", "ActiveState": "active", "UnitFileState": "enabled"}
        self.versions = {"legacy": "1.2.3", "a": "1.2.4", "b": "1.2.5"}
        self.running = "1.2.3"
        self.irrecoverable = False
        self.actions = []
        self.held = False
        self.deny_gate = False
        self.candidate_bad = False

        def patch(name, value):
            p = mock.patch.object(manager, name, value)
            p.start()
            self.addCleanup(p.stop)

        patch("CURRENT", root / "current")
        patch("STATUS", root / "status")
        patch("TRANSACTION", root / "transaction")
        patch("DESIRED", root / "release")
        patch("STATE", root)
        patch("TARGETS", {k: root / k for k in self.versions})
        patch("service", lambda: self.state.copy())
        patch("binary_version", lambda slot: self.versions[slot])
        patch("stage", self.stage)
        patch("gate", self.gate)
        patch("probe", lambda _: {"version": self.running})
        patch("health", self.health)
        patch("systemctl", self.systemctl)
        manager.switch("legacy")
        manager.record(manager.DESIRED, self.pin)

    def stage(self, slot, release):
        self.actions.append(("stage", slot))

    def gate(self, action):
        self.actions.append((action, manager.current_slot()))
        if action == "acquire" and (self.deny_gate or self.held):
            return 75
        self.held = action == "acquire"
        return 0

    def systemctl(self, verb, unit, **kwargs):
        self.assertEqual(unit, "kirocrew.service")
        self.actions.append((verb, manager.current_slot()))
        self.running = self.versions[manager.current_slot()]
        self.state["MainPID"] = str(int(self.state["MainPID"]) + 1)

    def health(self, slot, version, **kwargs):
        if self.running != version or (self.candidate_bad and slot == "a"):
            if self.irrecoverable:
                self.deny_gate = True
            raise RuntimeError("health error")
        return self.state.copy()

    def test_reviewed_manifest_and_running_noop(self):
        self.assertRegex(installer.read_release(ASSETS / "release.json")["version"], r"^[0-9.]+$")
        self.versions["legacy"] = self.running = self.pin["version"]
        self.assertEqual(manager.update(self.pin, check_only=True), 0)
        self.assertFalse(manager.STATUS.exists())
        self.assertEqual(manager.update(self.pin), 0)
        self.assertEqual(manager.read_json(manager.STATUS)["status"], "current")
        self.assertEqual(self.actions, [])

    def test_busy_gate_stages_but_never_switches(self):
        self.deny_gate = True
        self.assertEqual(manager.update(self.pin), 0)
        previous = manager.read_json(manager.STATUS)
        self.assertEqual(previous["status"], "deferred")
        self.assertGreater(previous["pending_since"], 0)
        self.assertEqual(manager.current_slot(), "legacy")
        self.assertEqual(self.actions, [("stage", "a"), ("acquire", "legacy")])
        manager.update(self.pin)
        self.assertEqual(manager.read_json(manager.STATUS)["pending_since"], previous["pending_since"])

    def test_success_switches_one_unit_and_next_check_is_read_only(self):
        self.assertEqual(manager.update(self.pin), 0)
        self.assertEqual(self.actions, [("stage", "a"), ("acquire", "legacy"),
                                       ("try-restart", "a"), ("release", "a")])
        self.assertEqual(manager.read_json(manager.STATUS)["status"], "updated")
        self.assertFalse(manager.TRANSACTION.exists())
        self.assertEqual(manager.update(self.pin, check_only=True), 0)

    def test_failed_health_rolls_back_and_latches_bad_version(self):
        self.candidate_bad = True
        self.assertEqual(manager.update(self.pin), 1)
        self.assertEqual(self.running, "1.2.3")
        self.assertEqual(manager.current_slot(), "legacy")
        self.assertEqual(manager.read_json(manager.STATUS)["status"], "rolled_back")
        self.actions.clear()
        self.assertEqual(manager.update(self.pin), 1)
        self.assertEqual(self.actions, [])

    def test_failed_successor_with_work_is_not_forced_down(self):
        self.candidate_bad = self.irrecoverable = True
        self.assertEqual(manager.update(self.pin), 1)
        self.assertTrue(manager.TRANSACTION.exists())
        self.assertEqual(manager.current_slot(), "a")
        self.assertEqual(manager.read_json(manager.STATUS)["status"], "failed")
        self.irrecoverable = self.deny_gate = False
        self.assertEqual(manager.update(self.pin), 1)
        self.assertEqual(manager.current_slot(), "legacy")
        self.assertFalse(manager.TRANSACTION.exists())

    def test_stopped_and_disabled_are_preserved(self):
        for key, value in (("ActiveState", "inactive"), ("UnitFileState", "disabled")):
            with mock.patch.dict(self.state, {key: value}):
                self.assertEqual(manager.update(self.pin), 0)
                self.assertEqual(manager.read_json(manager.STATUS)["status"], "stopped")
                self.assertEqual(self.actions, [])

    def test_race_with_operator_stop_during_staging(self):
        with mock.patch.object(manager, "stage", side_effect=lambda *_: self.state.update(ActiveState="inactive")):
            self.assertEqual(manager.update(self.pin), 0)
        self.assertEqual(manager.current_slot(), "legacy")
        self.assertEqual(self.actions, [])

    def test_transaction_recovery_preserves_an_operator_stop(self):
        tx = dict(previous="legacy", previous_version="1.2.3", candidate="a", version="1.2.4", release=self.pin)
        manager.record(manager.TRANSACTION, tx)
        manager.switch("a")
        self.state["ActiveState"] = "inactive"
        self.assertEqual(manager.update(self.pin), 1)
        self.assertEqual(manager.current_slot(), "legacy")
        self.assertEqual(self.actions, [("release", "legacy")])

    def test_installer_signature_pin_and_digest_fail_closed(self):
        for key, value in (("version", "1.2.3/other"), ("installer_version", "-1.0"),
                           ("installer_sha256", "a" * 63), ("other_url", "https://example.org")):
            manager.record(manager.DESIRED, dict(self.pin, **{key: value}))
            with self.assertRaises(ValueError):
                installer.read_release(manager.DESIRED)
        directory = manager.DESIRED.parent

        def mock_curl(argv, **kwargs):
            self.assertEqual(argv[0], "/usr/bin/curl")
            Path(argv[argv.index("--output") + 1]).write_bytes(b"bad digest")

        with mock.patch.object(installer.os, "geteuid", return_value=1001), \
             mock.patch.object(installer.subprocess, "check_output", return_value="ext4"), \
             mock.patch.object(installer.subprocess, "run", side_effect=mock_curl) as run:
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                installer.stage(self.pin, directory / "venv", directory)
            self.assertEqual(run.call_count, 1)
            self.assertFalse(any(directory.glob("qacey-kiro-install.*")))
