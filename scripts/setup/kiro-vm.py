#!/usr/bin/env python3
"""Prepare and enroll the opt-in Kiro guest from a reviewed, root-owned checkout."""
import argparse
import base64
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import xml.etree.ElementTree as ET

ASSETS = Path(__file__).resolve().parents[2] / "infrastructure/kiro-vm"
SSD = Path("/mnt/ssd")
VM = SSD / "kiro-vm"
GIB = 1024**3
SUBNET = ipaddress.ip_network("192.168.231.0/30")
IMAGE = "ubuntu-24.04-server-cloudimg-amd64.img"
RELEASE = "https://cloud-images.ubuntu.com/releases/noble/release/"
KEYRING = "/usr/share/keyrings/ubuntu-cloudimage-keyring.gpg"
VIRSH = ("virsh", "--connect", "qemu:///system")


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def output(*args):
    return run(*args, stdout=subprocess.PIPE).stdout


def trusted_path(path, kind, owner=0, private=False):
    attrs = path.lstat()
    if not kind(attrs.st_mode) or attrs.st_uid != owner or attrs.st_mode & (0o077 if private else 0o022):
        raise ValueError(f"Unexpected ownership, type or permissions: {path}")


def check_host():
    if os.geteuid() != 0:
        raise ValueError("Run this step in the operator's administrative terminal.")
    if not Path("/dev/kvm").is_char_device():
        raise ValueError("KVM unavailable on this host.")
    if not SSD.is_mount() or SSD.is_symlink():
        raise ValueError(f"Missing dedicated SSD mount at {SSD}")
    for path in (SSD, *SSD.parents, ASSETS, *ASSETS.parents):
        trusted_path(path, stat.S_ISDIR)
    for name in ("domain.xml", "network.xml", "filter.xml", "user-data", "ssh_config",
                 "install-guard.sh", "guard.py", "guard.nft", "qemu-hook", "qacey-kiro-vm.service"):
        trusted_path(ASSETS / name, stat.S_ISREG)
    trusted_path(ASSETS / "guest-files.txt", stat.S_ISREG)
    for source, _ in guest_files():
        trusted_path(source, stat.S_ISREG)
        for directory in source.relative_to(ASSETS).parents:
            trusted_path(ASSETS / directory, stat.S_ISDIR)


def image_digest(manifest):
    matches = [line.split()[0] for line in manifest.splitlines()
               if re.fullmatch(r"[a-fA-F0-9]{64}\s+\*?" + re.escape(IMAGE), line)]
    if len(matches) != 1:
        raise ValueError("Signed manifest must identify exactly one Ubuntu guest image.")
    return matches[0].lower()


def verified_image(work):
    for name in ("SHA256SUMS", "SHA256SUMS.gpg"):
        run("curl", "--proto", "=https", "--fail", "--location", "--retry", "3",
            "--output", work / name, RELEASE + name)
    run("gpgv", "--keyring", KEYRING, work / "SHA256SUMS.gpg", work / "SHA256SUMS")
    expected = image_digest((work / "SHA256SUMS").read_text())
    image = work / IMAGE
    run("curl", "--proto", "=https", "--fail", "--location", "--retry", "3",
        "--output", image, RELEASE + IMAGE)
    with image.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("Downloaded Ubuntu image does not match the signed manifest.")
    return image


def guest_files():
    # Ship only paths explicitly enrolled in the baseline, even in a checkout
    # containing Python caches or editor files.
    yield ASSETS / "release.json", Path("/etc/qacey-kiro/release.json")
    for entry in (ASSETS / "guest-files.txt").read_text().splitlines():
        target = Path(entry)
        if not target.is_absolute() or ".." in target.parts or str(target) != entry:
            raise ValueError(f"Invalid guest file path: {entry}")
        yield ASSETS / "guest-root" / target.relative_to("/"), target


