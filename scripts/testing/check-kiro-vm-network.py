#!/usr/bin/env python3
"""Run as root inside a fresh, otherwise empty network namespace.

    sudo unshare --net -- python3 -I scripts/testing/check-kiro-vm-network.py

Creates private guest/router/WAN namespaces. Requires Linux, iproute2, nftables,
iptables and util-linux. No VM, host interface, external DNS or internet access.
"""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time

SCRIPT = Path(__file__).resolve()
GUARD = SCRIPT.parents[2] / "infrastructure/kiro-vm"
IP = "/usr/sbin/ip"
NFT = "/usr/sbin/nft"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def enter(pid):
    return ["/usr/bin/nsenter", f"--net=/proc/{pid}/ns/net"] if pid else []


def server(resolver):
    with ExitStack() as stack:
        sockets = {}
        for kind, port in [("tcp", 22), ("tcp", 80), ("tcp", 443), ("tcp", 53),
                           ("udp", 53), ("udp", 67), ("udp", 123)]:
            sock = stack.enter_context(socket.socket(
                socket.AF_INET, socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM))
            # Reply from the address queried. A wildcard UDP server would
            # otherwise select the first address on the simulated WAN.
            address = "1.1.1.1" if resolver and kind == "udp" and port == 53 else "0.0.0.0"
            sock.bind((address, port))
            if kind == "tcp":
                sock.listen()
            sockets[sock] = kind
        print("ready", flush=True)
        while True:
            for sock in select.select(sockets, [], [])[0]:
                if sockets[sock] == "tcp":
                    client, _ = sock.accept()
                    with client:
                        client.sendall(b"echo")
                else:
                    _, address = sock.recvfrom(128)
                    sock.sendto(b"echo", address)


def probe(kind, address, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM) as sock:
        sock.settimeout(0.5)
        try:
            if port == 67:
                sock.bind(("0.0.0.0", 68))
            sock.connect((address, port))
            if kind == "udp":
                sock.send(b"probe")
            return 0 if sock.recv(4) == b"echo" else 2
        except OSError:
            return 1


def start(stack, *command, **kwargs):
    process = subprocess.Popen(command, **kwargs)
    stack.callback(process.wait, 5)
    stack.callback(process.terminate)
    return process


def new_namespace(stack):
    child = start(stack, "/usr/bin/unshare", "--net", "/usr/bin/sleep", "120")
    for _ in range(100):
        if os.readlink(f"/proc/{child.pid}/ns/net") != os.readlink("/proc/self/ns/net"):
            return child.pid
        time.sleep(0.01)
    raise RuntimeError("Child failed to enter a private namespace")


def connect(pid, local, peer, local_address, peer_address):
    remote = [*enter(pid), IP]
    run(IP, "link", "add", local, "type", "veth", "peer", "name", peer)
    run(IP, "link", "set", peer, "netns", str(pid))
    run(IP, "addr", "add", local_address, "dev", local)
    run(IP, "link", "set", local, "up")
    run(*remote, "addr", "add", peer_address, "dev", peer)
    run(*remote, "link", "set", peer, "up")
    run(*remote, "link", "set", "lo", "up")
    run(*remote, "route", "add", "default", "via", local_address.split("/")[0])


def expect(pid, kind, address, port, allowed):
    command = [*enter(pid), sys.executable, "-I", str(SCRIPT), "--probe", kind, address, str(port)]
    status = subprocess.run(command).returncode
    if status != (0 if allowed else 1):
        raise RuntimeError(f"{kind} {address}:{port} expected allowed={allowed}, got status {status}")
    print(f"{kind} {address}:{port} {'allowed' if allowed else 'denied'}", flush=True)


