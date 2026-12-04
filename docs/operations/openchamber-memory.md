# OpenChamber memory incident

The home server has about 30.6 GiB RAM and 4 GiB swap. On November 27 the kernel
reported three global OOM kills in `qacey-openchamber.service`. At 17:53 UTC a
single victim used 19.49 GiB anonymous RSS; the unit peaked at 21.4 GiB.
`MainThread` does not identify the executable. Do not attribute a leak to a
session based solely on token counts or to a binary based on its cgroup.

The managed unit throttles at 8 GiB and caps the whole service tree at 12 GiB,
with a separate 2 GiB swap ceiling. A cgroup OOM terminates the unit as a group.
Systemd waits 15 seconds before restarting and permits three starts per 15
minutes. These are host protection limits, not a measured allowance for every
build. Reassess under real workloads; do not induce an OOM to test them.

During this incident the safe bridge to the managed unit is a **current-cgroup
only** emergency cap. With the native deployment lock held, verify the unit's
active invocation, exact cgroup, memory and swap usage, and the absence of a
transaction. Write `memory.high`, `memory.swap.max`, then `memory.max` only if
current usage is comfortably below each limit. Record and verify the actual
values. This does not edit the unit, change the baseline or create a systemd
drop-in. The kernel settings may disappear at service restart or manager
reconfiguration. Do not rely on them for the next invocation. Do not run swapoff.

Use the supported session interrupt and verify **both** inactive execution and
`goal.status=paused` before blaming or resuming autonomous work. Preserve pending
dispatch results, worktrees and history. Sample unit and host memory PSI, swap,
`memory.current`, `memory.stat` and `memory.events` over time. A flat short
sample is not proof of a fix. A new cgroup resets its counters; consult the
kernel journal across restarts. If the start limit trips, investigate before
manually clearing it. Do not bypass idle admission or reopen revoked ingress.

After a reviewed merge, let the independent reconciliation timer publish the
managed unit at an idle window. Compare `systemctl show` and the cgroup files;
verify both runtimes and the originally intended ingress before declaring
recovery. Do not re-enroll to accept unexpected drift.

## November 29: shared memory and agent scratch accumulation

The service had about 6.14 GiB of resident `shmem`; `/tmp/opencode` contained
6.4 GiB of agent-generated archives, test workspaces and dependencies. Host
`/tmp` was a 16 GiB tmpfs at 92% usage, swap was effectively full and full
memory PSI was about 70%. After a supervised stop the private artifacts were
reclaimed and memory PSI returned to zero. About 7.4 GiB of unrelated host
scratch remained. This explains the latest stalls, not necessarily earlier
anonymous-memory OOM victims.

The managed launcher explicitly supplies `TMPDIR`, `TMP` and `TEMP` as
`/var/tmp`. Keep `PrivateTmp=true`: systemd isolates both temporary directories
and normally cleans the private storage on service stop. On this host
`/var/tmp` is on ext4. Check the backing storage on other hosts. This preference
cannot redirect tools that hardcode `/tmp`; the host opt-in below covers them
and other development accounts.

### Operator-only disk-backed host /tmp migration

Ubuntu 26.04 defaults to `tmp.mount` backed by tmpfs. For a build-heavy host,
use the reviewed optional `infrastructure/deploy/tmp.mount.d/60-qacey-disk.conf`
drop-in to bind a directory on the root disk to `/tmp`, keeping `nodev,nosuid`
and sticky mode. The root-only parent prevents unprivileged users from using
an alternate source path to bypass mount flags. This is a host-wide policy,
**not** part of automatic platform or native deployment. It does not create a
quota or a separate partition. The root filesystem can fill; review space and
inode usage and existing disk monitoring before adoption.

In an independent administrative terminal, check `findmnt -T /tmp`,
`findmnt -T /var/lib`, `df -h /var/lib`, `df -i /var/lib`, `systemctl cat tmp.mount`
and `findmnt --fstab --mountpoint /tmp`. Stop if `/tmp` has a custom mount,
existing conflicting overrides, a symlink, or the source is not on disk.
Check the vendor mount flags: preserve any stricter site-specific flags. Save
important scratch artifacts to protected disk locations and finish affected
work before reboot. Do not live-unmount, remount, restart tmp.mount or delete
shared temporary files while other processes may be using them. Confirm
independent SSH/console access and normal backup/reboot readiness. Pause native
updates only after checking that no transaction is open.

From a reviewed checkout, on the approved home server only (not Oracle):

```sh
sudo install -d -o root -g root -m 0711 /var/lib/qacey-tmp
sudo install -d -o root -g root -m 1777 /var/lib/qacey-tmp/data
sudo install -D -o root -g root -m 0644 \
  infrastructure/deploy/tmp.mount.d/60-qacey-disk.conf \
  /etc/systemd/system/tmp.mount.d/60-qacey-disk.conf
sudo systemctl daemon-reload
sudo systemd-analyze verify tmp.mount
systemctl cat tmp.mount
```

The source parent needs mode 0711 so unprivileged sandbox launchers can traverse
the canonical backing path. This permits traversal while keeping directory
listing private. For an existing verified root-owned installation with the
root-owned sticky data directory, repair only the parent with
`sudo chmod 0711 /var/lib/qacey-tmp`. This requires no remount or scratch cleanup.

Do not adopt a pre-existing source path unless its ownership, mode, contents
and absence of symlinks are independently verified. Reboot in the approved
maintenance window; do not use `--now`. After reconnecting, require the `/tmp`
mount to be disk-backed, `nodev,nosuid`, and root-owned mode 1777:

```sh
findmnt -T /tmp -o TARGET,SOURCE,FSTYPE,OPTIONS
stat -c '%U:%G %a' /tmp
df -h /tmp; df -i /tmp
free -h; cat /proc/pressure/memory
```

Check the OpenChamber mount namespace after startup with `nsenter -t MAINPID
-m -- findmnt -T /tmp`, and separately `/var/tmp`. Verify both filesystems,
private directory separation, the launcher environment (only temp variable
names), authenticated backend, proxy, domain and relay. Run representative
small tests and compare `memory.stat` shmem and disk growth. Keep native
updates paused if health or isolation fails. Resume only after acceptance.

Review the distro tmpfiles retention (`systemd-tmpfiles --cat-config` and the
cleanup timer). Do not install an aggressive age-based deletion rule for
active or explicitly retained work. Require task-owned cleanup and periodic
operator review; monitor root filesystem capacity and inodes. If rollback is
needed, save needed scratch files, remove only the new reviewed drop-in,
reload systemd and reboot in a maintenance window; do not live-unmount.
Existing disk-backed scratch files are not automatically deleted by rollback.

## Host network readiness override

On this home-server layout, AdGuard owns DNS, `systemd-resolved` is disabled,
and the Netplan-generated networkd wait-online command's DNS requirement can
fail despite a routable interface and working host DNS. The operator verified
the existing IPv4-only wait command on `eno1` before installing the drop-in at
`/etc/systemd/system/systemd-networkd-wait-online.service.d/90-qacey-ipv4.conf`.
The reviewed template is kept in
`infrastructure/deploy/systemd-networkd-wait-online.service.d/90-qacey-ipv4.conf`.
This is host-specific operator configuration, not a general override to deploy
on other hosts or Oracle. Do not disable network-online.target or change DNS to
work around the readiness failure. Verify the actual interface and DNS ownership
on the target before applying. The existing drop-in requires no reapplication;
verify zero failed units and DNS after a future planned boot.
