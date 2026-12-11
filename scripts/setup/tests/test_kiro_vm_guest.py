import json
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
SEED = ROOT / "infrastructure/kiro-vm/user-data"


def guest_file(path):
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
        self.assertIn(f'"{launch[0]}"', guest_file("/etc/apparmor.d/kirocrew-userns"))

    def test_defaults_and_shell_syntax(self):
        config = json.loads(guest_file("/etc/qacey-kiro/initial-config.json"))
        self.assertEqual(config["agent"]["sandbox"], "strict")
        self.assertFalse(config["agent"]["sandbox_allow_unsandboxed_exec"])
        self.assertEqual(config["agent"]["approval_mode"], "interactive")
        self.assertTrue(config["agent"]["kas_bundle"])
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

    def test_bad_installer_and_retry_with_existing_state(self):
        # Simulate a failed download followed by a valid, populated install.
        # Each external program the guest can call is chosen explicitly.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            path = root / "bin"
            scratch = root / "scratch"
            for folder in (home, path, scratch):
                folder.mkdir()
            for tool in ("cat", "install", "mkdir", "mktemp", "mv", "rm", "sha256sum", "sh"):
                (path / tool).symlink_to(shutil.which(tool))

            def executable(file, body):
                file.write_text("#!/bin/sh\n" + body + "\n")
                file.chmod(0o700)

            executable(path / "id", "echo kiro-agent")
            executable(path / "findmnt", "echo ext4")
            executable(path / "curl", """
                while [ "$1" != "--output" ]; do shift; done
                printf ': > "$HOME/unverified"\n' > "$2"
            """)
            initial = root / "initial.json"
            initial.write_text(guest_file("/etc/qacey-kiro/initial-config.json"))
            script = guest_file("/usr/local/libexec/qacey-kiro-bootstrap")
            script = script.replace("/etc/qacey-kiro/initial-config.json", str(initial))
            script = script.replace("/var/tmp", str(scratch))
            env = {"HOME": str(home), "PATH": str(path)}
            result = subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"FAILED", result.stdout)
            self.assertFalse((home / "unverified").exists())
            self.assertEqual(list(scratch.iterdir()), [])

            config = home / ".kiro/crew/config.json"
            self.assertEqual(config.read_text(), initial.read_text())
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            config.write_text('{"operator-setting": true}')
            launcher = home / ".kiro/crew-venv/bin/kirocrew"
            launcher.parent.mkdir(parents=True)
            executable(launcher, """
                case "$*" in
                  --version) echo 'kirocrew 0.14.3' ;;
                  'kas install') echo ready > "$HOME/engine" ;;
                  *) exit 2 ;;
                esac
            """)
            subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True, check=True)
            self.assertEqual(config.read_text(), '{"operator-setting": true}')
            self.assertEqual((home / "engine").read_text(), "ready\n")
