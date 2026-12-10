"""Exercise the real platform shell flow with disposable Git and command fixtures."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]


class NativeDeployHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.origin = self.root / "origin.git"
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.helper = self.root / "qacey-dev-deploy"
        self.calls = self.root / "calls"
        self.log = self.root / "deploy.log"
        self.backups = self.root / "backups"
        self.control = self.root / "deploy-control"
        for path in (self.repo, self.home, self.bin, self.backups, self.control):
            path.mkdir()
        self.env = os.environ | {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "QACEY_DEPLOY_PLATFORM_DIR": str(self.repo),
            "QACEY_DEPLOY_LOG": str(self.log),
            "QACEY_DEPLOY_LOCK": str(self.root / "deploy.lock"),
            "TEST_CALLS": str(self.calls),
            "HEALTH_RESULT": "0",
            "NATIVE_RESULT": "0",
            "FIXTURE_RUNNING_SERVICES": "traefik\nvaultwarden",
            "FIXTURE_DECLARED_SERVICES": "traefik\nvaultwarden",
        }
        subprocess.run(["git", "init", "--bare", str(self.origin)],
                       check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main", str(self.repo)],
                       check=True, capture_output=True)
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        for name in ("auto-deploy.sh", "reconcile.sh"):
            content = (ROOT / "scripts/deploy" / name).read_text()
            content = content.replace("/usr/local/sbin/qacey-dev-deploy", str(self.helper))
            content = content.replace("/mnt/hdd1/qacey/db-backups", str(self.backups))
            self.write(self.repo / "scripts/deploy" / name, content)
        deploy_control = (ROOT / "scripts/lib/deploy-control.sh").read_text()
        deploy_control = deploy_control.replace("/etc/qacey-deploy", str(self.control))
        deploy_control = deploy_control.replace('[[ "$uid" != 0 ]]',
                                                f'[[ "$uid" != {os.getuid()} ]]')
        self.write(self.repo / "scripts/lib/deploy-control.sh", deploy_control)
        self.desired = self.control / "desired-services"
        self.desired.write_text("traefik\nvaultwarden\n")
        self.write(self.repo / "scripts/lib/alert.sh",
                   'send_alert() { printf "alert:%s\\n" "$1" >> "$TEST_CALLS"; }\n'
                   'observe_incident() { printf "incident:%s:%s\\n" "$1" "$2" >> "$TEST_CALLS"; }\n')
        self.write(self.repo / "scripts/lib/platform-env.sh",
                   (ROOT / "scripts/lib/platform-env.sh").read_text())
        self.write(self.repo / "scripts/lib/render-config.sh",
                   "render_traefik_dynamic() { return 0; }\n")
        self.write(self.repo / "scripts/testing/build-changed-images.sh",
                   'printf "build\\n" >> "$TEST_CALLS"\n')
        self.write(self.repo / "scripts/maintenance/platform-healthcheck.sh",
                   'printf "health:%s\\n" "$*" >> "$TEST_CALLS"\nexit "$HEALTH_RESULT"\n')
        self.write(self.repo / "README.md", "initial\n")
        self.write(self.repo / "versions.env", "TRAEFIK_VERSION=v3.8.0\n")
        self.write(self.repo / "docker-compose.platform.yml", "services: {}\n")
        self.write(self.bin / "sudo", """#!/bin/bash
printf 'sudo:%s\\n' "$*" >> "$TEST_CALLS"
test "$1" = -n || exit 98
shift
if test "$1" = systemctl; then exit 0; fi
exec "$@"
""", executable=True)
        self.write(self.bin / "docker", """#!/bin/bash
printf 'docker:%s\\n' "$*" >> "$TEST_CALLS"
if test "$1" = ps; then
    if test "$2" = --filter; then
        printf '%s\\n' "$FIXTURE_RUNNING_SERVICES"
        exit 0
    fi
    test "$2" = -aq || exit 97
    test "$3" = --filter && test "$4" = label=com.docker.compose.project=qacey-platform || exit 97
    test "$5" = --filter && test "$#" = 6 || exit 97
    if test "${RETIRED_FIXTURE:-0}" = 1; then
        case "$6" in
            label=com.docker.compose.service=mcp-intervals) echo eee555 ;;
            label=com.docker.compose.service=skillclaw) echo aaa111 ;;
            label=com.docker.compose.service=hermes-justin) echo bbb222 ;;
            label=com.docker.compose.service=opencode-docker-control) echo ccc333 ;;
            label=com.docker.compose.service=mnemo-postgres) echo ddd444 ;;
        esac
    fi
    exit 0
fi
if test "$1" = rm; then exit 0; fi
if test "$1" = compose; then
    case " $* " in
        *" config --services "*) printf '%s\\n' "$FIXTURE_DECLARED_SERVICES" ;;
    esac
    exit 0
fi
exit 97
""", executable=True)
        self.write(self.helper, """#!/bin/bash
