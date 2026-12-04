import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "maintenance" / "platform-healthcheck.sh"
SERVICE = REPO_ROOT / "infrastructure" / "health" / "qacey-healthcheck.service"
TIMER = REPO_ROOT / "infrastructure" / "health" / "qacey-healthcheck.timer"
INSTALLER = REPO_ROOT / "scripts" / "maintenance" / "install-healthcheck.sh"


def arrays():
    text = SCRIPT.read_text(encoding="utf-8")
    declared = re.search(r"DECLARED_SERVICES=\((.*?)\)", text, re.S).group(1).split()
    optional = ["mcp-paperless"]
    expected = [name for name in declared if name not in optional]
    return expected, optional


def all_up_output(omit=None, omit_optional=False):
    expected, optional = arrays()
    lines = []
    for name in expected:
        if name != omit:
            lines.append(f"{name}\tUp (healthy)")
    if not omit_optional:
        for name in optional:
            lines.append(f"{name}\tUp (healthy)")
    return "\n".join(lines) + "\n"


def stopped_optional_output():
    expected, optional = arrays()
    lines = [f"{name}\tUp (healthy)" for name in expected]
    lines.extend(f"{name}\tExited (0) 2 hours ago" for name in optional)
    return "\n".join(lines) + "\n"


def run_with_fake_docker(output, fail=False, oracle=False, gate_only=False, expected=None):
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        docker = tmp_path / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            "if [ \"${FAKE_DOCKER_FAIL:-}\" = 1 ]; then echo 'docker daemon down' >&2; exit 1; fi\n"
            "cat \"$FAKE_DOCKER_OUTPUT\"\n",
            encoding="utf-8",
        )
        docker.chmod(0o755)
        output_file = tmp_path / "output.txt"
        output_file.write_text(output, encoding="utf-8")
        env = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "FAKE_DOCKER_OUTPUT": str(output_file),
            "FAKE_DOCKER_FAIL": "1" if fail else "",
        }
        args = ["--gate-only" if gate_only else "--dry-run"]
        if oracle:
            args.append("--oracle")
        else:
            expected = arrays()[0] if expected is None else expected
            args.append("--deployment-snapshot")
            for name in expected:
                args.extend(("--expected-service", name))
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env,
        )


