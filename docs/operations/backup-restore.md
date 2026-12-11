# Backup and restore

Nightly backup runs at **03:00 Sydney time**:

1. `qacey-db-backup.service` writes logical PostgreSQL dumps to
   `/mnt/hdd1/qacey/db-backups/`.
2. `qacey-backup.service` mirrors SSD/HDD1 to HDD2, then writes the offsite
   restic snapshot.
3. `qacey-backup-verify.timer` checks at **18:00 UTC** that the newest snapshot
   is under 24 hours old and runs `restic check --read-data-subset=1/50`.

## What is offsite

- Selected service state under `/mnt/ssd/qacey`, including Vaultwarden,
  Paperless, Traefik certificates, CrowdSec, AdGuard, WireGuard, and Home Assistant.
- The newest Immich and Paperless logical database backups from their configured engines.
- Platform `.env`, `secrets/.env`, `docker-compose.platform.yml`, and
  `versions.env`.
- The isolated secret directory, normally `~/.config/qacey-secrets` in the deployment account’s home.
- Immich, Nextcloud, and Paperless media are not offsite. They exist on
  HDD1 and the HDD2 mirror only.

Restic encrypts everything. Keep `RESTIC_PASSWORD` in a password manager
outside the host; without it the offsite repository cannot be restored.

The nightly job tags new snapshots `qacey-nightly` and keeps the latest two for
the current host, including when database dump filenames change. Snapshots
created before tagging, and snapshots from other hosts or jobs, retain their
existing history. To adopt an older snapshot after checking its host and paths
with `restic snapshots`, use `restic tag --add qacey-nightly SNAPSHOT_ID`.

## Verify

```sh
sudo bash scripts/maintenance/backup.sh --verify-offsite
sudo bash scripts/maintenance/verify-backup.sh
systemctl list-timers qacey-backup.timer qacey-backup-verify.timer --no-pager
```

`verify-backup.sh` emails on a stale snapshot, missing repository, or failed
sampled check.

## Restore Vaultwarden

Non-destructive drill:

```sh
sudo bash scripts/maintenance/restore-drill.sh
```

It restores the latest Vaultwarden path from restic to `/tmp`, opens the SQLite
database read-only, starts a throwaway container, and checks `/alive`.
Production is not touched.

## Restore platform config and secrets

Open a root Bash recovery shell with `B2_ACCOUNT_ID`, `B2_ACCOUNT_KEY`, `B2_BUCKET` and `RESTIC_PASSWORD` from your credential store. Choose the home-server snapshot and use the checkout path shown for its Compose file. The example stages the configuration and the files behind its absolute symlinks in a private temporary directory.

```bash
(
set -euo pipefail
export B2_ACCOUNT_ID B2_ACCOUNT_KEY
export RESTIC_REPOSITORY="b2:${B2_BUCKET}:/qacey"
export RESTIC_PASSWORD

restic snapshots --latest 5
read -r -p "Snapshot ID: " snapshot
restic ls "$snapshot" | grep '/docker-compose\.platform\.yml$'
read -r -p "Absolute checkout directory in this snapshot: " checkout
stage=$(realpath -e -- "$(mktemp -d)")
restic restore "$snapshot" --target "$stage" \
  --include "$checkout/.env" --include "$checkout/secrets/.env" \
  --include "$checkout/docker-compose.platform.yml" --include "$checkout/versions.env"
test -f "$stage$checkout/docker-compose.platform.yml"
test -f "$stage$checkout/versions.env"

for name in .env secrets/.env; do
  saved="$stage$checkout/$name"
  if [[ -L "$saved" ]]; then
    target=$(readlink "$saved")
    [[ "$target" == /* ]]
    restic restore "$snapshot" --target "$stage" --include "$target"
    saved="$stage$target"
  fi
  if [[ ! -f "$saved" || -L "$saved" || "$(realpath -e -- "$saved")" != "$stage/"* ]]; then
    echo "Could not verify $name inside the restore directory" >&2
    exit 1
  fi
done
printf 'Verified configuration and both environment files in %s\n' "$stage"
)
```

## Verify a PostgreSQL dump