test "$#" = 2 && test "$1" = apply || exit 96
test "$(cat "$HOME/.local/state/qacey-deploy/last-good")" = "$2" || exit 95
printf 'native:%s\\n' "$2" >> "$TEST_CALLS"
printf '%s\\n' "${NATIVE_OUTPUT:-}"
exit "$NATIVE_RESULT"
""", executable=True)
        for dump in ("immich_fixture.sql.gz", "paperless_fixture.sqlite3.gz"):
            (self.backups / dump).write_bytes(b"x" * 200)
        self.git("add", "-A")
        self.git("commit", "-m", "fixture")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-u", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")
        self.state = self.home / ".local/state/qacey-deploy"
        self.state.mkdir(parents=True)
        (self.state / "last-good").write_text(self.base + "\n")

    @staticmethod
    def write(path, value, executable=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        if executable:
            path.chmod(0o755)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def new_target(self):
        (self.repo / "README.md").write_text("next\n")
        self.git("add", "README.md")
        self.git("commit", "-m", "next")
        target = self.git("rev-parse", "HEAD")
        self.git("push", "origin", "main")
        self.git("reset", "--hard", self.base)
        return target

    def run_deploy(self, target, *, umask=-1):
        return subprocess.run(["bash", str(self.repo / "scripts/deploy/auto-deploy.sh"), target],
                              env=self.env, capture_output=True, text=True, timeout=20, umask=umask)

    def events(self):
        return self.calls.read_text() if self.calls.exists() else ""

    def test_missing_deployment_lock_is_private(self):
        lock = Path(self.env["QACEY_DEPLOY_LOCK"])
        self.assertFalse(lock.exists())
        result = self.run_deploy(self.base, umask=0o022)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_native_failure_does_not_rollback_successful_platform(self):
        target = self.new_target()
        self.env["NATIVE_RESULT"] = "73"
        result = self.run_deploy(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), target)
        self.assertEqual((self.state / "last-good").read_text().strip(), target)
        self.assertFalse((self.state / "failed-sha").exists())
        events = self.events()
        self.assertLess(events.index("health"), events.index("native:"))
        self.assertEqual(events.count("native:"), 1)
        self.assertEqual(events.count("build\n"), 1)
        self.assertIn("incident:native-deploy:failed", events)
        self.assertNotIn("rolling back", self.log.read_text())

    def test_platform_deploy_removes_only_retired_project_containers(self):
        self.env["RETIRED_FIXTURE"] = "1"
        result = self.run_deploy(self.new_target())
        self.assertEqual(result.returncode, 0, result.stderr)
        events = self.events().splitlines()
        removes = [line for line in events if line.startswith("docker:rm ")]
        self.assertEqual(removes, ["docker:rm -f eee555", "docker:rm -f aaa111", "docker:rm -f ccc333", "docker:rm -f bbb222",
                                   "docker:rm -f ddd444"])
        self.assertLess(next(i for i, event in enumerate(events) if event.startswith("health:")), events.index(removes[0]))
        self.assertTrue(any(line.startswith("native:") for line in events))

    def test_deploy_restarts_only_running_desired_services(self):
        self.env["FIXTURE_RUNNING_SERVICES"] = "traefik"
        self.env["FIXTURE_DECLARED_SERVICES"] = "traefik\nvaultwarden\nnew-public"
        self.desired.write_text("traefik\nvaultwarden\nnew-public\n")
        result = self.run_deploy(self.new_target())
        self.assertEqual(result.returncode, 0, result.stderr)
        up = [line for line in self.events().splitlines()
              if line.startswith("docker:compose ") and " up " in line]
        self.assertEqual(len(up), 1)
        self.assertTrue(up[0].endswith(" traefik"), up[0])
        self.assertNotIn("vaultwarden", up[0])
        self.assertNotIn("new-public", up[0])
        self.assertIn("health:--gate-only --deployment-snapshot --expected-service traefik",
                      self.events())

    def test_empty_running_snapshot_never_falls_back_to_whole_project_up(self):
        self.env["FIXTURE_RUNNING_SERVICES"] = ""
        result = self.run_deploy(self.new_target())
        self.assertEqual(result.returncode, 0, result.stderr)
        compose_up = [line for line in self.events().splitlines()
                      if line.startswith("docker:compose ") and " up " in line]
        self.assertEqual(compose_up, [])
        self.assertIn("health:--gate-only --deployment-snapshot", self.events())

    def test_root_owned_hold_blocks_deployment_before_compose(self):
        target = self.new_target()
        (self.control / "hold").touch()
        result = self.run_deploy(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertNotIn("docker:", self.events())
        self.assertNotIn("build\n", self.events())

    def test_rollback_uses_snapshot_capable_gate_for_an_older_revision(self):
        gate = self.repo / "scripts/maintenance/platform-healthcheck.sh"
        self.write(gate, 'test "$*" = "--gate-only" || exit 2\n')
        self.git("add", ".")
        self.git("commit", "-m", "older health gate")
        self.base = self.git("rev-parse", "HEAD")
        (self.state / "last-good").write_text(self.base + "\n")
        self.write(gate, 'test "$1" = "--gate-only" && test "$2" = "--deployment-snapshot" || exit 2\n'
                         'test ! -f fail-target-health\n')
        self.write(self.repo / "fail-target-health", "")
        self.git("add", ".")
        target = self.new_target()
        result = self.run_deploy(target)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Rolled back to " + self.base, self.log.read_text())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_failed_platform_and_rollback_never_invoke_native_updater(self):
        target = self.new_target()
        self.env["HEALTH_RESULT"] = "1"
        result = self.run_deploy(target)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("native:", self.events())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual((self.state / "last-good").read_text().strip(), self.base)
        self.assertEqual((self.state / "failed-sha").read_text().strip(), target)

    def test_native_deferral_retries_when_platform_already_deployed(self):
        for _ in range(2):
            result = subprocess.run(["bash", str(self.repo / "scripts/deploy/reconcile.sh")],
                                    env=self.env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.events().count("native:" + self.base), 2)
        self.assertNotIn("build\n", self.events())
        self.assertNotIn("systemctl", self.events())

    def test_unbootstrapped_current_platform_remains_noop(self):
        self.helper.unlink()
        result = subprocess.run(["bash", str(self.repo / "scripts/deploy/reconcile.sh")],
                                env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.events(), "")

    def test_unbootstrapped_new_platform_succeeds_without_native_call(self):
        self.helper.unlink()
        target = self.new_target()
        result = self.run_deploy(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.state / "last-good").read_text().strip(), target)
        self.assertNotIn("native:", self.events())

    def test_native_failure_on_unchanged_platform_remains_retryable(self):
        self.env["NATIVE_RESULT"] = "73"
        result = self.run_deploy(self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.state / "failed-sha").exists())
        self.env["NATIVE_RESULT"] = "0"
        result = self.run_deploy(self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.events().count("native:"), 2)

    def test_failed_revision_retries_incident_without_deploy(self):
        target = self.new_target()
        (self.state / "failed-sha").write_text(target + "\n")
        result = subprocess.run(["bash", str(self.repo / "scripts/deploy/reconcile.sh")],
                                env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.events().splitlines(), ["incident:platform-deploy:failed"])

    def test_native_pending_does_not_claim_recovery(self):
        self.env["NATIVE_OUTPUT"] = "Native development deployment: pending (operator-paused)."
        result = self.run_deploy(self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("incident:native-deploy:unknown", self.events())
        self.assertNotIn("incident:native-deploy:healthy", self.events())

    def test_lock_busy_reports_unknown_and_retries_without_redeploying(self):
        cases = (
            ("Native development deployment: another-native-deployment-is-running", "1"),
            ("Native development deployment: pending (deployment-lock-busy).", "0"),
        )
        for output, rc in cases:
            with self.subTest(output=output, rc=rc):
                self.env["NATIVE_OUTPUT"] = output
                self.env["NATIVE_RESULT"] = rc
                result = self.run_deploy(self.base)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.state / "failed-sha").exists())
        self.assertEqual(self.events().count("incident:native-deploy:unknown"), 2)
        self.assertNotIn("incident:native-deploy:failed", self.events())
        self.assertNotIn("incident:native-deploy:healthy", self.events())
        self.assertNotIn("build\n", self.events())
        self.assertNotIn("native development update requires attention", self.log.read_text())
        self.env["NATIVE_OUTPUT"] = "Native development deployment: unchanged (inputs-unchanged-no-repair-attempted)."
        self.env["NATIVE_RESULT"] = "0"
        self.assertEqual(self.run_deploy(self.base).returncode, 0)
        self.assertIn("incident:native-deploy:healthy", self.events())

    def test_lookalike_lock_errors_are_still_failures(self):
        for output, rc in (
                ("Native development deployment: another-native-deployment-is-running", "73"),
                ("Native development deployment: another-native-deployment-is-running\nother error", "1"),
                ("Native development deployment: invalid-deployment-lock", "1"),
                ("sudo: interactive authentication is required", "1")):
            with self.subTest(output=output, rc=rc):
                self.env["NATIVE_OUTPUT"] = output
                self.env["NATIVE_RESULT"] = rc
                self.assertEqual(self.run_deploy(self.base).returncode, 0)
        self.assertEqual(self.events().count("incident:native-deploy:failed"), 4)
        self.assertNotIn("incident:native-deploy:unknown", self.events())

    def test_verified_native_reconciliation_reports_healthy(self):
        for output in ("Native development deployment: applied (verified).",
                       "Native development deployment: unchanged (inputs-unchanged-no-repair-attempted)."):
            self.env["NATIVE_OUTPUT"] = output
            result = self.run_deploy(self.base)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.events().count("incident:native-deploy:healthy"), 2)


if __name__ == "__main__":
    unittest.main()
