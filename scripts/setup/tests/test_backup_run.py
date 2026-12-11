import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


BACKUP = Path(__file__).resolve().parents[3] / "scripts/maintenance/backup.sh"


class NightlyBackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "backup.log"
        self.env = os.environ | {
            "FIXTURE": tmp.name,
            "RESTIC_CACHE_DIR": str(self.root / "cache"),
        }
        for key in ("B2_ACCOUNT_ID", "B2_ACCOUNT_KEY", "B2_BUCKET", "RESTIC_PASSWORD"):
            self.env.pop(key, None)

    def run_backup(self, *args, functions=""):
        self.log.unlink(missing_ok=True)
        script = """
source "$1"
shift
LOG_FILE="$FIXTURE/backup.log"
PLATFORM_DIR="$FIXTURE"
load_platform_env() { :; }
mountpoint() { return 0; }
rsync() { return "${RSYNC_RC:-0}"; }
send_alert() { echo "ALERT: $*"; }
""" + functions + '\nmain "$@"'
        result = subprocess.run(
            ["bash", "-c", script, "backup-fixture", str(BACKUP), *args],
            env=self.env, text=True, capture_output=True,
        )
        return result.returncode, self.log.read_text()

    def test_local_only_and_vanished_files_complete_both_mirrors(self):
        for rc in (0, 24):
            with self.subTest(rc=rc):
                self.env["RSYNC_RC"] = str(rc)
                status, log = self.run_backup("--dry-run")
                self.assertEqual(status, 0, log)
                self.assertIn("Phase 1 complete", log)
                self.assertIn("skipping offsite backup", log)
                self.assertNotIn("ALERT:", log)

    def test_mirror_failure_and_partial_credentials_alert_once(self):
        self.env["RSYNC_RC"] = "23"
        status, log = self.run_backup("--dry-run")
        self.assertNotEqual(status, 0)
        self.assertIn("rsync failed with exit code 23", log)
        self.assertEqual(log.count("ALERT:"), 1)
        del self.env["RSYNC_RC"]
        self.env["B2_BUCKET"] = "fixture"
        status, log = self.run_backup("--dry-run")
        self.assertNotEqual(status, 0)
        self.assertIn("B2 settings are incomplete", log)
        self.assertEqual(log.count("ALERT:"), 1)

    def test_offsite_verification_reports_its_configuration_status(self):
        status, log = self.run_backup("--verify-offsite")
        self.assertNotEqual(status, 0)
        self.assertIn("cannot verify offsite backup", log)
        self.assertNotIn("ALERT:", log)
        self.env.update(B2_ACCOUNT_ID="fixture", B2_ACCOUNT_KEY="fixture",
                        B2_BUCKET="fixture", RESTIC_PASSWORD="fixture")
        status, log = self.run_backup(
            "--verify-offsite",
            functions='restic() { echo "repository does not exist"; return 10; }',
        )
        self.assertNotEqual(status, 0)
        self.assertIn("not initialised", log)

    @unittest.skipUnless(shutil.which("restic"), "restic binary required for snapshot retention")
    def test_retention_keeps_two_host_job_snapshots_across_changing_dump_names(self):
        self.env.update(B2_ACCOUNT_ID="fixture", B2_ACCOUNT_KEY="fixture",
                        B2_BUCKET="fixture", RESTIC_PASSWORD="fixture")
        repo = self.root / "repository"

        def restic(*args):
            return subprocess.run(
                ["restic", "--repo", str(repo), *args], env=self.env, check=True,
                capture_output=True, text=True,
            ).stdout

        restic("init")
        path = self.root / "historical"
        path.touch()
        restic("backup", str(path))
        restic("backup", "--tag", "other-job", str(path))
        for _ in range(3):
            restic("backup", "--tag", "qacey-nightly", "--host", "other-host", str(path))
        unrelated = {item["id"] for item in json.loads(restic("snapshots", "--json"))}

        functions = """
restic() { command restic --repo "$FIXTURE/repository" "$@"; }
append_latest_db_backups() { RESTIC_PATHS=("$FIXTURE/$DUMP_NAME"); }
"""
        dumps = []
        for number in range(3):
            path = self.root / f"paperless_2026120{number + 1}.sql.gz"
            path.write_text(str(number))
            self.env["DUMP_NAME"] = path.name
            dumps.append(str(path))
            status, log = self.run_backup(functions=functions)
            self.assertEqual(status, 0, log)

        snapshots = json.loads(restic("snapshots", "--json"))
        self.assertTrue(unrelated.issubset(item["id"] for item in snapshots))
        retained = [item for item in snapshots if item["id"] not in unrelated]
        self.assertEqual({item["paths"][-1] for item in retained}, set(dumps[-2:]))
        self.assertEqual(len(retained), 2)


if __name__ == "__main__":
    unittest.main()
