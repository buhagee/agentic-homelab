import importlib.util
import os
import stat
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

SCRIPT = Path(__file__).resolve().parents[1] / "kiro-vm.py"
SPEC = importlib.util.spec_from_file_location("kiro_vm", SCRIPT)
vm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vm)


class KiroVmTests(unittest.TestCase):
    def test_domain_resources_and_isolated_interfaces(self):
        xml = ET.parse(vm.ASSETS / "domain.xml")
        self.assertEqual(xml.findtext("memory"), "16384")
        self.assertEqual(xml.find("memory").get("unit"), "MiB")
        self.assertEqual(xml.findtext("vcpu"), "2")
        nic, = xml.findall("./devices/interface")
        self.assertEqual(nic.find("source").get("network"), "kiro-dev-net")
        self.assertEqual(nic.find("filterref").get("filter"), "kiro-dev-egress")
        self.assertEqual(nic.find("filterref/parameter").get("value"), "192.168.231.2")
        self.assertFalse(xml.findall("./devices/filesystem") + xml.findall("./devices/hostdev"))
        self.assertEqual({el.get("file") for el in xml.findall("./devices/disk/source")},
                         {str(vm.VM / "disk.qcow2"), str(vm.VM / "seed.iso")})
        self.assertEqual(nic.find("mac").get("address"),
                         ET.parse(vm.ASSETS / "network.xml").find(".//dhcp/host").get("mac"))

    def test_conflicting_route_in_any_table_is_rejected(self):
        for addr in ("192.168.0.0/16", "192.168.231.1", "192.168.231.0/30"):
            with self.subTest(addr=addr), self.assertRaisesRegex(ValueError, "conflicts"):
                vm.check_routes([{"dst": addr, "dev": "vpn0", "table": "1234"}])
        vm.check_routes([{"dst": "default"}, {"dst": "192.168.1.0/24"},
                         {"dst": "192.168.231.0/30", "dev": "kirobr0"}], "kirobr0")

    def test_signed_manifest_selects_exactly_one_matching_image(self):
        row = "a" * 64 + " *" + vm.IMAGE
        self.assertEqual(vm.image_digest(row), "a" * 64)
        for bad in ("", row + ".old", row + "\n" + row):
            with self.assertRaises(ValueError):
                vm.image_digest(bad)

    def test_management_inputs_reject_links_and_public_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "key"
            path.touch(mode=0o600)
            vm.trusted_path(path, stat.S_ISREG, os.getuid(), private=True)
            link = Path(tmp) / "symlink"
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                vm.trusted_path(link, stat.S_ISREG, os.getuid())
            path.chmod(0o666)
            with self.assertRaises(ValueError):
                vm.trusted_path(path, stat.S_ISREG, os.getuid())

    def test_failed_image_verification_does_not_publish_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            ssd = Path(tmp)
            with (patch.object(vm, "VM", ssd / "kiro-vm"), patch.object(vm, "SSD", ssd),
                  patch.object(vm.shutil, "disk_usage") as space,
                  patch.object(vm.pwd, "getpwnam"),
                  patch.object(vm, "verified_image", side_effect=ValueError("signature"))):
                space.return_value.free = 70 * vm.GIB
                with self.assertRaisesRegex(ValueError, "signature"):
                    vm.prepare()
                self.assertEqual(list(ssd.iterdir()), [])

    def test_preparation_publishes_a_standalone_disk_and_public_seed(self):
        commands = []

        def fake_run(*args):
            commands.append(args)
            if args[0] == "ssh-keygen":
                key = Path(args[-1])
                key.write_text("private test fixture")
                key.with_suffix(".pub").write_text("ssh-ed25519 AAAA hostname")
            elif args[0] == "cloud-localds":
                seed = Path(args[2]).read_text()
                self.assertIn("ssh-ed25519 AAAA", seed)
                self.assertNotIn("__OPERATOR_SSH_KEY__", seed)
                self.assertNotIn("private test fixture", seed)
                Path(args[1]).touch()
            elif args[:2] == ("qemu-img", "convert"):
                Path(args[-1]).touch()

        with tempfile.TemporaryDirectory() as tmp:
            ssd = Path(tmp)
            target = ssd / "kiro-vm"
            with (patch.object(vm, "VM", target), patch.object(vm, "SSD", ssd),
                  patch.object(vm.shutil, "disk_usage") as space, patch.object(vm.os, "chown"),
                  patch.object(vm.pwd, "getpwnam"), patch.object(vm, "run", side_effect=fake_run),
                  patch.object(vm, "verified_image", return_value=ssd / "mock-image")):
                space.return_value.free = 70 * vm.GIB
                vm.prepare()
            self.assertEqual(list(ssd.iterdir()), [target])
            self.assertTrue((target / "disk.qcow2").is_file())
            self.assertEqual((target / "admin").stat().st_mode & 0o777, 0o700)
            self.assertEqual((target / "disk.qcow2").stat().st_mode & 0o777, 0o600)
            self.assertEqual(commands[-1][-1], "64G")

    def test_prepared_disk_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(vm, "VM", Path(tmp)):
            with self.assertRaisesRegex(ValueError, "already exists"):
                vm.prepare()

    def test_foreign_uuid_is_refused_before_definition(self):
        with (patch.object(vm, "output", side_effect=["kiro-dev\n", "<domain><uuid>foreign</uuid></domain>"]),
              patch.object(vm, "run") as run):
            with self.assertRaisesRegex(ValueError, "Name already in use"):
                vm.define_new("domain.xml", ["list", "--all", "--name"], "dumpxml", "define")
            run.assert_not_called()
