# Kiro development VM

The Mac runs its own Crew for design and research. A second Crew runs development jobs on the home server inside `kiro-dev`, an Ubuntu 24.04 LTS KVM guest with 16 GiB of RAM, two vCPUs and a 64 GiB virtual disk. Its dashboard listens on guest loopback. The Mac connects through Kiro's outbound relay or the optional SSH route through the home server. The operator manages sign-in, repository access and any future AWS roles.

## Prepare the host

Use the operator's administrative terminal on the physical home server. Confirm hardware virtualization, available memory during normal production load, and the mounted SSD. The setup reserves a separate directory on that disk. Keep the normal Qacey deployment and its existing backup trees separate.

```sh
ls -l /dev/kvm
free -h
findmnt --mountpoint /mnt/ssd
df -h /mnt/ssd
sudo apt-get install qemu-system-x86 qemu-utils libvirt-daemon-system libvirt-clients cloud-image-utils libxml2-utils nftables iptables ebtables dnsmasq-base ubuntu-keyring
```

Preview from the development clone with `python3 -I scripts/setup/kiro-vm.py`. For enrollment, use a reviewed revision in a **root-owned checkout** with root-controlled ancestors. Run the remaining host commands in the operator's root shell from that checkout. The ordinary platform deployment does not enroll this VM. For example, after merge, use an independent checkout under `/root`. Substitute the exact reviewed merge SHA, verify it against the upstream PR, and use the same checkout for subsequent commands:

```sh
git clone https://github.com/buhagee/agentic-homelab.git /root/qacey-kiro-source
cd /root/qacey-kiro-source
git switch --detach REVIEWED_MERGE_SHA
git rev-parse HEAD
```

```sh
python3 -I scripts/setup/kiro-vm.py prepare
```

Preparation checks for at least 67 GiB of available SSD space, verifies Canonical's signed image manifest with the Ubuntu cloud-image keyring, converts the verified image to a standalone disk, and creates a NoCloud seed. A newly generated, VM-specific management private key stays under `/mnt/ssd/kiro-vm/admin/`, accessible only to host root. The seed contains its public key. Repeating preparation refuses to overwrite an existing guest disk.

### Restore private Kiro Desktop SSH access

Before preparing a new guest, save the Mac's Ed25519 **public** key on the home server outside the checkout. From the host operator's administrative terminal, install a copy of the Mac's `.pub` file, then use the `--desktop-key` option on the `prepare` step above:

```sh
install -d -m 0700 /etc/qacey-kiro-site
install -o root -g root -m 0600 /path/to/mac-kiro.pub /etc/qacey-kiro-site/desktop.pub
python3 -I scripts/setup/kiro-vm.py prepare --desktop-key /etc/qacey-kiro-site/desktop.pub
```

Keep that host-local public key with the site's rebuild inputs. The seed uses it only for the dedicated `kiro-desktop` login. That account accepts the key from the hypervisor's bridge address and forwards only to `127.0.0.1:5476` inside the guest. Its forced command allows Kiro version and dashboard token requests. A local socket gives the token helper access to the running gateway's mount namespace, where it runs Kiro as `kiro-agent`. The SSH login has no shell or sudo access. Omit `--desktop-key` for a guest with only the existing operator SSH login. The setup requires no changes to the guest firewall or public ingress.

After boot, pin the replacement guest's SSH host key from the trusted host terminal using the management procedure below. Obtain its Ed25519 public host key over the pinned management connection:

```sh
ssh -F /mnt/ssd/kiro-vm/admin/ssh_config kiro-dev cat /etc/ssh/ssh_host_ed25519_key.pub
```

On the Mac, use the existing home server SSH alias as the jump host. The jump host and guest each choose their own SSH identity. If either needs a non-default key, set `IdentityFile` and `IdentitiesOnly yes` in that host's entry. Test the jump host first with `ssh -o BatchMode=yes -T home-server true`. Load a passphrase-protected key into the Mac's SSH agent before opening Kiro Desktop.

```sshconfig
Host kiro-dev
    HostName 192.168.231.2
    User kiro-desktop
    ProxyJump home-server
    BatchMode yes
    HostKeyAlias kiro-dev-qacey
    HostKeyAlgorithms ssh-ed25519
    StrictHostKeyChecking yes
```

Store the verified public host key under `kiro-dev-qacey` in the Mac's `~/.ssh/known_hosts`. After a guest rebuild, replace the old entry only after verifying the new key. Confirm the connection with `ssh -T kiro-dev /etc/qacey-kiro/current/bin/kirocrew --version`. In Kiro Desktop, add an SSH Remote Crew using alias `kiro-dev`, remote port `5476`, and remote Kiro path `/etc/qacey-kiro/current/bin/kirocrew`. Away from home, the Mac needs a private route to the SSH jump host, such as an existing VPN.