Use the [Immich or Paperless restore drill](#restore-immich-and-paperless) to test the latest dump in a disposable database. Schedule a maintenance window and stop the owning application before restoring a production database.

## Paperless database

The release settings in `versions.env` select the Paperless database engine and PostgreSQL bind mount. SQLite releases back up `paperless/data/db.sqlite3`. PostgreSQL releases write `paperless_*.sql.gz` from the active `paperless-postgres` database. Offsite selection and the deployment freshness check require the format for the selected engine.

The PostgreSQL 19 image mounts a separate host directory at `/var/lib/postgresql`.
A fresh installation can start directly with PostgreSQL. If the active Paperless
data directory contains a legacy `db.sqlite3`, startup and automatic deployment
require a verified import. Keep the SQLite file in place. Older deployment scripts
back it up before checking out the new release.

1. Put deployment on hold and freeze writes to the SQLite installation, including
   incoming requests, scheduled imports and the consumption directory. Keep a
   verified offline copy of its database, data directory and media together for
   rollback. Use the old Paperless application to export to a private directory
   with enough space, for example `docker exec paperless document_exporter /tmp/paperless-export`
   followed by `docker cp paperless:/tmp/paperless-export/. "$export_dir/"`.
   Stop the old application's writers and checkpoint SQLite. The source hash must
   remain stable and its WAL and rollback journal must be absent or empty.
2. Stage a separate Paperless instance on an isolated Docker network with the
   **same Paperless version**, a dedicated Redis and the target PostgreSQL image
   and data bind from the target Compose release. Give the staged app empty,
   private data and media directories and mount the export read-only at
   `/import`. Run `docker exec "$staged_app" document_importer /import` against
   the empty database. An already migrated host can use its existing PostgreSQL
   container and skip this import.
3. Check document and user IDs, metadata, timestamps and the restored files.
   Run `docker exec "$staged_app" document_sanity_checker` and resolve any
   discrepancies. Regenerate API tokens where needed. On promotion, ensure the
   live data and media bind paths contain the verified files. Keep the frozen
   source `db.sqlite3` at its original path and the offline rollback copy intact.
4. From a checkout of the **target** release, run the following as the operator.
   Set `live_checkout` to the active deployment checkout and `staged_pg` to the
   PostgreSQL container verified above. Use `paperless-postgres` on an already
   migrated host. The config stream contains secrets and goes directly to the
   verifier.

   ```bash
   set -o pipefail
   docker compose -f docker-compose.platform.yml --env-file versions.env \
     --env-file "$live_checkout/.env" --env-file "$live_checkout/secrets/.env" \
     --project-name qacey-platform config --format json |
     sudo python3 scripts/deploy/check-paperless-cutover.py --record "$staged_pg"
   ```

   The verifier compares source document IDs and checksums and user IDs and names
   with PostgreSQL. It checks the container's actual data mount and cluster ID
   against the configured target, then records the SQLite SHA-256, bind and cluster ID in
   `/etc/qacey-deploy/paperless-sqlite-cutover.json`. A later change to the
   source or replacement of the target cluster requires verification again.
5. Shut down the staged services before activating the live Compose project.
   Only one PostgreSQL server can own the target bind. Release the deployment
   hold after promoting the verified files. If an earlier dispatcher already
   marked this SHA failed, confirm the cutover check caused that failure and
   move the matching `~/.local/state/qacey-deploy/failed-sha` aside before
   retrying the same release. Reconciliation preserves stopped services. If
   Paperless was stopped to freeze writes, start the intended Paperless services
   from the verified release as the operator after reconciliation. Enable writes
   after the live application passes the same data checks. To roll back, freeze writes again, preserve any new
   PostgreSQL changes, and restore the matching SQLite release, data and media
   from the offline copy.

## Restore Immich and Paperless

Immich restores the newest PostgreSQL dump into a throwaway container.
Paperless restores its PostgreSQL dump into an isolated container, or checks the SQLite backup for a SQLite release.
Neither drill mounts production data or stops production services.

```sh
sudo bash scripts/maintenance/restore-drill-immich.sh
sudo bash scripts/maintenance/restore-drill-paperless.sh
```

The Immich drill runs a table/count query and samples the HDD2 media mirror
under `upload/`, `library/`, `thumbs/`, or `encoded-video/`. The Paperless drill counts restored documents. The SQLite drill also checks database integrity and samples the media mirror. The throwaway container or temporary directory is removed on
exit.

## Restore media

Immich, Nextcloud, and Paperless media are restored from the HDD2 mirror:

```text
/mnt/hdd2/qacey/hdd1-mirror/immich
/mnt/hdd2/qacey/hdd1-mirror/nextcloud
/mnt/hdd2/qacey/ssd-mirror/paperless
```

The mirror is not offsite. A fire, theft, or ransomware event can destroy both
the primary and the mirror.

## Known gaps

- The Immich and Paperless database drills passed on 2026-11-20. Full media
  restore was not tested; only a mirror sample was checked.
- Home Assistant and Vaultwarden are captured as live SQLite files; the
  Vaultwarden drill passes, but a SQLite-safe dump is not part of the nightly
  payload.
- B2 object lock/immutability is not enabled. Use a bucket-scoped key and keep
  a deletion credential off the host.
