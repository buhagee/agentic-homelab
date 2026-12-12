import json
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
SEED = ROOT / "infrastructure/kiro-vm/user-data"


def guest_file(path):
    override = SEED.parent / "guest-root" / path.lstrip("/")
    if override.is_file():
        return override.read_text()
    # Extract a cloud-init write_files literal without requiring PyYAML in
    # the repository's stdlib-only test environment.
    body = SEED.read_text().split(f"  - path: {path}\n", 1)[1]
    body = body.split("    content: |\n", 1)[1]
    lines = []
    for line in body.splitlines():
        if line and not line.startswith("      "):
            break
        lines.append(line)
    return textwrap.dedent("\n".join(lines)).rstrip() + "\n"


class KiroGuestTests(unittest.TestCase):
    def test_probe_preserves_namespace_local_capabilities_across_exec(self):
        probe = guest_file("/usr/local/sbin/qacey-kiro-activate")
        self.assertLess(probe.index("--reuid=kiro-agent"), probe.index("--user --map-current-user --keep-caps"))
        self.assertIn("unshare --mount --propagation private", probe)

    def test_two_identities_and_loopback_gateway(self):
        seed = SEED.read_text()
        self.assertEqual(seed.count("__OPERATOR_SSH_KEY__"), 1)
        accounts = seed.split("users:\n", 1)[1].split("package_update:", 1)[0]
        admin, agent = accounts.split("  - name: kiro-agent\n")
        self.assertIn("ssh_authorized_keys:", admin)
        self.assertIn("__OPERATOR_SSH_KEY__", admin)
        self.assertIn("NOPASSWD", admin)
        self.assertNotRegex(agent, r"(sudo|ssh_authorized_keys|groups):")
        self.assertIn("lock_passwd: true", agent)
        self.assertIn("AllowUsers kiro-admin", guest_file("/etc/ssh/sshd_config.d/00-qacey-kiro.conf"))
        unit = guest_file("/etc/systemd/system/kirocrew.service")
        self.assertIn("User=kiro-agent\n", unit)
        self.assertIn("KIROCREW_BIND=127.0.0.1", unit)
        self.assertIn("WorkingDirectory=/home/kiro-agent/projects", unit)
        launch = next(line.removeprefix("ExecStart=").split() for line in unit.splitlines()
                      if line.startswith("ExecStart="))
        self.assertEqual(launch[1:], ["gateway"])
        self.assertEqual(launch[0], "/etc/qacey-kiro/current/bin/kirocrew")
        policy = guest_file("/etc/apparmor.d/kirocrew-userns")
        self.assertIn("home/kiro-agent/.kiro/crew-venv", policy)
        self.assertIn("opt/qacey-kiro/releases/{a,b}/venv", policy)
        self.assertNotIn("/bin/python", policy)

    def test_defaults_and_shell_syntax(self):
        config = json.loads(guest_file("/etc/qacey-kiro/initial-config.json"))
        self.assertEqual(config["agent"]["sandbox"], "strict")
        self.assertFalse(config["agent"]["sandbox_allow_unsandboxed_exec"])
        self.assertEqual(config["agent"]["approval_mode"], "interactive")
        self.assertTrue(config["agent"]["kas_bundle"])
        self.assertEqual(config["agent"]["max_subagents"], 3)
        self.assertFalse(config["auto_update"])
        for path in ("/usr/local/libexec/qacey-kiro-bootstrap",
                     "/usr/local/libexec/qacey-kiro-check-label",
                     "/usr/local/sbin/qacey-kiro-activate"):
            subprocess.run(["/bin/sh", "-n"], input=guest_file(path), text=True, check=True)

    def test_gateway_label_is_mandatory(self):
        script = guest_file("/usr/local/libexec/qacey-kiro-check-label")
        with tempfile.TemporaryDirectory() as tmp:
            label = Path(tmp) / "label"
            script = script.replace("/proc/$1/attr/current", str(label))
            for value, accepted in (("kirocrew-userns (unconfined)", True),
                                    ("kirocrew-userns (enforce)", True),
                                    ("kirocrew-userns (complain)", False),
                                    ("unconfined", False), ("other (enforce)", False)):
                label.write_text(value)
                result = subprocess.run(["/bin/sh", "-c", script], capture_output=True)
                self.assertEqual(result.returncode == 0, accepted, value)
