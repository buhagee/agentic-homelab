import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/deploy/check-paperless-cutover.py"
spec = importlib.util.spec_from_file_location("paperless_cutover", SCRIPT)
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


class CutoverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "data/db.sqlite3"
        self.source.parent.mkdir()
        self.pg_root = self.root / "pg19"
        self.pg_root.mkdir()
        self.active_pg_root = self.pg_root
        self.compose = {"services": {
            "paperless": {"environment": {"PAPERLESS_DBENGINE": "postgresql"},
                          "volumes": [{"type": "bind", "source": str(self.source.parent),
                                       "target": "/usr/src/paperless/data"}]},
            "paperless-postgres": {"image": "postgres:19",
                                   "volumes": [{"type": "bind", "source": str(self.pg_root),
                                                "target": "/var/lib/postgresql"}]},
        }}
        self.receipt = self.root / "control/receipt.json"
        self.addCleanup(patch.stopall)
        patch.object(cutover, "RECEIPT", self.receipt).start()
        self.cluster = "12345"
        self.document_rows = "4,original-checksum\n8,new-checksum\n"
        self.user_rows = '9,"person,name"\n'
        self.docker = patch.object(cutover, "docker", side_effect=self.fake_docker).start()

    def fake_docker(self, *args):
        if args[0] == "run":
            self.assertIn(f"type=bind,src={self.pg_root},dst=/var/lib/postgresql,readonly", args)
            self.assertIn("--read-only", args)
            self.assertEqual(args[args.index("--network") + 1], "none")
            return f"Database system identifier:    {self.cluster}\n"
        if args[0] == "inspect":
            self.assertEqual(args[-1], "candidate")
            return json.dumps([{"Type": "bind", "Source": str(self.active_pg_root),
                                "Destination": "/var/lib/postgresql"}])
        self.assertEqual(args[:2], ("exec", "candidate"))
        if "pg_control_system()" in args[-1]:
            return "12345\n"
        if "documents_document" in args[-1]:
            return self.document_rows
        self.assertIn("auth_user", args[-1])
        return self.user_rows

    def legacy_data(self):
        with sqlite3.connect(self.source) as db:
            db.executescript("""
                CREATE TABLE documents_document(id INTEGER, checksum TEXT);
                INSERT INTO documents_document VALUES (4, 'original-checksum');
                CREATE TABLE auth_user(id INTEGER, username TEXT);
                INSERT INTO auth_user VALUES (9, 'person,name');
            """)

    def test_fresh_install_needs_no_receipt_or_database_probe(self):
        cutover.check_cutover(self.compose)
        self.docker.assert_not_called()

    def test_sqlite_release_and_removed_services_can_roll_back(self):
        self.legacy_data()
        self.compose["services"]["paperless"]["environment"]["PAPERLESS_DBENGINE"] = "sqlite"
        cutover.check_cutover(self.compose)
        cutover.check_cutover({"services": {}})
        self.docker.assert_not_called()

    def test_legacy_install_needs_matching_import_in_the_selected_target(self):
        self.legacy_data()
        with self.assertRaisesRegex(ValueError, "requires a verified PostgreSQL import"):
            cutover.check_cutover(self.compose, "sqlite")
        self.document_rows = "4,wrong-checksum\n"
        with self.assertRaisesRegex(ValueError, "source documents_document"):
            cutover.check_cutover(self.compose, record_container="candidate")
        self.assertFalse(self.receipt.exists())
        self.document_rows = "4,original-checksum\n"
        self.user_rows = ""
        with self.assertRaisesRegex(ValueError, "source auth_user"):
            cutover.check_cutover(self.compose, record_container="candidate")
        self.assertFalse(self.receipt.exists())
        self.cluster = "54321"
        with self.assertRaisesRegex(ValueError, "different cluster"):
            cutover.check_cutover(self.compose, record_container="candidate")

    def test_copy_of_target_cluster_cannot_certify_the_live_bind(self):
        self.legacy_data()
        self.active_pg_root = self.root / "imported-clone"
        with self.assertRaisesRegex(ValueError, "different data bind"):
            cutover.check_cutover(self.compose, record_container="candidate")
        self.assertFalse(self.receipt.exists())

    def test_verified_cutover_works_and_a_changed_source_or_cluster_is_rejected(self):
        self.legacy_data()
        cutover.check_cutover(self.compose, record_container="candidate")
        cutover.check_cutover(self.compose, "sqlite")
        self.cluster = "789"
        with self.assertRaisesRegex(ValueError, "does not match"):
            cutover.check_cutover(self.compose)
        self.cluster = "12345"
        with sqlite3.connect(self.source) as db:
            db.execute("UPDATE auth_user SET username='changed'")
        with self.assertRaisesRegex(ValueError, "does not match"):
            cutover.check_cutover(self.compose)
        self.source.rename(self.source.with_suffix(".parked"))
        with self.assertRaisesRegex(ValueError, "expected the frozen source"):
            cutover.check_cutover(self.compose)

    def test_legacy_base_with_missing_source_and_uncheckpointed_writes_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "expected the frozen source"):
            cutover.check_cutover(self.compose, "sqlite")
        self.legacy_data()
        self.source.with_name("db.sqlite3-wal").write_bytes(b"pending")
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            cutover.check_cutover(self.compose, record_container="candidate")

    def test_target_build_hook_used_by_older_deployers_runs_before_building_images(self):
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        git("init", "-q")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        (repo / "versions.env").write_text("POSTGRES_VERSION=15\n")
        git("add", ".")
        git("commit", "-qm", "legacy SQLite deployment")
        base = git("rev-parse", "HEAD")
        for path in ("scripts/deploy/check-paperless-cutover.py", "scripts/testing/build-changed-images.sh"):
            dest = repo / path
            dest.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / path, dest)
        guard = repo / "scripts/deploy/check-paperless-cutover.py"
        guard.write_text(guard.read_text().replace(
            "/etc/qacey-deploy/paperless-sqlite-cutover.json", str(self.receipt)))
        (repo / "versions.env").write_text("PAPERLESS_DBENGINE=postgresql\n")
        git("add", ".")
        git("commit", "-qm", "PostgreSQL target")
        target = git("rev-parse", "HEAD")
        payload = self.root / "compose.json"
        payload.write_text(json.dumps(self.compose))
        docker_cli = self.root / "docker"
        docker_cli.write_text('#!/bin/sh\ntest "$1" = compose || exit 99\ncat "$COMPOSE_FIXTURE"\n')
        docker_cli.chmod(0o755)
        env = os.environ | {"COMPOSE_ENV_FILE": ".env", "COMPOSE_FIXTURE": str(payload),
                            "PATH": f"{self.root}:{os.environ['PATH']}"}
        args = ["bash", str(repo / "scripts/testing/build-changed-images.sh"), base, target]
        self.legacy_data()
        result = subprocess.run(args, env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires a verified PostgreSQL import", result.stderr)
        self.source.rename(self.source.with_suffix(".parked"))
        result = subprocess.run(args, env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected the frozen source", result.stderr)


if __name__ == "__main__":
    unittest.main()
