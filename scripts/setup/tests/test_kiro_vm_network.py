#!/usr/bin/env python3
"""Network definitions, firewall scope and ordering for Kiro's private guest."""

import importlib.util
import ipaddress
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

SOURCES = Path(__file__).resolve().parents[3] / "infrastructure/kiro-vm"
spec = importlib.util.spec_from_file_location("kiro_guard", SOURCES / "guard.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


DOMAIN_XML = f"""<domain><uuid>{guard.DOMAIN_UUID}</uuid><devices>
<interface type="network"><mac address="52:54:00:4b:49:01"/><source network="kiro-dev-net"/>
<filterref filter="kiro-dev-egress"><parameter name="IP" value="192.168.231.2"/></filterref>
</interface></devices></domain>"""


class KiroNetworkTests(unittest.TestCase):
    def test_start_hook_refuses_extra_nic_or_missing_filter(self):
        guard.check_interface(DOMAIN_XML)
        for unsafe in (DOMAIN_XML.replace("</devices>", "<interface type='user'/></devices>"),
                       DOMAIN_XML.replace("kiro-dev-egress", "clean-traffic")):
            with self.assertRaises(ValueError):
                guard.check_interface(unsafe)

    def test_reserved_single_guest_with_public_dns(self):
        net = ET.parse(SOURCES / "network.xml").getroot()
        self.assertEqual(net.findtext("name"), guard.NETWORK)
        self.assertEqual(net.findtext("uuid"), guard.NETWORK_UUID)
        self.assertEqual(net.find("bridge").get("name"), "kirobr0")
        self.assertEqual(net.find("port").get("isolated"), "yes")
        self.assertEqual(net.find("forward").attrib, {"mode": "nat"})
        self.assertEqual(net.find("dns").get("enable"), "no")
        self.assertEqual(net.find("ip").attrib, {"address": "192.168.231.1", "prefix": "30"})
        self.assertIsNone(net.find(".//range"))
        self.assertEqual(net.find(".//dhcp/host").attrib,
                         {"mac": "52:54:00:4b:49:01", "name": guard.DOMAIN, "ip": "192.168.231.2"})
        self.assertEqual(net.find(".//{*}option").get("value"),
                         "dhcp-option=option:dns-server,1.1.1.1,1.0.0.1")

    def test_tap_spoof_checks_and_private_denials_precede_routed_traffic(self):
        filt = ET.parse(SOURCES / "filter.xml").getroot()
        self.assertEqual(filt.get("name"), "kiro-dev-egress")
        rules = sorted(filt.findall("rule"), key=lambda r: int(r.get("priority")))
        self.assertEqual(rules[0].find("mac").attrib, {"match": "no", "srcmacaddr": "$MAC"})
        self.assertEqual(rules[-1].attrib, {"action": "drop", "direction": "inout", "priority": "1000"})
        self.assertIsNotNone(rules[-1].find("mac"))
        # One iptables-layer entry causes libvirt to install a per-TAP ACCEPT.
        self.assertEqual({child.tag for rule in rules for child in rule}, {"mac", "arp", "ip"})
        covered = []
        for rule in rules:
            match = rule.find("ip")
            if match is None:
                continue
            if match.get("dstipmask"):
                self.assertEqual(rule.get("action"), "drop")
                covered.append(ipaddress.IPv4Network((match.get("dstipaddr"), match.get("dstipmask"))))
            if rule.get("direction") == "out" and rule.get("action") == "accept" and not match.get("dstipaddr"):
                self.assertEqual(match.attrib, {"srcipaddr": "$IP", "dstmacaddr": "52:54:00:4b:49:fe"})
                break
        else:
            self.fail("Missing guest-to-router IPv4 rule")
        for addr in ("10.0.0.1", "100.72.0.1", "172.31.0.2", "192.168.231.1",
                     "169.254.169.254", "127.0.0.1", "239.0.0.1", "255.255.255.255"):
            self.assertTrue(any(ipaddress.IPv4Address(addr) in net for net in covered), addr)

    def test_only_ipv4_data_in_site_configuration(self):
        text = guard.ruleset("template\n", "# WAN and management\n8.8.8.8\n8.8.4.0/24 # other site")
        self.assertIn("add element inet qacey_kiro_vm blocked4 { 8.8.4.0/24, 8.8.8.8/32 }", text)
        for invalid in ("::1", "8.8.8.8; flush ruleset", "8.8.8.8/24"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                guard.ruleset("template", invalid)

    def test_atomically_replaces_only_owned_table(self):
        text = (SOURCES / "guard.nft").read_text()
        commands = [line for line in text.splitlines() if line and not line.startswith(("#", " "))]
        self.assertEqual(commands, ["add table inet qacey_kiro_vm", "delete table inet qacey_kiro_vm",
                                    "table inet qacey_kiro_vm {", "}"])
        self.assertIn("iifname \"kirobr0\" jump from_guest_to_host", text)
        self.assertIn("ct direction reply ct state established goto permit_ipv4", text)
        egress = text.split("chain from_guest_routed {", 1)[1].split("\n    }", 1)[0]
        self.assertLess(egress.index("ct status dnat drop"), egress.index("tcp dport { 80, 443 } goto permit_ipv4"))
        self.assertLess(egress.index("ip daddr @blocked4 drop"), egress.index("udp dport 123 goto permit_ipv4"))
        listing = json.dumps({"nftables": [{"table": {"family": "inet", "name": guard.TABLE}}]})
        with patch.object(guard.subprocess, "check_output", return_value=listing), \
                patch.object(guard.subprocess, "run") as nft, \
                self.assertRaisesRegex(ValueError, "unrelated"):
            guard.apply(SOURCES / "guard.nft", Path("/dev/null"), check=False)
        nft.assert_not_called()

    def test_boot_starts_only_expected_inactive_objects(self):
        results = [f"UUID: {guard.NETWORK_UUID}\nAutostart: no\nActive: no",
                   f"UUID: {guard.DOMAIN_UUID}\nAutostart: disable\nState: shut off\nManaged save: no", DOMAIN_XML, "", ""]
        with patch.object(guard, "virsh", side_effect=results) as virsh:
            guard.boot()
            self.assertEqual([call.args for call in virsh.call_args_list],
                             [("net-info", guard.NETWORK), ("dominfo", guard.DOMAIN),
                              ("dumpxml", "--inactive", guard.DOMAIN),
                              ("net-start", guard.NETWORK), ("start", guard.DOMAIN)])
        for match in ("UUID: foreign\nAutostart: no", f"UUID: {guard.NETWORK_UUID}\nAutostart: yes"):
            with patch.object(guard, "virsh", return_value=match) as virsh, self.assertRaises(ValueError):
                guard.boot()
            self.assertEqual(virsh.call_count, 1)

    def test_rerun_validates_live_interface(self):
        running = f"UUID: {guard.DOMAIN_UUID}\nAutostart: disable\nState: running\nManaged save: no"
        network = f"UUID: {guard.NETWORK_UUID}\nAutostart: no\nActive: yes"
        live = DOMAIN_XML.replace("kiro-dev-net", "default")
        with patch.object(guard, "virsh", side_effect=[network, running, DOMAIN_XML, live]), \
                self.assertRaisesRegex(ValueError, "filtered network"):
            guard.boot()

    def test_boot_never_starts_guest_after_guard_failure(self):
        with patch("sys.argv", ["guard.py", "--boot"]), \
                patch.object(guard, "apply", side_effect=ValueError("bad policy")), \
                patch.object(guard, "boot") as boot, self.assertRaises(ValueError):
            guard.main()
        boot.assert_not_called()
        unit = (SOURCES / "qacey-kiro-vm.service").read_text()
        self.assertIn("guard.py --boot", unit)
        self.assertIn("guard.py --shutdown", unit)
        self.assertIn("RequiresMountsFor=/mnt/ssd/kiro-vm", unit)

    def test_default_drop_compatibility_requires_a_fresh_guard_verdict(self):
        with patch.object(guard.subprocess, "run") as iptables:
            iptables.return_value.returncode = 1
            guard.install_compat_rules()
        inserts = [call.args[0] for call in iptables.call_args_list if "-I" in call.args[0]]
        self.assertEqual(sum(command[-1] == "ACCEPT" for command in inserts), 4)
        self.assertEqual(sum(command[-1] == "DROP" for command in inserts), 3)
        for command in inserts:
            self.assertIn("kirobr0", command)
            self.assertIn("0x4b49524f", command)
            self.assertIn("--comment", command)
            self.assertEqual(command[-2], "-j")
            self.assertEqual("!" in command, command[-1] == "DROP")
            self.assertEqual(command[command.index("-t") + 1],
                             "security" if command[-1] == "DROP" else "filter")
        self.assertIn("meta mark set 0x4b49524f accept", (SOURCES / "guard.nft").read_text())

    def test_automatic_restore_is_refused_for_kiro_only(self):
        hook = SOURCES / "qemu-hook"
        result = guard.subprocess.run([hook, "kiro-dev", "restore", "begin", "-"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        guard.subprocess.run([hook, "other-domain", "restore", "begin", "-"], check=True)

    def test_shutdown_only_signals_enrolled_guest(self):
        with patch.object(guard, "virsh", side_effect=[guard.DOMAIN_UUID, "running", "", "shut off"]) as virsh:
            guard.shutdown()
            self.assertEqual([call.args for call in virsh.call_args_list],
                             [("domuuid", guard.DOMAIN), ("domstate", guard.DOMAIN),
                              ("shutdown", guard.DOMAIN_UUID), ("domstate", guard.DOMAIN_UUID)])


if __name__ == "__main__":
    unittest.main()
