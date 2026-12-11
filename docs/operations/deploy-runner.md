# Self-Hosted Deploy Runner

This is the deployment path for `buhagee/qacey_platform`. Merges to `main`
dispatch to the private `buhagee/homeserver-deploy` repository, where a
self-hosted runner invokes the host deploy script.

The runner is deploy-only: it has no Docker group, no repository write access,
no `.env` or `secrets/.env` access, and sudo only to
`/usr/local/sbin/homeserver-deploy`.

## Flow

```
qacey_platform push to main
  -> .github/workflows/deploy-dispatch.yml
  -> repository_dispatch {app, sha}
  -> homeserver-deploy workflow
  -> self-hosted runner (github-runner)
  -> sudo /usr/local/sbin/homeserver-deploy app sha
  -> runuser -u buhagiar -- scripts/deploy/auto-deploy.sh sha
```

## 1. Create the deploy repository

The private repository already exists at
`https://github.com/buhagee/homeserver-deploy`. It contains only
`.github/workflows/deploy.yml`.

## 2. Install the runner

Generate a runner registration token from the deploy repository:

- GitHub → `buhagee/homeserver-deploy` → Settings → Actions → Runners →
  New self-hosted runner, or
- `gh api -X POST repos/buhagee/homeserver-deploy/actions/runners/registration-token --jq .token`

Then run as root on the homeserver:

```sh
cd /srv/agentic-homelab

sudo bash scripts/deploy/install-github-runner.sh \
  --url https://github.com/buhagee/homeserver-deploy \
  --token <registration-token>
```

The installer creates the `github-runner` user, downloads the pinned runner
`2.338.2`, verifies its SHA256, registers it with the `homeserver-deploy`
label, and installs/starts the systemd service.

## 3. Install the dispatcher

```sh
sudo bash scripts/deploy/install-deploy-dispatcher.sh
```

This installs:

- `/usr/local/sbin/homeserver-deploy` (root-owned, allowlist only)
- `/etc/sudoers.d/qacey-deploy`
- `/etc/qacey-deploy/desired-services` (root-owned lifecycle allowlist)
- `/var/log/qacey-deploy.log` (owned by `buhagiar`)
- `/etc/tmpfiles.d/qacey-deploy-lock.conf` creates `/run/lock/qacey-deploy.lock`
  at boot, owned by `buhagiar:buhagiar` with mode `0600`. The dispatcher
  installer applies the same rule in place to the live lock.

On first installation, the desired-service allowlist is initialized from the
currently running `qacey-platform` Compose services. Reinstalling the dispatcher
validates but never overwrites that lifecycle state.

Sudoers entries:

```text
github-runner ALL=(root) NOPASSWD: /usr/local/sbin/homeserver-deploy
buhagiar ALL=(root) NOPASSWD: /usr/bin/systemctl start qacey-db-backup.service
```

## 4. Create the dispatch token

Create a fine-grained personal access token from a bot/machine account, scoped
only to `buhagee/homeserver-deploy`:

- Contents: read and write

Store it in `buhagee/qacey_platform` as the Actions secret
`DEPLOY_DISPATCH_TOKEN`. The app dispatch workflow skips when the secret is
missing, so merges are not noisy until it is configured.

## 5. Verify

Runner:

```sh
gh api repos/buhagee/homeserver-deploy/actions/runners \
  --jq '.runners[] | {name,status,busy,labels}'
```

Expected: one online, idle runner with the `homeserver-deploy` label.

Dry run:

```sh
cd /srv/agentic-homelab
bash scripts/deploy/auto-deploy.sh --dry-run "$(git rev-parse HEAD)"
```

Real dispatch:

```sh
gh workflow run deploy-dispatch.yml --ref main
```

Then:

```sh
gh run list --repo buhagee/homeserver-deploy --limit 3
sudo tail -100 /var/log/qacey-deploy.log
```

## Deploy behavior

When retiring Ollama, remove its exact line from the host’s root-owned
`/etc/qacey-deploy/desired-services` before deploying the retirement. The
health monitor treats any desired service absent from Compose as an error.

