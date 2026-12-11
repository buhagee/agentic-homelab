import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
FIRST_TIME_SETUP = REPO_ROOT / "scripts" / "setup" / "first-time-setup.sh"
OAUTH_SETUP = REPO_ROOT / "scripts" / "setup" / "setup-oauth.sh"
INSTALL_BACKUP = REPO_ROOT / "scripts" / "maintenance" / "install-backup.sh"
SERVER_SETUP = REPO_ROOT / "scripts" / "setup" / "server-setup-home.sh"


class BootstrapContractTests(unittest.TestCase):
    def test_first_time_setup_targets_repo_root_and_runtime_paths(self) -> None:
        script = FIRST_TIME_SETUP.read_text(encoding="utf-8")

        self.assertIn('PLATFORM_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"', script)
        self.assertNotIn('HERMES_BASE_DIR', script)

    def test_first_time_setup_calls_platform_start_without_legacy_agent_setup(self) -> None:
        script = FIRST_TIME_SETUP.read_text(encoding="utf-8")

        self.assertNotIn('deploy-agent-config.sh', script)
        self.assertIn('START_SCRIPT="${PLATFORM_DIR}/scripts/start.sh"', script)

    def test_first_time_setup_does_not_probe_the_retired_agent_route(self) -> None:
        script = FIRST_TIME_SETUP.read_text(encoding="utf-8")
        self.assertNotIn('https://agent.${QACEY_DOMAIN}', script)

    def test_oauth_setup_summary_lists_callbacks_for_active_services(self) -> None:
        script = OAUTH_SETUP.read_text(encoding="utf-8")
        summary = script[script.index('echo -e "${BLUE}── Summary'):]
        result = subprocess.run(
            ["bash", "-eu", "-c", 'DOMAIN=example.test\nBLUE= GREEN= NC=\nsuccess() { :; }\n' + summary],
            capture_output=True, text=True, check=True,
        )
        redirects = [line.split()[0] for line in result.stdout.splitlines() if line.lstrip().startswith("https://")]
        self.assertEqual(redirects, [
            "https://photos.example.test/auth/login",
            "https://photos.example.test/api/oauth/mobile-redirect",
            "https://vault.example.test/identity/connect/oidc-signin",
        ])

    @unittest.skipUnless(shutil.which("docker"), "Docker Compose is used to validate setup inputs")
    def test_bootstrap_stages_both_dotenv_files_and_preserves_configured_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "platform"
            isolated = Path(tmp) / "private"
            (root / "secrets").mkdir(parents=True)
            isolated.mkdir()
            public = root / ".env"
            private = root / "secrets/.env"
            private.symlink_to(isolated / "secrets.env")
            (root / "versions.env").write_text("IMAGE_TAG=alpine\n")
            model = root / "docker-compose.platform.yml"
            model.write_text("services: {test: {image: 'busybox:${IMAGE_TAG}'}}\n")
            public.write_text(
                "QACEY_DOMAIN=lab.example\nCERT_RESOLVER=letsencrypt\n"
                "ACME_EMAIL=ops@example.test\nADMIN_EMAIL=ops@example.test\n"
                "ALERT_EMAIL_TO=ops@example.test\nALERT_EMAIL_FROM=ops@example.test\nSMTP_USER=test\n"
                "HOME_SERVER_IP=192.0.2.12\nTRAEFIK_PROXY_IP=172.18.1.5\n"
                "CROWDSEC_LAPI_KEY=   # generate during bootstrap\n"
                "PAPERLESS_DB_PASSWORD=legacy-value\nCUSTOM_OPERATOR_FLAG=keep\n"
            )
            private.write_text(
                "DESEC_TOKEN=existing\nADMIN_PASSWORD='AnExample9$'\n"
                "GOOGLE_CLIENT_SECRET=preserve-this\nPAPERLESS_DB_PASSWORD=overlay-value\n"
                "SMTP_PASSWORD='old pass'\nCUSTOM_PRIVATE_OPTION=keep-private\n"
            )
            args = ["python3", str(FIRST_TIME_SETUP.with_name("bootstrap-env.py")), str(root)]
            # Accept existing inputs, updating only the final SMTP password.
            special = """fixture's "quoted" $value with # spaces"""
            result = subprocess.run(args, input="\n" * 9 + special + "\n", text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(private.is_symlink())
            self.assertNotIn(special, result.stdout + result.stderr)
            self.assertNotIn("PAPERLESS_DB_PASSWORD=", public.read_text())
            for expected in ("HOME_SERVER_IP=192.0.2.12", "TRAEFIK_PROXY_IP=172.18.1.5", "CUSTOM_OPERATOR_FLAG=keep"):
                self.assertIn(expected, public.read_text())
            for expected in ("GOOGLE_CLIENT_SECRET=preserve-this", "CUSTOM_PRIVATE_OPTION=keep-private"):
                self.assertIn(expected, private.read_text())
            self.assertRegex(private.read_text(), r"CROWDSEC_LAPI_KEY=[0-9a-f]{64}")
            self.assertRegex(private.read_text(), r"PAPERLESS_SECRET_KEY=[0-9a-f]{64}")
            for path in (public, private):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            # Check both production consumers agree on the secret value and overlay precedence.
            result = subprocess.run(["bash", "-euc", 'source "$1"; load_platform_env "$2"; '
                                     'printf "%s\n%s" "$PAPERLESS_DB_PASSWORD" "$SMTP_PASSWORD"',
                                     "test", str(REPO_ROOT / "scripts/lib/platform-env.sh"), str(root)],
                                    text=True, capture_output=True, check=True)
            self.assertEqual(result.stdout, "overlay-value\n" + special)
            values = subprocess.check_output(["docker", "compose", "-f", str(model),
                                              "--env-file", str(root / "versions.env"),
                                              "--env-file", str(public), "--env-file", str(private),
                                              "config", "--environment"], cwd=root, text=True)
            self.assertIn("SMTP_PASSWORD=" + special + "\n", values)
            generated = next(line for line in private.read_text().splitlines() if line.startswith("IMMICH_DB_PASSWORD="))
            subprocess.run(args, input="\n" * 10, text=True, capture_output=True, check=True)
            self.assertIn(generated, private.read_text())
            self.assertNotIn("OPENCODE_PASSWORD=", private.read_text())

            prior = (public.read_bytes(), private.read_bytes())
            model.write_text("services: []")
            result = subprocess.run(args, input="\n" * 9 + "changed\n", text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(prior, (public.read_bytes(), private.read_bytes()))
            self.assertEqual(list(root.rglob(".bootstrap-*.env")) + list(isolated.glob(".bootstrap-*.env")), [])

    def test_storage_setup_only_assigns_ownership_at_creation(self):
        script = SERVER_SETUP.read_text()
        storage = script[script.index("create_storage_dir()"):script.index('success "  Storage directories ready."')]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mount in ("ssd", "hdd1", "hdd2"):
                (root / mount).mkdir()
            db = root / "ssd/qacey/postgres/immich"
            db.mkdir(parents=True)
            (db / "PG_VERSION").touch()
            # Record requested chowns instead of changing real ownership.
            shell = 'chown() { printf "%s\n" "$*" >> "$TEST_DIR/ownership"; }\n' + storage.replace("/mnt/", tmp + "/")
            env = {**os.environ, "TEST_DIR": tmp}
            subprocess.run(["bash", "-eu", "-c", shell], env=env, check=True)
            initial = (root / "ownership").read_text()
            self.assertNotIn(str(db), initial)
            self.assertNotIn(" -R", initial)
            self.assertIn(str(root / "hdd1/qacey/db-backups"), initial)
            subprocess.run(["bash", "-eu", "-c", shell], env=env, check=True)
            self.assertEqual(initial, (root / "ownership").read_text())

    def test_required_reboots_only_run_in_the_sydney_window(self) -> None:
        assets = REPO_ROOT / "infrastructure" / "maintenance"
        timer = (assets / "qacey-maintenance-reboot.timer").read_text()
        service = (assets / "qacey-maintenance-reboot.service").read_text()
        apt = (assets / "90qacey-reboot").read_text()
        self.assertIn("OnCalendar=*-*-* 02:00:00 Australia/Sydney", timer)
        self.assertIn("Persistent=false", timer)
        self.assertIn("ConditionPathExists=/run/reboot-required", service)
        self.assertIn('Unattended-Upgrade::Automatic-Reboot "false";', apt)

    def test_install_backup_resolves_repo_root_and_units_from_repo(self) -> None:
        script = INSTALL_BACKUP.read_text(encoding="utf-8")

        self.assertIn('PLATFORM_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"', script)
        self.assertIn('BACKUP_UNIT_DIR="${PLATFORM_DIR}/infrastructure/backup"', script)
        for unit_name in (
            "qacey-db-backup.service",
            "qacey-backup.service",
            "qacey-backup.timer",
        ):
            self.assertTrue(
                (REPO_ROOT / "infrastructure" / "backup" / unit_name).is_file(),
                f"missing backup unit fixture: {unit_name}",
            )

    def test_adguard_web_ui_is_reachable_from_docker_networks(self) -> None:
        script = SERVER_SETUP.read_text(encoding="utf-8")
        self.assertIn(
            "ufw allow from 172.16.0.0/12 to any port 3000 proto tcp", script
        )


if __name__ == "__main__":
    unittest.main()
