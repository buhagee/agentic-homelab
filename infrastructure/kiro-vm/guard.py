"""Install the Kiro bridge rules atomically and bring up its enrolled guest."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

CONFIG = Path("/etc/libvirt/qacey-kiro-vm")
NFT = "/usr/sbin/nft"
TABLE = "qacey_kiro_vm"
OWNER = "Qacey private Kiro VM guard"
NETWORK = "kiro-dev-net"
NETWORK_UUID = "daed5af7-0fa3-4ce8-aa6d-152d32223b79"
DOMAIN = "kiro-dev"
DOMAIN_UUID = "db723851-602a-4c21-8d50-93b8844be5f6"


def ruleset(template, site):
    """Treat even operator-supplied addresses as data, never as nft commands."""
    networks = []
    for number, raw in enumerate(site.splitlines(), 1):
        value = raw.partition("#")[0].strip()
        if not value:
            continue
        try:
            networks.append(ipaddress.IPv4Network(value))
        except ValueError as exc:
            raise ValueError(f"Invalid IPv4 CIDR on line {number}") from exc
    if networks:
        addresses = ", ".join(str(net) for net in ipaddress.collapse_addresses(networks))
        return template + f"\nadd element inet {TABLE} blocked4 {{ {addresses} }}\n"
    return template


def install_compat_rules():
    # A native nft ACCEPT cannot override an iptables base-chain DROP. A fresh
    # mark from THIS packet's successful guard check is required on every path.
    marked = ("-m", "mark", "--mark", "0x4b49524f", "-m", "comment", "--comment", "qacey-kiro-vm")
    rules = [
        ("INPUT", "-i", "kirobr0", "-p", "udp", "--sport", "68", "--dport", "67"),
        ("INPUT", "-i", "kirobr0", "-s", "192.168.231.2", "-d", "192.168.231.1",
         "-p", "tcp", "--sport", "22", "-m", "conntrack", "--ctstate", "ESTABLISHED", "--ctdir", "REPLY"),
        ("FORWARD", "-i", "kirobr0", "-s", "192.168.231.2",
         "-m", "conntrack", "--ctdir", "ORIGINAL"),
        ("FORWARD", "-o", "kirobr0", "-d", "192.168.231.2",
         "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "--ctdir", "REPLY"),
    ]
    entries = [("filter", chain, [*match, *marked, "-j", "ACCEPT"]) for chain, *match in rules]
    # libvirt or another network manager can insert ACCEPT above any rule in
    # filter. The security table is a later hook, after both filter and the
    # native nft mark decision at -10. Preserve older filter backstops in place.
    for chain, side in (("INPUT", "-i"), ("FORWARD", "-i"), ("FORWARD", "-o")):
        entries.append(("security", chain, [side, "kirobr0", "-m", "mark", "!", "--mark", "0x4b49524f",
                                "-m", "comment", "--comment", "qacey-kiro-vm", "-j", "DROP"]))
    for table, chain, args in entries:
        command = ["/usr/sbin/iptables", "-w", "5", "-t", table]
        exists = subprocess.run([*command, "-C", chain, *args], capture_output=True)
        if exists.returncode:
            subprocess.run([*command, "-I", chain, "1", *args], check=True)


def apply(template, site, check):
    rules = ruleset(template.read_text(), site.read_text())
    listing = subprocess.check_output([NFT, "-j", "list", "tables"], text=True)
    tables = [entry.get("table", {}) for entry in json.loads(listing)["nftables"]]
    if any(table.get("family") == "inet" and table.get("name") == TABLE for table in tables):
        listing = subprocess.check_output([NFT, "-j", "list", "table", "inet", TABLE], text=True)
        owned = any(entry.get("table", {}).get("comment") == OWNER
                    for entry in json.loads(listing)["nftables"])
        if not owned:
            raise ValueError("An unrelated nft table already owns the Kiro table name")
    flags = ["--check"] if check else []
    subprocess.run([NFT, *flags, "-f", "-"], input=rules, text=True, check=True)
    if not check:
        install_compat_rules()


def virsh(*args):
    return subprocess.check_output(["/usr/bin/virsh", "-c", "qemu:///system", *args],
                                   env={**os.environ, "LC_ALL": "C"}, text=True).strip()


def info(command, name, uuid):
    values = {}
    for line in virsh(command, name).splitlines():
        key, _, value = line.partition(":")
        values[key.strip()] = value.strip()
    if values.get("UUID") != uuid:
        raise ValueError(f"Unexpected UUID for {name}")
    if values.get("Autostart") not in ("no", "disable"):
        raise ValueError(f"Disable native libvirt autostart for {name} before boot enrollment")
    return values


def check_interface(xml):
    domain = ET.fromstring(xml)
    interfaces = domain.findall("./devices/interface")
    if domain.findtext("uuid") != DOMAIN_UUID or len(interfaces) != 1:
        raise ValueError("Expected the enrolled Kiro UUID and exactly one interface")
    nic = interfaces[0]
    source = nic.find("source")
    mac = nic.find("mac")
    filt = nic.find("filterref")
    if (nic.get("type") != "network" or source is None or source.get("network") != NETWORK
            or mac is None or mac.get("address") != "52:54:00:4b:49:01" or filt is None
            or filt.get("filter") != "kiro-dev-egress"
            or [p.attrib for p in filt.findall("parameter")] != [{"name": "IP", "value": "192.168.231.2"}]):
        raise ValueError("Kiro requires its reserved MAC, IP and filtered network")


def boot():
    network = info("net-info", NETWORK, NETWORK_UUID)
    domain = info("dominfo", DOMAIN, DOMAIN_UUID)
    if domain.get("Managed save") != "no":
        raise ValueError("Resolve the Kiro managed-save checkpoint before cold boot")
    check_interface(virsh("dumpxml", "--inactive", DOMAIN))
    if domain.get("State") not in ("running", "shut off"):
        raise ValueError("Kiro guest must be running or shut off for boot enrollment")
    if domain["State"] == "running":
        check_interface(virsh("dumpxml", DOMAIN))
    if network.get("Active") == "no":
        virsh("net-start", NETWORK)
    elif network.get("Active") != "yes":
        raise ValueError("Unrecognized Kiro network state")
    if domain["State"] == "shut off":
        virsh("start", DOMAIN)


def shutdown():
    # Shut down before libvirt-guests snapshots running domains at host shutdown.
    if virsh("domuuid", DOMAIN) != DOMAIN_UUID:
        raise ValueError("Unexpected domain UUID during Kiro shutdown")
    if virsh("domstate", DOMAIN) == "shut off":
        return
    virsh("shutdown", DOMAIN_UUID)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if virsh("domstate", DOMAIN_UUID) == "shut off":
            return
        time.sleep(2)
    raise ValueError("Kiro guest did not shut down in 120 seconds")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--apply", action="store_true")
    action.add_argument("--boot", action="store_true")
    action.add_argument("--shutdown", action="store_true")
    action.add_argument("--prepare", action="store_true")
    parser.add_argument("--template", type=Path, default=CONFIG / "guard.nft")
    parser.add_argument("--blocked-cidrs", type=Path, default=CONFIG / "blocked-public-v4")
    args = parser.parse_args()
    if args.shutdown:
        shutdown()
        return
    if args.prepare:
        check_interface(sys.stdin.read())
    apply(args.template, args.blocked_cidrs, check=args.check)
    if args.boot:
        boot()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, ET.ParseError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc))
