import base64
import hashlib
import hmac
import importlib.util
from pathlib import Path
import stat
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "pin-kiro-host.py"
spec = importlib.util.spec_from_file_location("pin_kiro", SCRIPT)
pin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pin)


def key(byte):
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes([byte]) * 32
    encoded = base64.b64encode(blob).decode()
    identity = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return encoded, identity


def block(kind, content):
    return [f"cloud-init[1]: -----BEGIN SSH HOST KEY {kind}-----\r\n", content,
            f"cloud-init[1]: -----END SSH HOST KEY {kind}-----\r\n"]


class HostPinTests(unittest.TestCase):
    def test_trusted_sections_only_and_key_blocks(self):
        a, fp = key(1)
        _, other = key(2)
        fingerprints = block("FINGERPRINTS", f"cloud-init[1]: 256 {fp} root@kiro-dev (ED25519)")
        pubkeys = block("KEYS", f"ssh-ed25519 {a} root@kiro-dev")
        auth = f"qacey: 256 {other} authorized-key (ED25519)"
        self.assertEqual(pin.serial_fingerprint([auth] + pubkeys), fp)
        self.assertEqual(pin.serial_fingerprint([auth] + fingerprints), fp)
        self.assertEqual(pin.serial_fingerprint(fingerprints + pubkeys + fingerprints), fp)
        with self.assertRaises(ValueError):
            pin.serial_fingerprint([auth])

    def test_conflicting_history_truncated_and_malformed_blocks(self):
        a, _ = key(1)
        b, _ = key(2)
        complete = block("KEYS", f"ssh-ed25519 {a}")
        for bad in (complete + block("KEYS", f"ssh-ed25519 {b}"),
                    complete + block("KEYS", f"ssh-ed25519 {b}")[:-1],
                    block("KEYS", "ssh-ed25519 YQ=="),
                    block("FINGERPRINTS", "256 SHA256:short (ED25519)")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pin.serial_fingerprint(bad)

    def test_scan_mismatch_no_pin_and_success_is_atomic_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            a, fp = key(1)
            b, _ = key(2)
            for scanned in ("", f"{pin.HOST} ssh-ed25519 {b}", f"other-host ssh-ed25519 {a}"):
                with self.assertRaises(ValueError):
                    pin.pin(root, fp, scanned)
                self.assertEqual(list(root.iterdir()), [])
            scanned = f"{pin.HOST} ssh-ed25519 {a}"
            pin.pin(root, fp, scanned)
            known = root / "known_hosts"
            inode = known.stat().st_ino
            self.assertEqual(known.read_text(), scanned + "\n")
            self.assertEqual(stat.S_IMODE(known.stat().st_mode), 0o600)
            pin.pin(root, fp, scanned)
            self.assertEqual(known.stat().st_ino, inode)
            known.write_text(f"{pin.HOST} ssh-ed25519 {b}\n")
            with self.assertRaises(ValueError):
                pin.pin(root, fp, scanned)
            self.assertIn(b, known.read_text())

    def test_existing_hashed_openssh_pin_and_symlink(self):
        a, fp = key(1)
        salt = bytes(range(20))
        hashed = "|1|" + base64.b64encode(salt).decode() + "|" + base64.b64encode(
            hmac.digest(salt, pin.HOST.encode(), "sha1")).decode()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            known = root / "known_hosts"
            old = f"{hashed} ssh-ed25519 {a}\n"
            known.write_text(old)
            scanned = f"{pin.HOST} ssh-ed25519 {a}"
            pin.pin(root, fp, scanned)
            self.assertEqual(known.read_text(), old)
            known.rename(root / "original")
            known.symlink_to(root / "original")
            with self.assertRaises(OSError):
                pin.pin(root, fp, scanned)
            self.assertEqual((root / "original").read_text(), old)


if __name__ == "__main__":
    unittest.main()
