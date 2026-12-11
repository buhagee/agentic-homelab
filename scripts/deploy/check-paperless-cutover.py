#!/usr/bin/env python3
"""Verify a SQLite-to-PostgreSQL cutover before activating Paperless."""

import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile


RECEIPT = Path("/etc/qacey-deploy/paperless-sqlite-cutover.json")


def bind_source(service, target):
    mount = next((v for v in service["volumes"] if v["target"] == target), None)
    if not mount or mount["type"] != "bind" or not Path(mount["source"]).is_absolute():
        raise ValueError(f"cannot resolve data bind for {target}")
    return Path(mount["source"])


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True)


def has_sqlite_data(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"expected a regular SQLite database at {path}")
    return info.st_size > 0


def sqlite_fingerprint(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compare_import(source, container):
    # The operator freezes the source first. All reads use a read-only connection.
    with sqlite3.connect(f"{source.as_uri()}?mode=ro&immutable=1", uri=True) as db:
        for table, fields in (("documents_document", "id, checksum"), ("auth_user", "id, username")):
            query = f"SELECT {fields} FROM {table}"
            rows = docker("exec", container, "psql", "-X", "-q", "-U", "paperless", "-d", "paperless",
                          "-v", "ON_ERROR_STOP=1", "-c", f"COPY ({query}) TO STDOUT WITH (FORMAT csv)")
            imported = set(map(tuple, csv.reader(io.StringIO(rows))))
            if any(tuple(map(str, row)) not in imported for row in db.execute(query)):
                raise ValueError(f"the prepared PostgreSQL database is missing or differs from a source {table} row")


def check_cutover(compose, previous_engine=None, record_container=None):
    service = compose["services"].get("paperless")
    if not service or service["environment"].get("PAPERLESS_DBENGINE") != "postgresql":
        if record_container:
            raise ValueError("recording a cutover requires a PostgreSQL target release")
        return

    source = bind_source(service, "/usr/src/paperless/data") / "db.sqlite3"
    for suffix in ("-wal", "-journal"):
        if has_sqlite_data(Path(str(source) + suffix)):
            raise ValueError("freeze SQLite writes and checkpoint the source before verifying cutover")

    try:
        receipt = json.loads(RECEIPT.read_text())
    except FileNotFoundError:
        receipt = None
    if not has_sqlite_data(source):
        if previous_engine == "sqlite" or receipt is not None or record_container:
            raise ValueError(f"expected the frozen source at {source}; restore it before verifying the import")
        return
    if receipt is None and not record_container:
        raise ValueError("legacy SQLite data requires a verified PostgreSQL import; see docs/operations/backup-restore.md")
    fingerprint = sqlite_fingerprint(source)

    postgres = compose["services"]["paperless-postgres"]
    # The official image reads PGDATA for its own pinned major and mount layout.
    mounts = [v for v in postgres["volumes"] if v["target"] in
              ("/var/lib/postgresql", "/var/lib/postgresql/data")]
    if len(mounts) != 1:
        raise ValueError("cannot identify the target PostgreSQL data bind")
    destination = mounts[0]["target"]
    pg_root = bind_source(postgres, destination)
    pg_env = postgres.get("environment", {})
    pgdata = ["--env", f"PGDATA={pg_env['PGDATA']}"] if pg_env.get("PGDATA") else []
    control = docker("run", "--rm", "--network", "none", "--read-only", "--env", "LC_ALL=C", *pgdata,
                     "--mount", f"type=bind,src={pg_root},dst={destination},readonly",
                     "--entrypoint", "pg_controldata", postgres["image"])
    match = re.search(r"^Database system identifier:\s*(\d+)\s*$", control, re.MULTILINE)
    if not match:
        raise ValueError("cannot identify the prepared PostgreSQL cluster")
    evidence = {"sqlite_sha256": fingerprint, "postgres_bind": str(pg_root),
                "postgres_system_identifier": match[1]}

    if record_container:
        active_mounts = json.loads(docker("inspect", "--format", "{{json .Mounts}}", record_container))
        if not any(m["Type"] == "bind" and m["Destination"] == destination
                   and Path(m["Source"]).resolve() == pg_root.resolve() for m in active_mounts):
            raise ValueError("the nominated PostgreSQL container is using a different data bind")
        sql = "SELECT system_identifier FROM pg_control_system()"
        active = docker("exec", record_container, "psql", "-XAt", "-U", "paperless", "-d", "paperless",
                        "-v", "ON_ERROR_STOP=1", "-c", sql).strip()
        if active != match[1]:
            raise ValueError("the nominated PostgreSQL container is using a different cluster")
        compare_import(source, record_container)
        RECEIPT.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=RECEIPT.parent, delete=False) as handle:
            try:
                json.dump(evidence, handle)
                handle.write("\n")
                handle.flush()
                os.fchmod(handle.fileno(), 0o644)
                os.replace(handle.name, RECEIPT)
            finally:
                Path(handle.name).unlink(missing_ok=True)
        print(f"Recorded the verified Paperless cutover in {RECEIPT}")
    elif receipt != evidence:
        raise ValueError("cutover receipt does not match the frozen SQLite database and target PostgreSQL cluster")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-engine")
    parser.add_argument("--record", metavar="POSTGRES_CONTAINER",
                        help="compare the prepared import with SQLite and record its cluster identity")
    args = parser.parse_args()
    try:
        check_cutover(json.load(sys.stdin), args.previous_engine, args.record)
    except (KeyError, OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        sys.exit(f"Paperless cutover check failed: {exc}")