## Enroll networking and boot

The guest uses `192.168.231.2/30` on `kirobr0`. Check for conflicts with the host's LAN, VPN and other virtual networks. The bridge gives only the hypervisor a direct SSH management path. Identity Center, Kiro inference and relay, Git over HTTPS and package downloads use outbound Internet access. Public DNS and NTP support the guest. The guest firewall policy runs on the hypervisor, outside the guest's control.

Create a root-owned file listing **any externally routed IPv4 addresses or prefixes for the lab's public management endpoints**, including the home router's public address and the Oracle edge address where applicable. Use one address or CIDR per line. The operator owns this inventory and updates it when addresses change. A reviewed comment-only file is suitable if there are no such endpoints. The guard already blocks private ranges, host-local delivery and destination-NAT forwarding.

```sh
install -d -m 0700 /etc/qacey-kiro-site
editor /etc/qacey-kiro-site/blocked-cidrs
python3 -I scripts/setup/kiro-vm.py enroll --blocked-cidrs /etc/qacey-kiro-site/blocked-cidrs
virsh --connect qemu:///system list --name
```

Libvirt discovers QEMU hooks when its daemon starts. On this first enrollment with **no running guests**, reload hook discovery by restarting whichever QEMU daemon is active. If the listing contains another guest, schedule this daemon operation with its owner first. Socket activation loads the hook on the next start when the daemon is already inactive. [Libvirt hook execution](https://libvirt.org/hooks.html#script-execution)

```sh
for unit in virtqemud.service libvirtd.service; do
    if systemctl is-active --quiet "$unit"; then systemctl restart "$unit"; fi
done
systemctl enable --now qacey-kiro-vm.service
virsh --connect qemu:///system domstate kiro-dev
```

The boot unit applies the guest's firewall rules before starting the network and VM. Leave libvirt's separate autostart flags disabled for both. The installer records libvirt definitions under the root-only management directory and verifies them on a retry. If a definition was edited or an installation stopped between definition and recording, inspect the persistent XML and disk before recovery. Preserve the existing VM and identities. Use `journalctl -u qacey-kiro-vm.service` for boot failures. On a previously enrolled host, retain the older filter-table backstops when adding the security-table rules and review existing definition receipts before replacing a persisted filter. Shut down the guest before a host-wide firewall flush or replacement. Bring it back through the boot unit after the host networking and firewall are ready.

To update the list of public management addresses, edit the site file, validate the candidate, and install and apply it atomically to the kernel:

```sh
python3 -I /etc/libvirt/qacey-kiro-vm/guard.py --check --blocked-cidrs /etc/qacey-kiro-site/blocked-cidrs
install -o root -g root -m 0600 /etc/qacey-kiro-site/blocked-cidrs /etc/libvirt/qacey-kiro-vm/blocked-public-v4
python3 -I /etc/libvirt/qacey-kiro-vm/guard.py --apply
```

## Guest management and Codex access

Once cloud-init has printed the guest's ED25519 host key and SSH is listening, pin it from the trusted host terminal. The helper compares the private-network SSH key with the key recorded on the local libvirt serial console. It refuses conflicting identities and leaves a prior matching pin intact.

```sh
python3 -I scripts/setup/pin-kiro-host.py
ssh -F /mnt/ssd/kiro-vm/admin/ssh_config kiro-dev
```

The login account is `kiro-admin` inside the VM. Complete setup and authenticate as the same user that owns the Crew process. Run these commands in the guest:

```sh
sudo cloud-init status --wait --long
sudo systemctl status kirocrew.service
sudo -iu kiro-agent
/etc/qacey-kiro/current/bin/kirocrew kas login --provider idc --start-url 'https://YOUR-ORGANIZATION.awsapps.com/start' --region YOUR_IDENTITY_CENTER_REGION
/etc/qacey-kiro/current/bin/kirocrew remote-control status
```

Replace the example start URL and region with your own organization settings. Create independent clones under `~/projects`; read each repository's guidance and use one writer per worktree. Configure any publishing identity separately. The guest ships without AWS platform permissions, administrative group membership for `kiro-agent`, host shares or forwarded credentials.

**Codex recovery.** The host's existing native sudo grant lets Codex request an approved command to work as the guest's `kiro-agent`. After the host key is pinned, the command below uses the root-held recovery key. It opens a shell with the Kiro user's access to its projects, Crew state and credentials. Request fresh native approval for each use; keep the session under the development identity and the private key on the host. Kiro has no reciprocal login to Codex.

```sh
/usr/bin/sudo -n -- /usr/bin/ssh -F /mnt/ssd/kiro-vm/admin/ssh_config -tt kiro-dev sudo -iu kiro-agent
```

## Scheduled maintenance

The guest uses Ubuntu’s daily APT timers for security patches. Guest APT automatic reboot is disabled. The guest's `needrestart` policy leaves the Crew gateway running until maintenance can check its work. The host’s existing health monitor reports failed or stale package updates, failed Crew upgrades, and maintenance overdue for 24 hours using its existing incident queue.

After the first SSH host key is pinned, enroll the release publisher from the reviewed host checkout:

```sh
bash infrastructure/kiro-vm/maintenance/install-publisher.sh
bash infrastructure/kiro-vm/maintenance/install-reboot.sh --apply
install -o root -g root -m 0644 /dev/null /etc/libvirt/qacey-kiro-vm/monitor-enabled
```

To update an already enrolled host coordinator, use a clean root-owned checkout at the new reviewed merge. Preview `python3 -I infrastructure/kiro-vm/maintenance/upgrade-reboot.py --previous PREVIOUS_MERGE_SHA`, then repeat with `--apply`. This verifies the previously installed bytes, serializes against the active coordinator, and preserves existing timer and deferral state. Update the corresponding guest helper from the same revision before enabling its new power operations.

Renovate proposes a Crew version in `infrastructure/kiro-vm/release.json`. CI verifies the installer and the signed release artifacts. Every 15 minutes the host publisher checks that the last successfully deployed revision is protected `main` before sending the manifest to the running guest. The guest stages the new runtime, checks Crew's admission gate, switches releases when idle, and verifies readiness. Use the guest's `/usr/local/sbin/qacey-kiro-update --check` for a non-disruptive verification of the installed release. A failed trial rolls back. The updater preserves a deliberately stopped gateway. The publishing timer honors the platform deployment hold.

Host and guest reboot requests share the 02:00 Australia/Sydney window. The coordinator checks package activity, guest sessions, detached jobs, and Crew work before an automatic reboot. For a requested guest power operation, the private SSH command hands off to a guest system service and disconnects. This lets logind check shutdown inhibitors and interactive logins after the maintenance connection itself has gone. The host verifies a changed guest boot ID after a guest-only reboot, or a powered-off VM before requesting a host reboot. It retries deferred work during that window. The read-only host check is `python3 -I /usr/local/lib/qacey-kiro-maintenance/reboot-coordinator.py --check`. A busy or unknown result defers maintenance. For a deliberately scheduled guest-only reboot, run the same coordinator with `--guest-reboot-only`. It requires a guest reboot request, uses the idle gate and native inhibitors, and verifies the new boot ID. Independent critical jobs on the hypervisor should hold a systemd shutdown inhibitor. Inspect timers and the last maintenance runs from the relevant machine:

```sh
# Host
systemctl list-timers qacey-maintenance-reboot.timer qacey-kiro-publish.timer
# Guest
systemctl list-timers apt-daily.timer apt-daily-upgrade.timer qacey-kiro-update.timer
systemctl status kirocrew.service
journalctl -u qacey-kiro-update.service -n 20 --no-pager
```

## Verify operation

- Install the regular stable Kiro Crew desktop app on the Mac. Sign in separately through the same organizational Kiro profile and choose the VM under **Remote Crews**. Verify the organization allows relay access. The VM bootstrap uses the reviewed Crew version in the release manifest. [Kiro relay hosting and eligibility](https://github.com/kirodotdev/KiroCrew/blob/v0.14.3/src/kiro_crew/docs/remote-crew.md#hosting-this-crew-on-the-relay)
- From the guest, confirm an HTTPS repository read succeeds. Test a known listening lab service from both the host and guest; the host should reach it and the guest should time out. Verify the host can reach only the intended guest management service and that `127.0.0.1:5476/api/ready` responds inside the guest. Confirm that `kiro-agent` has no sudo, Docker, or libvirt membership.
- Start a harmless checkpointed task from the VM's Crew on a phone hotspot. Put the Mac to sleep, reconnect, and review the task output. In an idle maintenance window test guest reboot and recovery of a disposable checkpointed task. Monitor host available RAM, swap activity and service responsiveness during the first overnight build.
- For maintenance, confirm active jobs are finished, then use `systemctl stop qacey-kiro-vm.service` to shut down the guest cleanly. Use `systemctl start qacey-kiro-vm.service` to bring it back or `systemctl disable --now qacey-kiro-vm.service` to keep it off across host reboots. Keep the disk and recovery identity for a later restart. Test changes to the bootstrap installer against its reviewed checksum. The runtime version and bootstrap installer version can advance independently.
- Back up Crew's application snapshot and the project working files to encrypted, operator-controlled storage. The existing platform rsync and offsite size budget do not cover the guest disk. Use `kirocrew snapshot` as the Crew user, preserve unpushed work, and test restoration with the gateway stopped in a disconnected disposable guest. Keep backup credentials outside the development account. [Crew snapshot and restore](https://kiro.dev/docs/crew/features/snapshot/)