class HealthcheckContractTests(unittest.TestCase):
    def test_all_expected_healthy_is_silent(self):
        result = run_with_fake_docker(all_up_output())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "")

    def test_missing_expected_container_is_reported(self):
        result = run_with_fake_docker(all_up_output(omit="vaultwarden"))
        self.assertEqual(result.returncode, 0)
        self.assertIn("MISSING: vaultwarden", result.stdout)

    def test_stopped_optional_service_is_silent(self):
        result = run_with_fake_docker(stopped_optional_output())
        self.assertEqual(result.stdout.strip(), "")

    def test_stopped_legacy_containers_are_silent(self):
        legacy = ("hermes-justin", "hermes-annique", "opencode-v2", "opencode-docker-control", "mnemo-postgres")
        leftover = "".join(f"{name}\tExited (1) 2 hours ago\n" for name in legacy)
        result = run_with_fake_docker(all_up_output() + leftover)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "")

    def test_docker_failure_reports_docker_error(self):
        result = run_with_fake_docker("", fail=True)
        self.assertIn("DOCKER_ERROR:", result.stdout)

    def test_expected_and_optional_cover_compose_services(self):
        text = (REPO_ROOT / "docker-compose.platform.yml").read_text(encoding="utf-8")
        body = text.split("services:", 1)[1]
        body = re.split(r"^(?:volumes|networks):", body, maxsplit=1, flags=re.M)[0]
        declared = set(re.findall(r"^  ([A-Za-z0-9_.-]+):\s*$", body, re.M))
        expected, optional = arrays()
        self.assertEqual(set(expected) | set(optional), declared)

    def test_oracle_only_checks_expected_edge_containers(self):
        output = "wireguard-oracle\tUp\noracle-traefik\tUp\ncrowdsec-oracle\tUp\n"
        self.assertEqual(run_with_fake_docker(output, oracle=True).stdout.strip(), "")
        result = run_with_fake_docker(output.replace("oracle-traefik\tUp\n", ""), oracle=True)
        self.assertIn("MISSING: oracle-traefik", result.stdout)
        self.assertNotIn("vaultwarden", result.stdout)

    def test_gate_only_preserves_failure_without_mail(self):
        result = run_with_fake_docker(all_up_output(omit="vaultwarden"), gate_only=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("MISSING: vaultwarden", result.stdout)

    def test_deployment_snapshot_preserves_authorized_stops(self):
        result = run_with_fake_docker("traefik\tUp (healthy)\n", gate_only=True,
                                      expected=["traefik"])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("vaultwarden", result.stdout)

    def test_monitor_defers_for_root_owned_hold(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("qacey_deployment_is_held", text)
        self.assertIn("Healthcheck deferred: authorized deployment hold is active", text)

    def test_timer_records_independent_observations_and_releases_deploy_lock_before_mail(self):
        # Exercise the real shell control flow against a disposable checkout.
        # Bypass only the root identity check; substitute paths and fake commands.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "scripts/maintenance/platform-healthcheck.sh"
            script.parent.mkdir(parents=True)
            lib = root / "scripts/lib"
            lib.mkdir()
            (lib / "platform-env.sh").write_text("load_platform_env() { return 0; }\n")
            (lib / "alert.sh").touch()
            control = root / "control"
            control.mkdir(mode=0o755)
            desired = control / "desired-services"
            desired.write_text("\n".join(arrays()[0]) + "\n")
            deploy_control = (REPO_ROOT / "scripts/lib/deploy-control.sh").read_text()
            deploy_control = deploy_control.replace("/etc/qacey-deploy", str(control))
            deploy_control = deploy_control.replace('[[ "$uid" != 0 ]]',
                                                    f'[[ "$uid" != {os.getuid()} ]]')
            (lib / "deploy-control.sh").write_text(deploy_control)
            lock = root / "deploy.lock"
            lock.touch()
            calls = root / "calls"
            code = SCRIPT.read_text().replace(" && $EUID -eq 0", "")
            code = code.replace("/run/lock/qacey-deploy.lock", str(lock))
            code = code.replace("/var/lib/qacey-dev-deploy/watchdog-incidents.sqlite", str(root / "absent"))
            script.write_text(code)
            (lib / "incident.py").write_text(
                f"""import fcntl, json, sys
with open({str(lock)!r}, 'rb') as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = True
    except BlockingIOError:
        acquired = False
with open({str(calls)!r}, 'a') as f:
    f.write(json.dumps([acquired, sys.argv[1:]]) + chr(10))
"""
            )
            docker = root / "docker"
            docker.write_text("#!/bin/sh\ncat \"$FAKE_DOCKER_OUTPUT\"\n")
            docker.chmod(0o755)
            output = root / "docker-output"
            output.write_text(all_up_output(omit="vaultwarden"))
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "FAKE_DOCKER_OUTPUT": str(output)}
            result = subprocess.run(["bash", str(script)], env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            records = [json.loads(line) for line in calls.read_text().splitlines()]
            self.assertEqual(len(records), 2)
            self.assertFalse(records[0][0])
            args = records[0][1]
            self.assertEqual(args[:2], ["--queue-only", "--batch"])
            samples = {k: status for k, status, _ in zip(args[2::3], args[3::3], args[4::3])}
            self.assertEqual(samples["home.container.vaultwarden"], "failed")
            self.assertEqual(samples["home.container.traefik"], "healthy")
            self.assertEqual(records[1], [True, ["--flush", "home."]])
            calls.unlink()
            result = subprocess.run(["bash", str(script), "--gate-only"], env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertFalse(calls.exists())

    def test_units_and_installer_exist(self):
        self.assertIn("OnCalendar=*:0/15", TIMER.read_text(encoding="utf-8"))
        self.assertIn("qacey-healthcheck", INSTALLER.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