def render_seed(template, key):
    if template.count("write_files:\n") != 1 or template.count("__OPERATOR_SSH_KEY__") != 1:
        raise ValueError("Ambiguous cloud-init seed template.")
    entries = []
    for source, target in guest_files():
        mode = "0755" if source.stat().st_mode & stat.S_IXUSR else "0644"
        content = base64.b64encode(source.read_bytes()).decode("ascii")
        entries.append(f"  - path: {target}\n    owner: root:root\n    permissions: '{mode}'\n"
                       f"    encoding: b64\n    content: {content}\n")
    return template.replace("write_files:\n", "write_files:\n" + "".join(entries)).replace("__OPERATOR_SSH_KEY__", key)


def prepare():
    if VM.exists() or VM.is_symlink():
        raise ValueError(f"Storage already exists at {VM}; inspect it before proceeding.")
    if shutil.disk_usage(SSD).free < 67 * GIB:
        raise ValueError("Need 67 GiB available on the SSD for the disk and image preparation.")
    qemu = pwd.getpwnam("libvirt-qemu")
    template = (ASSETS / "user-data").read_text()
    if template.count("__OPERATOR_SSH_KEY__") != 1:
        raise ValueError("Guest seed is missing its single operator key slot.")
    with tempfile.TemporaryDirectory(prefix=".kiro-prepare-", dir=SSD) as staging:
        work = Path(staging)
        image = verified_image(work)
        ready = work / "ready"
        ready.mkdir()
        admin = ready / "admin"
        admin.mkdir(mode=0o700)
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "kiro-dev recovery",
            "-f", admin / "id_ed25519")
        (admin / "ssh_config").write_text((ASSETS / "ssh_config").read_text())
        key = " ".join((admin / "id_ed25519.pub").read_text().split()[:2])
        (work / "user-data").write_text(render_seed(template, key))
        (work / "meta-data").write_text("instance-id: kiro-dev-v1\nlocal-hostname: kiro-dev\n")
        run("cloud-localds", ready / "seed.iso", work / "user-data", work / "meta-data")
        run("qemu-img", "convert", "-f", "qcow2", "-O", "qcow2", image, ready / "disk.qcow2")
        run("qemu-img", "resize", "-f", "qcow2", ready / "disk.qcow2", "64G")
        # QEMU can traverse and operate its disk. Only host root holds the management key.
        os.chown(ready / "disk.qcow2", qemu.pw_uid, qemu.pw_gid)
        (ready / "disk.qcow2").chmod(0o600)
        (ready / "seed.iso").chmod(0o644)
        ready.chmod(0o711)
        ready.rename(VM)
    print(f"Prepared {VM}. Review the network exclusions before enrollment.")


def check_routes(routes, owned_bridge=None):
    for route in routes:
        prefix = route.get("dst", "default")
        if prefix == "default" or (owned_bridge and route.get("dev") == owned_bridge):
            continue
        if SUBNET.overlaps(ipaddress.IPv4Network(prefix, strict=False)):
            raise ValueError(f"Guest subnet conflicts with host route {prefix} on {route.get('dev')}")


def define_new(file, list_args, dump_cmd, define_cmd):
    path = ASSETS / file
    xml = ET.parse(path).getroot()
    name, uuid = xml.get("name") or xml.findtext("name"), xml.findtext("uuid")
    listing = output(*VIRSH, *list_args)
    receipt = VM / "admin" / (file + ".sha256")
    dump_args = [dump_cmd, name]
    if dump_cmd != "nwfilter-dumpxml":
        dump_args.append("--inactive")

    def fingerprint(dump):
        return hashlib.sha256(path.read_bytes() + b"\0" + dump.encode()).hexdigest()

    if any(name == row.split()[-1] for row in listing.splitlines() if row.split()):
        dump = output(*VIRSH, *dump_args)
        if ET.fromstring(dump).findtext("uuid") != uuid:
            raise ValueError(f"Name already in use by another libvirt resource: {name}")
        trusted_path(receipt, stat.S_ISREG)
        if receipt.read_text() != fingerprint(dump):
            raise ValueError(f"Unrecognized or changed definition for {name}; inspect the persistent XML.")
        return
    if receipt.exists() or receipt.is_symlink():
        raise ValueError(f"Enrolled resource {name} disappeared; inspect before recovering.")
    run(*VIRSH, define_cmd, path, "--validate")
    receipt.write_text(fingerprint(output(*VIRSH, *dump_args)))


