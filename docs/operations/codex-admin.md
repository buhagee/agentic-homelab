# Native Codex administration

Qacey supports Codex remote control through `qacey-codex.service` and direct SSH
CLI through `qacey-codex run <project>`. OpenChamber remains available. Native
Codex uses its own approval UI and standard Linux sudo without a secret card.

This opt-in setup grants the development account standing passwordless authority
to run arbitrary commands as root or another user. Every process under that UID,
including OpenChamber, can use it. Codex user approval is an interaction policy.
The Linux grant remains available until the administrator revokes it.

## Configure native user approvals

From the development account, in the reviewed platform checkout, preview and
apply the user configuration. The helper preserves unrelated TOML values, saves
changed configuration to `config.toml.before-qacey-admin`, and adds three sudo
prompt rules in `.codex/rules/qacey-admin.rules`. Existing conflicting files need
manual review. Credentials are outside this operation.

```sh
python3 scripts/setup/configure-codex-admin.py
python3 scripts/setup/configure-codex-admin.py --apply
```

The configured values are `sandbox_mode = "workspace-write"`,
`approval_policy = "on-request"`, and `approvals_reviewer = "user"`.
Review active profiles, managed permissions and existing rules in the actual
client. Remove broad sudo allow rules through a reviewed edit. Keep command
approvals per invocation. A managed client that enforces automatic review needs
its policy changed to user review before acceptance. The helper cannot override
session or organization policy. Reload the client after a safe handoff.

## Install host authority

From the existing administrator account, preview and apply the installer.
It resolves the account from `/etc/qacey-codex/installation.json`, validates the
identity, serializes against other provisioners, validates sudoers, and installs
`/etc/sudoers.d/90-qacey-codex-admin` as root with mode 0440. Conflicting files are
rejected. The grant is `ACCOUNT ALL=(ALL:ALL) NOPASSWD: ALL`.

```sh
sudo python3 -I -B scripts/setup/install-codex-admin.py
sudo python3 -I -B scripts/setup/install-codex-admin.py --apply
```

Keep the administrator terminal available. Check `sudo -l -U dev-agent` for the
effective host rules, substituting the provisioned account if different. Remove
an earlier `90-codex-dev-agent` test-only file through administrator review if
present. Installation is explicit and independent of baseline publication.
Routine Qacey deployments preserve the grant. Revoked grants require explicit
reinstallation.

## Repair the disk-backed temporary path

If sandbox startup reports permission denied beneath `/var/lib/qacey-tmp/data`,
inspect the mount and source ownership from the administrator terminal.

```sh
findmnt -T /tmp -o TARGET,SOURCE,FSTYPE,OPTIONS
sudo stat -c '%U:%G %a %F' /var/lib/qacey-tmp /var/lib/qacey-tmp/data
sudo namei -l /var/lib/qacey-tmp/data
```

For the documented Qacey disk-backed mount, verify real root-owned directories,
mode 1777 on `data`, and the existing source mounted at `/tmp`. A parent mode of
0700 prevents sandbox launchers from traversing the canonical backing path.
Repair only that parent after verifying the layout.

```sh
sudo chmod 0711 /var/lib/qacey-tmp
```

This requires no remount or scratch cleanup. The durable storage setup in
[Temporary storage](openchamber-memory.md) uses 0711 for new installations.
A different mount layout requires diagnosis before applying this repair.

## Verify both entry points

Use the existing Codex remote-control connection and a direct SSH login as the
development account with `qacey-codex run /home/dev-agent/projects/PROJECT`.
Run an ordinary sandbox command, decline one sudo request and confirm it does
not execute, then approve the following read-only command through native sandbox
escalation. Its successful output is `0`.

```sh
/usr/bin/sudo -n -- /usr/bin/id -u
```

The agent process stays under the development identity. Direct SSH and remote
control are the supported elevation entry points. The hardened legacy tmux
service has `NoNewPrivileges=true`, which prevents sudo elevation there.

Check effective approval behavior in each client, OpenChamber health, and native
service status separately. Grant installation does not restart services. Any
necessary Codex restart requires a handoff of active work and a maintenance
window. Keep OpenChamber's existing password route available while it remains
in use; this Codex workflow does not depend on it.

## Revoke and recover

Preview and revoke from the administrator terminal.

```sh
sudo python3 -I -B scripts/setup/install-codex-admin.py --revoke
sudo python3 -I -B scripts/setup/install-codex-admin.py --revoke --apply
```

The installer removes only its exact managed grant and validates host policy.
Already running commands can finish. Confirm subsequent sudo calls fail if no
other host rule grants access. User approval settings can remain enabled.
To restore prior client settings, review the saved backup against any subsequent
edits and restore deliberately. Reinstallation requires the explicit apply step.

References include [Codex approvals](https://learn.chatgpt.com/docs/agent-approvals-security)
and the [sudoers manual](https://www.sudo.ws/docs/man/1.9.14/sudoers.man.pdf).