The deploy script:

1. Refuses a dirty tracked working tree. Untracked `.env` and `secrets/.env`
   are preserved and never cleaned.
2. Verifies the SHA is on `origin/main` and is the current tip.
3. If the target SHA matches the last successfully deployed SHA recorded in
   `~/.local/state/qacey-deploy/last-good`, checks platform health and retries
   any explicitly enrolled native development update. It does not pull or
   recreate the main platform stack.
4. Dumps Immich PostgreSQL and Paperless SQLite before changing
   images. The preflight accepts PostgreSQL (`.sql.gz`) or Paperless SQLite
   (`.sqlite3.gz`) dumps newer than two hours.
5. Builds changed local images.
6. Snapshots the running Compose services and intersects them with the root-owned
   desired-service allowlist and the target revision's declared services.
7. Pulls and updates only that intersection with `--no-deps --wait`; stopped,
   unapproved, profile-gated, and newly introduced services are not activated.
8. Runs the platform healthcheck against the same deployment snapshot.
9. Records platform success, then invokes the optional native development
   updater if installed. Its failures alert separately and do not trigger
   platform rollback. See [managed native updates](development.md#managed-updates-through-qacey).

The data-store images are digest-pinned in `versions.env`
(`IMMICH_POSTGRES_VERSION`, `POSTGRES_VERSION`,
`REDIS_VERSION`), so `compose pull` cannot move them without a commit. Other
images are still tag-pinned; a real deploy may pull a moved tag.

Stateless failures roll back to the previous commit. Stateful failures leave
the containers in place, write a failed-SHA marker, and alert; restore the
database manually from `/mnt/hdd1/qacey/db-backups` if needed.

## Lifecycle controls

Before enabling automation from a revision that introduces these controls, rerun
`sudo bash scripts/deploy/install-deploy-dispatcher.sh` from that revision. The
installer snapshots the currently running services once; automation fails closed
until the root-owned desired-state file exists.

Only root can change automated service intent. To authorize and explicitly start
a service, add its exact Compose service name to
`/etc/qacey-deploy/desired-services`, then start that service from the operator
terminal. Removing a name authorizes it to remain stopped; stop it separately
after saving the file. A routine deployment never treats an allowlist edit alone
as permission to start a currently stopped service.

For incident containment or maintenance, create the deployment hold before
stopping services:

```sh
sudo flock /var/lock/qacey-deploy.lock \
  install -o root -g root -m 0644 /dev/null /etc/qacey-deploy/hold
```

The dispatcher, ten-minute reconciler, and home health monitor all recognize the
hold. Reconciliation stops before fetching or mutating Compose, and health
monitoring reports an authorized deferral instead of an unexpected outage. When
maintenance is complete, remove the hold from the administrative terminal:

```sh
sudo rm -f /etc/qacey-deploy/hold
```

## Reconciliation timer

Rapid merges do not need one deploy per commit. The newest `main` tip contains
all earlier commits, so an older dispatch is skipped as `superseded`. The
host also runs `qacey-deploy-reconcile.timer` every 10 minutes; it fetches
`origin/main` and deploys the tip if it differs from `last-good`. That catches
dropped dispatches and GitHub outages. On hosts enrolled for native development
updates, it also retries a pending native update when the platform is already at
that tip, using the same platform lock and health check.

Install the reconciliation timer:

```sh
sudo bash scripts/deploy/install-reconcile-timer.sh
systemctl list-timers qacey-deploy-reconcile.timer --no-pager
```

## Troubleshooting

- Runner offline: `systemctl status 'actions.runner.*' --no-pager`.
- Permission denied: confirm the sudoers file validates with
  `visudo -cf /etc/sudoers.d/qacey-deploy`.
- Dispatch skipped: `DEPLOY_DISPATCH_TOKEN` is missing or expired.
- Deploy refused: `git status --short` shows tracked changes, or the target
  SHA is not on `origin/main`.
- Failed SHA loop: fix forward with a new commit; the deploy script refuses the
  recorded failed SHA.

## Native reconciliation incident notifications

Native reconciliation is retried every ten minutes even if the platform revision
has not changed. A failed native reconciliation opens a durable incident in the
deployment operator's private `~/.local/state/qacey-incidents/state.sqlite`.
Repeated failures do not enqueue reminders. Two verified successful native
reconciliations at least 60 seconds apart close the incident and enqueue one
recovery message. A paused, pending, unrecognised or deferred result is not a
successful observation. Contention on the validated shared native
deployment/watchdog lock is an expected deferral, not a failed deployment:
`apply` reports pending (`deployment-lock-busy`) without touching the active
worker's journal or quiet observation. The platform hook also recognises the
exact older helper's lock-contention error during the transition. Invalid
locks, permission errors and other failures still alert. Operator pause and
resume still fail when they cannot acquire the lock; retry them explicitly.
This incident covers the deployment result, not runtime availability, proxy
health, or Private Relay connectivity.

Notification state is committed before SMTP delivery; undelivered transitions
are retried on later observations, including deferred updates. Configuration
errors do not erase queued notifications or affect deployment outcomes. Do not
delete the incident database to silence alerts. SMTP is not exactly-once: loss
of an acknowledgement or interruption after acceptance may replay a message.
Native reconciliation is a separate incident from runtime health. Container
and platform deployment notification ownership is described below.

## Container and platform deployment incident ownership

The root home healthcheck owns container outage notifications. Deployment health
gates use `--gate-only` (no email/state writes). Each expected container and
Docker inspection has its own durable incident; a failed inspection does not
invent individual container failures. Startup and intentionally stopped optional
containers are unknown, not recovery. Two healthy observations at least 60s
apart close an open incident. The health timer samples under the deployment
lock; SMTP runs outside that lock and drains at most two container transitions
per scheduled run. A failed SMTP acknowledgement may replay a message; periodic
reminders are not sent. For deliberate maintenance, stop the health timer first,
then start it after the intended services have been restored. `--dry-run` is
read-only and does not deliver mail. Deployment failures use a separate durable
incident; a known failed revision retries its mail without redeploying. Recovery
requires a successful platform health gate and two successful reconciliation
observations. Backup and CrowdSec security notifications remain separate.

### Optional Oracle container health monitor

The edge previously had no equivalent container-health timer in this repository.
On a new Oracle VPS, create the private configuration in the reviewed checkout before entering credentials.

```sh
sudo install -m 0600 -o root -g root .env.oracle.example .env.oracle
sudoedit .env.oracle
```

For an existing configuration, set the owner to root and the mode to 0600. The deployer and bouncer repair script check these permissions before reading the WireGuard, DNS and SMTP credentials.

On the Oracle VPS only, from its reviewed checkout containing `.env.oracle`, run:

```sh
sudo bash scripts/maintenance/install-oracle-healthcheck.sh
sudo systemctl start qacey-oracle-healthcheck.service
sudo journalctl -u qacey-oracle-healthcheck.service -n 20 --no-pager
```

The monitor checks the three existing edge containers, not end-to-end tunnel,
TLS, public uptime or relay reachability. It uses the same incident machinery,
Oracle's existing Compose SMTP configuration and independent host-local state.
Its lock coordinates with the updated Oracle deployment script; stop the timer
for manual edge maintenance. The home updater does not install or enable the
Oracle timer. Do not rerun the Oracle stack deployment solely to install it.

## Adding services

Put each external release in `versions.env` with a Renovate annotation and match the package in `renovate.json`. Reference that pin in Compose. Main platform services use the existing desired-services enrollment described above. For a separate stack or native unit, add its deployment entry point to `infrastructure/service-updates.json` and document one-time enrollment, stopped-service behavior and health verification. Native third-party runtimes declare their release pin. For platform code and OS-provided executables, record how the executable is delivered. The required Compose check discovers tracked stacks and systemd service files, checks each image's package against its pin, and rejects missing deployment ownership.
