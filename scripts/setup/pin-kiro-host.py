#!/usr/bin/env python3
"""Pin the enrolled guest's ED25519 host key using its local first-boot serial log."""
import base64
import hashlib
import hmac
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

HOST = "192.168.231.2"
SERIAL = Path("/var/log/libvirt/qemu/kiro-dev-serial.log")
ADMIN = Path("/mnt/ssd/kiro-vm/admin")
MARKER = re.compile(r"-----(BEGIN|END) SSH HOST KEY (FINGERPRINTS|KEYS)-----\s*$")


def fingerprint(encoded):
    blob = base64.b64decode(encoded, validate=True)
    if len(blob) != 51 or blob[:19] != b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20":
        raise ValueError("Invalid ED25519 SSH public key.")
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def serial_fingerprint(lines):
    block = None
    confirmed = set()
    for line in lines:
        mark = MARKER.search(line)
        if mark:
            action, kind = mark.groups()
            if action == "BEGIN":
                if block:
                    raise ValueError("Incomplete SSH host-key block in serial output.")
                block = kind
            elif block != kind:
                raise ValueError("Unexpected SSH host-key block ending in serial output.")
            else:
                block = None
        elif block == "FINGERPRINTS" and line.rstrip().endswith("(ED25519)"):
            match = re.search(r"\b256\s+(SHA256:[A-Za-z0-9+/]{43})\s+.*\(ED25519\)\s*$", line)
            if not match:
                raise ValueError("Malformed ED25519 fingerprint in serial output.")
            confirmed.add(match[1])
        elif block == "KEYS":
            match = re.search(r"(?:^|\s)ssh-ed25519\s+(\S+)", line)
            if match:
                confirmed.add(fingerprint(match[1]))
    if block or len(confirmed) != 1:
        raise ValueError("Expected complete serial blocks with one consistent ED25519 host identity.")
    return confirmed.pop()


def scan():
    return subprocess.run(["/usr/bin/ssh-keyscan", "-4", "-T", "5", "-t", "ed25519", HOST],
                          check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, text=True, timeout=10).stdout


def matches_host(name):
    if name == HOST:
        return True
    if name.startswith("|1|"):
        parts = name.split("|")
        if len(parts) == 4:
            key, digest = (base64.b64decode(part, validate=True) for part in parts[2:])
            return hmac.compare_digest(hmac.digest(key, HOST.encode(), "sha1"), digest)
    return False


def verify_keys(lines, expected):
    encoded = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split()
        if (len(parts) < 3 or parts[1] != "ssh-ed25519" or not matches_host(parts[0])
                or fingerprint(parts[2]) != expected):
            raise ValueError("ED25519 host identity mismatch. No key was changed.")
        encoded = parts[2]
    if encoded is None:
        raise ValueError("The host-key scan or existing pins contained no matching key.")
    return encoded


def pin(admin, expected, scanned):
    encoded = verify_keys(scanned.splitlines(), expected)
    dest = admin / "known_hosts"
    with tempfile.NamedTemporaryFile(mode="w", dir=admin, prefix=".kiro-pin-") as temporary:
        temporary.write(f"{HOST} ssh-ed25519 {encoded}\n")
        temporary.flush()
        os.fsync(temporary.fileno())
        try:
            os.link(temporary.name, dest)
        except FileExistsError:
            fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd) as existing:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                    raise ValueError("Existing known_hosts has unsafe ownership, type or permissions.")
                verify_keys(existing, expected)


def main():
    if os.geteuid() != 0:
        raise ValueError("Run in the operator's administrative terminal.")
    for directory in (ADMIN, *ADMIN.parents):
        mode = directory.lstat()
        if (not stat.S_ISDIR(mode.st_mode) or mode.st_uid != 0
                or mode.st_mode & (0o077 if directory == ADMIN else 0o022)):
            raise ValueError(f"Unexpected management directory ownership or permissions: {directory}")
    fd = os.open(SERIAL, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8", errors="replace") as serial:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected the libvirt guest's regular local serial log.")
        identity = serial_fingerprint(serial)
    pin(ADMIN, identity, scan())
    print(f"Verified and pinned {HOST} ED25519 {identity}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from error
