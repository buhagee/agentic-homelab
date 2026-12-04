import importlib.util
import json
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("dev_ops_test", ROOT / "infrastructure/dev-ops/broker.py")
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)

class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.settings = {"operator": "operator", "containers": {"search": ["status", "logs", "restart"]},
                         "units": {"example.service": ["status", "logs"]}}
        self.operator = SimpleNamespace(pw_uid=1234)

    def test_policy_is_strict(self):
        self.assertEqual(ops.validate_settings(self.settings), self.settings)
        for kind, target, actions in (("containers", "--all", ["status"]),
                                      ("containers", "search", ["exec"]),
                                      ("units", "example.service", ["restart"]),
                                      ("containers", "traefik", ["restart"]),
                                      ("containers", "search", ["logs", "logs"])):
            bad = {"operator": "operator", "containers": {}, "units": {}}
            bad[kind][target] = actions
            with self.subTest(bad=bad), self.assertRaises(ops.Denied):
                ops.validate_settings(bad)
        with self.assertRaises(ops.Denied):
            ops.decode('{"action":"status","action":"restart"}')

    def test_request_cannot_add_flags_or_access_unapproved_targets(self):
        for request in ({"action":"logs","kind":"containers","target":"--all"},
                        {"action":"restart","kind":"units","target":"example.service"},
                        {"action":"status","kind":"containers","target":"other"},
                        {"action":"logs","kind":"containers","target":"search","tail":10000},
                        {"action":[],"kind":"containers","target":"search"}):
            with patch.object(ops, "capture") as call, self.assertRaises(ops.Denied):
                ops.dispatch(request, self.settings, self.operator)
            call.assert_not_called()

    def test_container_status_uses_fixed_project_and_exact_id(self):
        cid = "a" * 64
        with patch.object(ops, "capture", side_effect=[cid+"\n", "running healthy"]) as call:
            result = ops.dispatch({"action":"status","kind":"containers","target":"search"},
                                  self.settings,self.operator)
        self.assertEqual(result, "running healthy")
        self.assertIn("label=com.docker.compose.project=qacey-platform", call.call_args_list[0].args[0])
        self.assertIn("label=com.docker.compose.service=search", call.call_args_list[0].args[0])
        self.assertEqual(call.call_args_list[1].args[0][-1],cid)
        self.assertNotIn(".Config", call.call_args_list[1].args[0][-2])

    def test_gateway_status_uses_exact_project_and_reports_only_safe_errors(self):
        settings = ops.validate_settings(dict(self.settings, gateway={"adapter": ["status"]}))
        cid = "a" * 64
        cases = (("running no-healthcheck", "", "running no-healthcheck"),
                 ("exited no-healthcheck", "open /run/qacey-dev-proxy: no such file or directory",
                  "exited no-healthcheck error=proxy-directory-missing"),
                 ("exited no-healthcheck", "private details", "exited no-healthcheck error=container-start-failed"))
        for state, error, expected in cases:
            with self.subTest(expected=expected), patch.object(
                    ops, "capture", side_effect=[cid + "\n", state + "\n" + json.dumps(error)]) as call:
                result = ops.dispatch({"action": "status", "kind": "gateway", "target": "adapter"},
                                      settings, self.operator)
                self.assertEqual(result, expected)
                self.assertIn("label=com.docker.compose.project=qacey-dev-web", call.call_args_list[0].args[0])
                self.assertIn("label=com.docker.compose.service=adapter", call.call_args_list[0].args[0])
                self.assertEqual(call.call_args_list[1].args[0][-1], cid)

    def test_gateway_rejects_unlisted_targets_and_any_non_status_action(self):
        settings = ops.validate_settings(dict(self.settings, gateway={"adapter": ["status"]}))
        for target, actions in (("traefik", ["status"]), ("adapter", ["status", "restart"]),
                                ("oauth", ["logs"])):
            with self.assertRaises(ops.Denied):
                ops.validate_settings(dict(settings, gateway={target: actions}))
        for action, target in (("status", "oauth"), ("restart", "adapter"), ("logs", "adapter")):
            with patch.object(ops, "capture") as call, self.assertRaises(ops.Denied):
                ops.dispatch({"action": action, "kind": "gateway", "target": target}, settings, self.operator)
            call.assert_not_called()

    def test_socket_unit_can_be_inspected(self):
        name = "qacey-dev-proxy.socket"
        settings = ops.validate_settings(dict(self.settings, units={name: ["status"]}))
        with patch.object(ops, "capture", return_value="ActiveState=active") as call:
            ops.dispatch({"action": "status", "kind": "units", "target": name}, settings, self.operator)
        self.assertEqual(call.call_args.args[0][-1], name)

    def test_ambiguous_container_never_mutates(self):
        with patch.object(ops, "capture", return_value=("a"*64+"\n"+"b"*64+"\n")), self.assertRaises(ops.Denied):
            ops.container_id("search")

    def test_mutation_uses_lock_and_rate_limit(self):
        with patch.object(ops, "mutation_lock", return_value=9) as lock, \
             patch.object(ops, "rate_limit", side_effect=ops.Denied("cooldown")), \
             patch.object(ops, "container_id", return_value="a"*64), \
             patch.object(ops, "capture") as call, patch.object(ops.os,"close") as close:
            with self.assertRaises(ops.Denied):
                ops.dispatch({"action":"restart","kind":"containers","target":"search"},self.settings,self.operator)
            call.assert_not_called()
            lock.assert_called_once_with(self.operator)
            close.assert_called_once_with(9)

    def test_successful_mutation_uses_existing_container_not_compose(self):
        with patch.object(ops, "mutation_lock", return_value=9), patch.object(ops, "rate_limit"), \
             patch.object(ops, "container_id", return_value="a"*64), \
             patch.object(ops, "capture") as call, patch.object(ops.os,"close"):
            ops.dispatch({"action":"restart","kind":"containers","target":"search"},self.settings,self.operator)
        self.assertEqual(call.call_args.args[0][-3:], ["container","restart","a"*64])

    def test_unit_output_is_limited_to_selected_unit_and_fields(self):
        with patch.object(ops,"capture",return_value="ActiveState=active") as call:
            ops.dispatch({"action":"status","kind":"units","target":"example.service"},self.settings,self.operator)
        self.assertEqual(call.call_args.args[0][-1],"example.service")
        self.assertNotIn("Environment",str(call.call_args))

    def test_peer_identity_checked_before_dispatch(self):
        left, right = socket.socketpair()
        with left, right, patch.object(ops,"policy",return_value=(self.settings,SimpleNamespace(pw_uid=0 if ops.os.getuid()!=0 else 999),self.operator)), \
             patch.object(ops,"dispatch") as dispatch:
            ops.serve(left)
            response = json.loads(right.recv(4096))
        self.assertFalse(response["ok"])
        dispatch.assert_not_called()

    def test_capture_bounds_logs_and_strips_terminal_escape(self):
        output = ops.capture([sys.executable,"-c","print('\\x1b[31m'+'a'*70000)"],logs=True)
        self.assertIn("[output truncated]",output)
        self.assertNotIn("\x1b",output)
        with self.assertRaises(ops.Denied):
            ops.capture([sys.executable,"-c","print('a'*70000)"])

    def test_capture_timeout(self):
        with self.assertRaises(ops.Denied):
            ops.capture([sys.executable,"-c","import time; time.sleep(2)"],timeout=.05)

    def test_storage_report_returns_disks_and_docker_summaries(self):
        with patch.object(ops, "host_metrics", return_value={"disks": {"/": {"mounted": True}}}), \
             patch.object(ops, "capture", side_effect=["9.0G\t/var/lib/docker\n", "Images 10GB\n", "traefik\trunning\n"]):
            result = ops.dispatch({"action": "storage"}, self.settings, self.operator)
        self.assertEqual(result["docker_df"], "Images 10GB")
        self.assertEqual(result["containers"], "traefik\trunning")

    def test_prune_requires_policy_and_uses_lock(self):
        with self.assertRaises(ops.Denied):
            ops.dispatch({"action": "prune"}, self.settings, self.operator)
        settings = ops.validate_settings(dict(self.settings, prune=True))
        with patch.object(ops, "mutation_lock", return_value=9) as lock, \
             patch.object(ops, "rate_limit"), \
             patch.object(ops, "capture", side_effect=["builder reclaimed 1GB", "images reclaimed 2GB"]) as call, \
             patch.object(ops.os, "close") as close:
            result = ops.dispatch({"action": "prune"}, settings, self.operator)
        self.assertIn("builder reclaimed 1GB", result)
        self.assertIn("images reclaimed 2GB", result)
        for invocation in call.call_args_list:
            self.assertLessEqual(invocation.kwargs["timeout"], 280)
        lock.assert_called_once_with(self.operator)
        close.assert_called_once_with(9)

    def test_pam_checks_password_and_account_policy(self):
        def start(_service, _username, _conversation, handle):
            ops.ctypes.cast(handle, ops.ctypes.POINTER(ops.ctypes.c_void_p))[0] = ops.ctypes.c_void_p(1)
            return ops.PAM_SUCCESS

        libpam = SimpleNamespace(pam_start=Mock(side_effect=start),
                                 pam_authenticate=Mock(return_value=ops.PAM_SUCCESS),
                                 pam_acct_mgmt=Mock(return_value=ops.PAM_SUCCESS),
                                 pam_end=Mock(return_value=ops.PAM_SUCCESS))
        libc = SimpleNamespace(calloc=Mock(), strdup=Mock(), free=Mock())
        with patch.object(ops.ctypes, "CDLL", side_effect=[libpam, libc]):
            self.assertTrue(ops.pam_operator_allowed("operator", "secret"))
        self.assertEqual(libpam.pam_start.call_args.args[:2], (b"qacey-dev-ops", b"operator"))
        self.assertEqual(libpam.pam_authenticate.call_args.args[0].value, 1)
        self.assertEqual(libpam.pam_authenticate.call_args.args[1], ops.PAM_DISALLOW_NULL_AUTHTOK)
        self.assertEqual(libpam.pam_acct_mgmt.call_args.args[0].value, 1)
        self.assertEqual(libpam.pam_acct_mgmt.call_args.args[1], 0)
        self.assertEqual(libpam.pam_end.call_args.args[0].value, 1)
        self.assertEqual(libpam.pam_end.call_args.args[1], ops.PAM_SUCCESS)

        libpam.pam_acct_mgmt.return_value = 6
        for call in (libpam.pam_start, libpam.pam_authenticate, libpam.pam_acct_mgmt, libpam.pam_end):
            call.reset_mock()
        with patch.object(ops.ctypes, "CDLL", side_effect=[libpam, libc]):
            self.assertFalse(ops.pam_operator_allowed("operator", "secret"))
        libpam.pam_authenticate.assert_called_once()
        libpam.pam_acct_mgmt.assert_called_once()

    def test_sudo_authentication_failures_use_progressive_persistent_lockout(self):
        order = []
        with patch.object(ops, "authentication_lock", return_value=9), \
             patch.object(ops, "read_auth_state", return_value=ops.empty_auth_state()), \
             patch.object(ops, "pam_operator_allowed",
                          side_effect=lambda *_: order.append("pam") or False), \
             patch.object(ops, "save_auth_state",
                          side_effect=lambda *_: order.append("state")) as save, \
             patch.object(ops.time, "time", return_value=100), patch.object(ops.os, "close") as close:
            with self.assertRaisesRegex(ops.Denied, "invalid sudo password"):
                ops.verify_operator_password("operator", "wrong")
        self.assertEqual(order, ["state", "pam"])
        self.assertEqual(save.call_args.args[0],
                         {"schema": 1, "failures": 1, "first_failure": 100,
                          "retry_after": 102, "locked_until": 0})
        close.assert_called_once_with(9)

        prior = {"schema": 1, "failures": 4, "first_failure": 100,
                 "retry_after": 199, "locked_until": 0}
        with patch.object(ops, "authentication_lock", return_value=9), \
             patch.object(ops, "read_auth_state", return_value=prior), \
             patch.object(ops, "pam_operator_allowed", return_value=False), \
             patch.object(ops, "save_auth_state") as save, \
             patch.object(ops.time, "time", return_value=200), patch.object(ops.os, "close"):
            with self.assertRaises(ops.Denied):
                ops.verify_operator_password("operator", "wrong")
        self.assertEqual(save.call_args.args[0]["failures"], ops.AUTH_FAILURE_LIMIT)
        self.assertEqual(save.call_args.args[0]["locked_until"], 200 + ops.AUTH_LOCKOUT)
        self.assertEqual(save.call_args.args[0]["retry_after"], 200 + ops.AUTH_LOCKOUT)

    def test_sudo_authentication_cooldown_blocks_checks_and_success_clears_failures(self):
        blocked = {"schema": 1, "failures": 1, "first_failure": 100,
                   "retry_after": 102, "locked_until": 0}
        with patch.object(ops, "authentication_lock", return_value=9), \
             patch.object(ops, "read_auth_state", return_value=blocked), \
             patch.object(ops, "pam_operator_allowed") as authenticate, \
             patch.object(ops, "save_auth_state") as save, \
             patch.object(ops.time, "time", return_value=101), patch.object(ops.os, "close"):
            with self.assertRaisesRegex(ops.Denied, "cooldown"):
                ops.verify_operator_password("operator", "secret")
        authenticate.assert_not_called()
        save.assert_not_called()

        with patch.object(ops, "authentication_lock", return_value=9), \
             patch.object(ops, "read_auth_state", return_value=blocked), \
             patch.object(ops, "pam_operator_allowed", return_value=True), \
             patch.object(ops, "save_auth_state") as save, \
             patch.object(ops.time, "time", return_value=102), patch.object(ops.os, "close"):
            ops.verify_operator_password("operator", "secret")
        self.assertEqual(save.call_count, 2)
        self.assertEqual(save.call_args_list[-1].args[0], ops.empty_auth_state())

    def test_installer_provisions_dedicated_pam_policy(self):
        pam_policy = (ROOT / "infrastructure/dev-ops/qacey-dev-ops.pam").read_text().splitlines()
        self.assertIn("@include common-auth", pam_policy)
        self.assertIn("@include common-account", pam_policy)
        installer = (ROOT / "scripts/setup/install-dev-ops.py").read_text()
        self.assertIn('Path("/etc/pam.d/qacey-dev-ops")', installer)

    def test_sudo_verifies_operator_password_and_requires_policy(self):
        with self.assertRaises(ops.Denied):
            ops.dispatch({"action": "sudo", "argv": ["id"], "password": "secret"}, self.settings, self.operator)
        settings = ops.validate_settings(dict(self.settings, sudo=True))
        with patch.object(ops, "verify_operator_password") as verify, \
             patch.object(ops, "capture", return_value="uid=0(root)\n") as call:
            result = ops.dispatch({"action": "sudo", "argv": ["/usr/bin/id"], "password": "secret"},
                                  settings, self.operator)
        self.assertEqual(result, "uid=0(root)\n")
        verify.assert_called_once_with("operator", "secret")
        self.assertEqual(call.call_args.args[0], ["/usr/bin/id"])

if __name__ == "__main__":
    unittest.main()