def enroll(blocked_cidrs):
    trusted_path(VM, stat.S_ISDIR)
    trusted_path(VM / "admin", stat.S_ISDIR, private=True)
    trusted_path(VM / "admin/id_ed25519", stat.S_ISREG, private=True)
    trusted_path(VM / "admin/ssh_config", stat.S_ISREG)
    trusted_path(VM / "disk.qcow2", stat.S_ISREG, pwd.getpwnam("libvirt-qemu").pw_uid, private=True)
    trusted_path(VM / "seed.iso", stat.S_ISREG)
    if not blocked_cidrs or not blocked_cidrs.is_file():
        raise ValueError("Supply the reviewed list of public management IPs/CIDRs.")
    for directory in blocked_cidrs.absolute().parents:
        trusted_path(directory, stat.S_ISDIR)
    trusted_path(blocked_cidrs, stat.S_ISREG)
    for file, schema in (("domain.xml", "domain"), ("network.xml", "network"), ("filter.xml", "nwfilter")):
        run("virt-xml-validate", ASSETS / file, schema)
    networks = output(*VIRSH, "net-list", "--all", "--name").split()
    owned_bridge = None
    for name in networks:
        xml = ET.fromstring(output(*VIRSH, "net-dumpxml", name))
        if name == "kiro-dev-net" and xml.findtext("uuid") == ET.parse(ASSETS / "network.xml").findtext("uuid"):
            owned_bridge = xml.find("bridge").get("name")
            continue
        for addr in xml.findall("ip"):
            if addr.get("family", "ipv4") == "ipv4" and addr.get("address"):
                other = ipaddress.IPv4Network((addr.get("address"), addr.get("prefix") or addr.get("netmask") or "24"), strict=False)
                if SUBNET.overlaps(other):
                    raise ValueError(f"Guest subnet overlaps libvirt network {name}.")
    check_routes(json.loads(output("ip", "-j", "-4", "route", "show", "table", "all")), owned_bridge)
    if Path("/sys/class/net/kirobr0").exists() and owned_bridge != "kirobr0":
        raise ValueError("Bridge name kirobr0 already in use.")
    run("bash", ASSETS / "install-guard.sh", "--blocked-cidrs", blocked_cidrs.resolve())
    define_new("filter.xml", ["nwfilter-list"], "nwfilter-dumpxml", "nwfilter-define")
    define_new("network.xml", ["net-list", "--all", "--name"], "net-dumpxml", "net-define")
    define_new("domain.xml", ["list", "--all", "--name"], "dumpxml", "define")
    print("Enrolled. Activate explicitly with: systemctl enable --now qacey-kiro-vm.service")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("plan", "render-seed", "prepare", "enroll"), default="plan")
    parser.add_argument("--blocked-cidrs", type=Path)
    args = parser.parse_args()
    if args.action == "render-seed":
        print(render_seed((ASSETS / "user-data").read_text(), "__OPERATOR_SSH_KEY__"), end="")
        return
    if args.action == "plan":
        print(f"kiro-dev: 16 GiB RAM, 2 vCPUs, 64 GiB disk under {VM}, {SUBNET}.")
        print("prepare creates new storage. enroll defines the guest and its guarded network.")
        return
    # Serialize concurrent operators; nothing is written by the default preview.
    check_host()
    required = (("curl", "gpgv", "qemu-img", "ssh-keygen", "cloud-localds")
                if args.action == "prepare" else ("virsh", "virt-xml-validate", "xmllint", "ip",
                                                  "nft", "iptables", "systemctl"))
    missing = [name for name in required if not shutil.which(name)]
    if missing:
        raise ValueError("Install the host prerequisites: " + ", ".join(missing))
    lock = os.open(SSD, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "prepare":
            prepare()
        else:
            enroll(args.blocked_cidrs)
    finally:
        os.close(lock)


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error