def check(stack):
    interfaces = json.loads(subprocess.check_output([IP, "-j", "link", "show"]))
    if {link["ifname"] for link in interfaces} != {"lo"}:
        raise SystemExit("Start in an empty, disposable network namespace")
    guest, wan = new_namespace(stack), new_namespace(stack)
    connect(guest, "kirobr0", "ethg", "192.168.231.1/30", "192.168.231.2/30")
    connect(wan, "wan0", "ethw", "81.81.81.254/24", "81.81.81.40/24")
    for address in ("81.81.81.41", "1.1.1.1", "10.9.8.7"):
        run(*enter(wan), IP, "addr", "add", address + "/32", "dev", "lo")
    for address in ("1.1.1.1", "10.9.8.7"):
        run(IP, "route", "add", address + "/32", "via", "81.81.81.40")
    Path("/proc/sys/net/ipv4/ip_forward").write_text("1")
    for pid in (None, guest, wan):
        mode = "--wan-server" if pid == wan else "--server"
        daemon = start(stack, *enter(pid), sys.executable, "-I", str(SCRIPT), mode,
                       stdout=subprocess.PIPE, text=True)
        if daemon.stdout.readline().strip() != "ready":
            raise RuntimeError("Synthetic service did not start")
    for chain in ("INPUT", "FORWARD"):
        run("/usr/sbin/iptables", "-P", chain, "DROP")

    with tempfile.NamedTemporaryFile(mode="w", prefix="kiro-net-test.") as site:
        site.write("81.81.81.41/32\n")
        site.flush()
        for _ in range(2):
            run(sys.executable, "-I", str(GUARD / "guard.py"), "--apply",
                "--template", str(GUARD / "guard.nft"), "--blocked-cidrs", site.name)
    run(NFT, "-f", "-", text=True, input="""table ip test_nat {
        chain pre { type nat hook prerouting priority dstnat;
            ip daddr 81.81.81.200 dnat to 81.81.81.40
        }
    }""")
    expect(guest, "udp", "192.168.231.1", 67, True)
    expect(None, "tcp", "192.168.231.2", 22, True)
    expect(None, "tcp", "192.168.231.2", 443, False)
    for address in ("192.168.231.1", "81.81.81.254", "81.81.81.41", "10.9.8.7", "81.81.81.200"):
        expect(guest, "tcp", address, 443, False)
    expect(guest, "tcp", "192.168.231.1", 22, False)
    expect(guest, "tcp", "81.81.81.40", 80, True)
    expect(guest, "tcp", "81.81.81.40", 443, True)
    expect(guest, "udp", "1.1.1.1", 53, True)
    expect(guest, "tcp", "1.1.1.1", 53, True)
    expect(guest, "udp", "81.81.81.40", 53, False)
    expect(guest, "udp", "81.81.81.40", 123, True)
    expect(wan, "tcp", "192.168.231.2", 22, False)
    # libvirt can insert an ACCEPT ahead of existing filter-table rules.
    # The later security-table backstop must still require a fresh guest mark.
    for chain, direction in (("INPUT", "-i"), ("FORWARD", "-i"), ("FORWARD", "-o")):
        run("/usr/sbin/iptables", "-I", chain, "1", direction, "kirobr0", "-j", "ACCEPT")
    expect(guest, "tcp", "81.81.81.40", 443, True)
    run(NFT, "delete", "table", "inet", "qacey_kiro_vm")
    expect(guest, "tcp", "81.81.81.40", 443, False)
    expect(guest, "tcp", "192.168.231.1", 22, False)
    expect(wan, "tcp", "192.168.231.2", 22, False)


if __name__ == "__main__":
    if os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net"):
        raise SystemExit("Refusing to use the PID 1 network namespace")
    if sys.argv[1:] in (["--server"], ["--wan-server"]):
        server(sys.argv[1] == "--wan-server")
    elif len(sys.argv) == 5 and sys.argv[1] == "--probe":
        raise SystemExit(probe(sys.argv[2], sys.argv[3], int(sys.argv[4])))
    elif len(sys.argv) == 1:
        with ExitStack() as stack:
            check(stack)
    else:
        raise SystemExit(__doc__)
