"""Kiro maintenance decisions on isolated state. No real power calls or services."""

from contextlib import ExitStack, nullcontext
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, call, patch

ASSETS = Path(__file__).resolve().parents[3] / "infrastructure/kiro-vm"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guest = load("admission", ASSETS / "guest-root/usr/local/libexec/qacey-kiro-admission.py")
host = load("coordinator", ASSETS / "maintenance/reboot-coordinator.py")
owner = load("owner_gate", ASSETS / "guest-root/usr/local/libexec/qacey-kiro-owner-gate.py")
ID = (42, "x" * 32)


class GuestTests(unittest.TestCase):
    def test_verified_loopback_listeners(self):
        v4 = "0100007F:1564"
        v6 = "00000000000000000000000001000000:1564"
        def row(address, inode):
            return f"0: {address} 0 0A 0 0 0 1001 0 {inode}\n"
        props = dict(ActiveState="active", SubState="running", MainPID="42",
                     ControlGroup="/system.slice/kirocrew.service", InvocationID=ID[1])
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            base = Path(directory)
            (base / "net").mkdir()
            (base / "42/fd").mkdir(parents=True)
            (base / "42/status").write_text("Uid: 1001 1001 1001 1001\n")
            (base / "42/fd/3").symlink_to("socket:[70]")
            (base / "42/fd/4").symlink_to("socket:[71]")
            stack.enter_context(patch.object(guest, "PROC", base))
            stack.enter_context(patch.object(guest, "systemd_properties", return_value=props))
            stack.enter_context(patch.object(guest.pwd, "getpwnam", return_value=types.SimpleNamespace(pw_uid=1001)))
            for ipv4, ipv6, reason in [
                (row(v4, 70), "", None),
                (row(v4, 70), row(v6, 71), None),
                ("", row(v6, 71), "gateway-listener"),
                (row(v4, 70), row(v6, 72), "gateway-listener-owner"),
                (row(v4, 72), row(v6, 71), "gateway-listener-owner"),
                (row(v4, 70), row("0" * 32 + ":1564", 71), "gateway-listener"),
                (row("00000000:1564", 70), row(v6, 71), "gateway-listener"),
                (row(v4, 70) * 2, row(v6, 71), "gateway-listener"),
                (row(v4, 70), row(v6, 71) * 2, "gateway-listener"),
            ]:
                with self.subTest(ipv4=ipv4, ipv6=ipv6):
                    (base / "net/tcp").write_text("header\n" + ipv4)
                    (base / "net/tcp6").write_text("header\n" + ipv6)
                    if reason:
                        with self.assertRaisesRegex(guest.Deferred, "^" + reason + "$"):
                            guest.identity()
                    else:
                        self.assertEqual(guest.identity(), ID)

    def test_noble_pam_worker_belongs_to_same_identity_and_real_user_manager(self):
        group = "/user.slice/user-1000.slice/user@1000.service/init.scope"
        with tempfile.TemporaryDirectory() as directory, patch.object(guest, "PROC", Path(directory)):
            parent = guest.PROC / "21"
            child = guest.PROC / "22"
            for base, comm, executable in ((parent, "systemd", "systemd"), (child, "(sd-pam)", "systemd-executor")):
                base.mkdir()
                (base / "comm").write_text(comm + "\n")
                (base / "exe").symlink_to("/usr/lib/systemd/" + executable)
            (child / "stat").write_text("22 ((sd-pam)) S 21 0\n")
            (parent / "cgroup").write_text("0::" + group + "\n")
            (parent / "cmdline").write_bytes(b"/usr/lib/systemd/systemd\0--user\0")
            (parent / "status").write_text("Uid: 1000 1000 1000 1000\n")
            self.assertTrue(guest.user_session_infrastructure(parent, 1000, group))
            self.assertTrue(guest.user_session_infrastructure(child, 1000, group))
            self.assertFalse(guest.user_session_infrastructure(child, 1000, "/unrelated/" + group))
            (child / "comm").write_text("my-build\n")
            self.assertFalse(guest.user_session_infrastructure(child, 1000, group))
            (child / "comm").write_text("(sd-pam)\n")
            (parent / "cmdline").write_bytes(b"other-service\0")
            self.assertFalse(guest.user_session_infrastructure(child, 1000, group))
            (parent / "cmdline").write_bytes(b"systemd\0--user\0")
            (parent / "status").write_text("Uid: 1001 1001 1001 1001\n")
            self.assertFalse(guest.user_session_infrastructure(child, 1000, group))
            (parent / "status").write_text("Uid: 1000 1000 1000 1000\n")
            (parent / "exe").unlink()
            (parent / "exe").symlink_to("/usr/bin/unrelated")
            self.assertFalse(guest.user_session_infrastructure(child, 1000, group))

    def test_real_detached_process_defers_before_a_gate_or_power_call(self):
        # Spawn a genuinely detached workload, exposing only its own proc entry
        # and this test's parent chain to the production census.
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            path = Path(directory)
            child = subprocess.Popen(["/usr/bin/sleep", "30"], start_new_session=True)
            stack.callback(child.wait, 5)
            stack.callback(child.terminate)
            (path / str(child.pid)).symlink_to(Path("/proc") / str(child.pid))
            pid = os.getpid()
            while pid > 1:
                (path / str(pid)).symlink_to(Path("/proc") / str(pid))
                pid = guest.parent_pid(Path("/proc") / str(pid))
            stack.enter_context(patch.object(guest, "PROC", path))
            stack.enter_context(patch.object(guest.pwd, "getpwnam", return_value=types.SimpleNamespace(pw_uid=os.getuid())))
            stack.enter_context(patch.object(guest, "identity", return_value=ID))
            provider = stack.enter_context(patch.object(guest, "owner"))
            power = stack.enter_context(patch.object(guest, "command"))
            with self.assertRaisesRegex(guest.Deferred, "developer-process"):
                guest.gate(runtime=False, commit=False)
            provider.assert_not_called()
            power.assert_not_called()

    def test_live_dpkg_lock_blocks_and_is_released_by_the_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lock"
            code = ("import fcntl,sys; f=open(sys.argv[1],'w'); fcntl.lockf(f,fcntl.LOCK_EX); "
                    "print('locked',flush=True); sys.stdin.readline()")
            with subprocess.Popen([sys.executable, "-c", code, str(path)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
                try:
                    self.assertEqual(child.stdout.readline().strip(), "locked")
                    with self.assertRaises(BlockingIOError), guest.locked(path, dpkg=True, expected_uid=os.getuid()):
                        self.fail("unreachable")
                finally:
                    child.stdin.close()
            with guest.locked(path, dpkg=True, expected_uid=os.getuid()):
                self.assertTrue(path.exists())

    def test_new_work_after_commit_releases_the_same_incarnation(self):
        with patch.object(guest, "identity", return_value=ID), \
                patch.object(guest, "owner") as gate, \
                patch.object(guest, "check_processes", side_effect=[None, guest.Deferred("new-build")]), \
                patch.object(guest, "systemd_properties", return_value={"InvocationID": ID[1], "MainPID": "42"}):
            with self.assertRaisesRegex(guest.Deferred, "new-build"):
                guest.gate(runtime=True, commit=True)
            self.assertEqual(gate.call_args_list, [call("read"), call("commit"), call("release")])
        with patch.object(guest, "systemd_properties", return_value={"InvocationID": "new", "MainPID": "43"}), \
                patch.object(guest, "owner") as gate:
            guest.release(ID)
            gate.assert_not_called()

    def test_reboot_acceptance_and_failure_restore_prior_gateway(self):
        def fail_on_power(*args, **kwargs):
            if "poweroff" in args:
                raise guest.Deferred("inhibited")
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(guest, "RESTART_APP", Path(directory) / "restart"), \
                patch.object(guest, "systemd_properties", return_value={"ActiveState": "inactive"}), \
                patch.object(guest, "locked", return_value=nullcontext()), \
                patch.object(guest, "login_fence", return_value=nullcontext()), \
                patch.object(guest, "gate", return_value=ID), patch.object(guest, "identity", return_value=ID), \
                patch.object(guest, "command", side_effect=fail_on_power) as cmd:
            with self.assertRaisesRegex(guest.Deferred, "inhibited"):
                guest.guest_action("poweroff-for-host")
            self.assertEqual(cmd.call_args_list, [
                call(guest.SYSTEMCTL, "stop", guest.GATEWAY, timeout=85),
                call(guest.SYSTEMCTL, "--check-inhibitors=yes", "--no-block", "poweroff"),
                call(guest.SYSTEMCTL, "--no-block", "start", guest.GATEWAY),
            ])

    def test_interrupted_login_fence_rolls_back_and_cancels_its_watchdog(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            for name in ("LOGIN_MARK", "RESTART_APP", "NOLOGIN", "LOCAL_NOLOGIN", "SSH_PAM"):
                stack.enter_context(patch.object(guest, name, Path(directory) / name))
            guest.SSH_PAM.write_text("account required pam_nologin.so\n")
            def action(*args):
                if args == (guest.SYSTEMCTL, "is-active", guest.LOGIN_UNIT):
                    return "active"
                if args == ("/usr/sbin/sshd", "-T"):
                    return "usepam yes"
                if args == (guest.SYSTEMCTL, "stop", guest.LOGIN_UNIT):
                    guest.NOLOGIN.touch()
                if args == (guest.SYSTEMCTL, "start", guest.LOGIN_UNIT):
                    guest.NOLOGIN.unlink()
                return ""
            commands = stack.enter_context(patch.object(guest, "command", side_effect=action))
            stack.enter_context(patch.object(guest.subprocess, "run", return_value=Mock(stdout="running")))
            with self.assertRaises(guest.Deferred), guest.login_fence():
                self.assertTrue(guest.NOLOGIN.exists())
                raise guest.Deferred("late-work")
            self.assertFalse(guest.LOGIN_MARK.exists())
            self.assertFalse(guest.NOLOGIN.exists())
            self.assertTrue(any(c.args[0] == "/usr/bin/systemd-run" for c in commands.call_args_list))
            self.assertTrue(commands.call_args_list[-1].args[-1].endswith(".timer"))

    def test_credentialed_owner_helper_is_never_run_as_root(self):
        with patch.object(owner.os, "geteuid", return_value=0), \
                patch.object(owner.pwd, "getpwnam", return_value=types.SimpleNamespace(pw_uid=1001)):
            self.assertEqual(owner.main("read"), 75)
        with patch.object(guest.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)) as run:
            guest.owner("commit")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:5], ["/usr/bin/setpriv", "--reuid=kiro-agent", "--regid=kiro-agent",
                                    "--clear-groups", "--no-new-privs"])
        self.assertEqual(argv[-3:], ["-I", guest.OWNER_HELPER, "commit"])
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)


class StandbyWorkers(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.proc = self.tmp / "proc"
        self.stack.enter_context(patch.object(guest, "PROC", self.proc))
        self.parent = self.proc / "123"
        self.child = self.proc / "234"
        self.uid = os.getuid()
        for process in (self.parent, self.child):
            for subdir in ("ns", "task", "fd", "fdinfo"):
                (process / subdir).mkdir(parents=True)
            (process / "exe").symlink_to("/usr/bin/python3.12")
            for ns in ("pid", "user", "mnt"):
                (process / "ns" / ns).symlink_to(ns + ":[1]")
        (self.child / "stat").write_text("234 (python3.12) S 123 0\n")
        self.main_thread = self.child / "task" / self.child.name
        self.main_thread.mkdir()
        (self.child / "wchan").write_text("pipe_read\n")
        self.fd(self.parent, 11, "pipe:[707]", "01")
        self.fd(self.child, 0, "pipe:[707]", "00")
        (self.child / "syscall").write_text("0 0x0 0x100\n")
        self.roles = {}

    def fd(self, proc, number, target, mode):
        path = proc / "fd" / str(number)
        path.unlink(missing_ok=True)
        path.symlink_to(target)
        (proc / "fdinfo" / str(number)).write_text("flags:\t" + mode + "\n")

    def classify(self, args):
        (self.child / "cmdline").write_bytes(b"\0".join(args) + b"\0")
        return guest.idle_gateway_child(self.child, 123, self.roles, self.uid)

    def test_realpath_wait_requires_digest_owner_pipe_and_no_extra_code(self):
        args = [b"python3.12", b"-I", b"-S", b"-c", b"fixture"]
        with patch.object(guest, "FILESYSTEM_WORKER", guest.hashlib.sha256(b"fixture").hexdigest()):
            self.assertTrue(self.classify(args))
            self.assertFalse(self.classify(args[:-1] + [b"other"]))
            self.assertFalse(self.classify(args + [b"extra"]))
            (self.child / "syscall").write_text("1 0x0\n")
            self.assertFalse(self.classify(args))
            (self.child / "syscall").write_text("0 0x0\n")
            self.fd(self.parent, 11, "pipe:[999]", "01")
            self.assertFalse(self.classify(args))
            self.fd(self.parent, 11, "pipe:[707]", "00")
            self.assertFalse(self.classify(args))
            (self.child / "stat").write_text("234 (python3.12) S 1 0\n")
            self.assertFalse(self.classify(args))

    def test_tracker_requires_its_exact_fd_and_only_one_tracker(self):
        args = [b"python3.12", b"-c", b"from multiprocessing.resource_tracker import main;main(59)"]
        self.fd(self.child, 59, "pipe:[707]", "00")
        (self.child / "syscall").write_text("0 0x3b\n")
        self.assertTrue(self.classify(args))
        self.assertEqual(self.roles["tracker"], "pipe:[707]")
        self.assertFalse(self.classify(args))
        self.roles.clear()
        self.assertFalse(self.classify(args[:-1] + [args[-1] + b";print(1)"]))
        (self.child / "syscall").write_text("0 0x0\n")
        self.assertFalse(self.classify(args))

    def setup_index(self):
        self.db = self.tmp / "session_index.db"
        self.stack.enter_context(patch.object(guest, "INDEX_DB", self.db))
        locks = []
        for number, suffix in enumerate(("", "-wal", "-shm"), start=7):
            path = Path(str(self.db) + suffix)
            path.touch()
            self.fd(self.child, number, path, "02")
            info = path.stat()
            device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
            if suffix != "-wal":
                locks.append(f"1: POSIX ADVISORY READ 234 {device} 128 128\n")
        self.locks = "".join(locks)
        (self.proc / "locks").write_text(self.locks)
        self.fd(self.child, 61, "pipe:[707]", "01")
        (self.child / "status").write_text("SigIgn:\t0000000001001002\nSigCgt:\t0000000100004000\n")
        for tid, channel, syscall in (("234", "futex_wait_queue", "202"), ("235", "hrtimer_nanosleep", "230"),
                                      ("236", "futex_wait_queue", "202")):
            thread = self.child / "task" / tid
            thread.mkdir(exist_ok=True)
            (thread / "wchan").write_text(channel)
            (thread / "syscall").write_text(syscall + " 0x0")
            (thread / "children").touch()
        return [b"python3.12", b"-c", b"from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=61, pipe_handle=65)",
                b"--multiprocessing-fork"]

    def test_only_quiescent_derived_index_with_no_development_children(self):
        args = self.setup_index()
        self.assertTrue(self.classify(args))
        self.assertEqual(self.roles["index"], "pipe:[707]")
        self.assertFalse(self.classify(args))
        self.roles.clear()
        for active in (self.locks.replace("READ", "WRITE"), self.locks.splitlines()[0]):
            (self.proc / "locks").write_text(active)
            self.assertFalse(self.classify(args))
        (self.proc / "locks").write_text(self.locks)
        (self.main_thread / "children").write_text("555")
        self.assertFalse(self.classify(args))
        (self.main_thread / "children").write_text("")
        (self.main_thread / "syscall").write_text("running")
        self.assertFalse(self.classify(args))
        (self.main_thread / "syscall").write_text("202 0x0")
        other = self.tmp / "unrelated.db"
        other.touch()
        self.fd(self.child, 98, other, "02")
        self.assertFalse(self.classify(args))

    def test_full_census_rejects_unmatched_tracker_pipe(self):
        self.setup_index()
        (self.child / "status").write_text("Uid: " + str(self.uid) + "\n")
        (self.child / "cgroup").write_text("0::/system.slice/kirocrew.service\n")
        (self.parent / "status").write_text("Uid: " + str(self.uid) + "\n")
        (self.parent / "cgroup").write_text("0::/system.slice/kirocrew.service\n")
        def classify(base, gateway_pid, roles, uid):
            roles.update(index="pipe:[707]", tracker="pipe:[708]")
            return True
        with patch.object(guest, "parent_pid", return_value=1), \
                patch.object(guest.pwd, "getpwnam", return_value=types.SimpleNamespace(pw_uid=self.uid)), \
                patch.object(guest, "idle_gateway_child", side_effect=classify), \
                self.assertRaisesRegex(guest.Deferred, "unverified-index-worker-tracker"):
            guest.check_processes((123, ID[1]), runtime=False)

    def test_index_requires_the_reviewed_target(self):
        args = self.setup_index()
        self.assertFalse(self.classify(args[:-1] + [b"--arbitrary-process"]))
        self.assertFalse(self.classify(args[:-2] + [args[-2] + b";print(1)", args[-1]]))
        (self.child / "status").write_text("SigIgn: 0\nSigCgt: 0\n")
        self.assertFalse(self.classify(args))


class InhibitorTests(unittest.TestCase):
    def test_delay_allowed_shutdown_block_defers_and_unknown_fails_closed(self):
        def payload(mode):
            return json.dumps({"type": "a(ssssuu)", "data": [[["shutdown:sleep", "app", "work", mode, 0, 9]]]})
        with patch.object(host, "local", side_effect=[payload("delay"), payload("block"), "{}"]):
            host.host_inhibitors()
            with self.assertRaisesRegex(host.Deferred, "host-shutdown-inhibited"):
                host.host_inhibitors()
            with self.assertRaisesRegex(host.Deferred, "host-inhibitors-unknown"):
                host.host_inhibitors()


class HostTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for key, name in (("HOST_FLAG", "needed"), ("RESTORE", "restore"), ("DEFERRED", "deferred"),
                          ("STATE", "."), ("SSH_CONFIG", "ssh_config")):
            self.stack.enter_context(patch.object(host, key, self.root / name))
        (self.root / "known_hosts").write_text("pinned\n")
        self.stack.enter_context(patch.object(host, "locked", return_value=nullcontext()))
        self.local = self.stack.enter_context(patch.object(host, "local"))
        self.inhibitors = self.stack.enter_context(patch.object(host, "host_inhibitors"))
        self.remote = self.stack.enter_context(patch.object(host, "remote"))
        self.state = self.stack.enter_context(patch.object(host, "guest_state", return_value="running"))
        self.enrolled = self.stack.enter_context(patch.object(host, "enabled_boot", return_value=True))

    def test_guest_cannot_request_host_reboot(self):
        self.remote.return_value = 0
        host.run(False)
        self.assertEqual(self.remote.call_args_list, [call("pending"), call("check", timeout=60),
                                                     call("guest-reboot", timeout=180)])
        self.local.assert_not_called()

    def test_confirm_host_flag_fenced_poweroff_and_trusted_domain_state(self):
        host.HOST_FLAG.touch()
        self.remote.return_value = 0
        self.state.side_effect = ["running", "shut off", "shut off"]
        host.run(False)
        self.assertEqual(self.remote.call_args_list[-1], call("poweroff-for-host", timeout=180))
        self.local.assert_called_once_with(host.SERVICE, "--check-inhibitors=yes", "--no-block", "reboot")
        self.assertFalse(host.RESTORE.exists())

    def test_no_reboot_on_unknown_or_foreign_work(self):
        host.HOST_FLAG.touch()
        for code in (75, 255):
            with self.subTest(code=code):
                self.remote.side_effect = [0, code]
                with self.assertRaisesRegex(host.Deferred, "guest-work-or-unknown"):
                    host.run(False)
                self.local.assert_not_called()
        self.state.return_value = "shut off"
        with self.assertRaisesRegex(host.Deferred, "stopped-guest"):
            host.run(False)

    def test_read_only_check_does_not_commit_or_reboot(self):
        host.HOST_FLAG.touch()
        self.remote.return_value = 0
        host.run(True)
        self.assertEqual(self.remote.call_args_list, [call("pending"), call("check", timeout=60)])
        self.local.assert_not_called()
        self.assertFalse(host.RESTORE.exists())

    def test_host_inhibitor_precedes_guest_shutdown(self):
        host.HOST_FLAG.touch()
        self.remote.return_value = 0
        self.inhibitors.side_effect = host.Deferred("shutdown-inhibited")
        with self.assertRaisesRegex(host.Deferred, "shutdown-inhibited"):
            host.run(False)
        self.assertNotIn(call("poweroff-for-host", timeout=180), self.remote.call_args_list)
        self.local.assert_not_called()

    def test_restore_only_after_coordinator_requested_a_guest_shutdown(self):
        host.RESTORE.touch()
        self.state.return_value = "shut off"
        with patch.object(host.subprocess, "run", return_value=Mock(stdout="running")):
            host.restore_if_needed()
        self.local.assert_called_once_with("/usr/bin/python3", "-I",
                                           "/etc/libvirt/qacey-kiro-vm/guard.py", "--boot", timeout=120)
        self.assertFalse(host.RESTORE.exists())
        self.local.reset_mock()
        host.restore_if_needed()
        self.local.assert_not_called()

    def test_repeat_deferral_keeps_original_age(self):
        with patch.object(host.time, "time", side_effect=[100, 401, 86600]):
            self.assertFalse(host.record_deferral())
            self.assertFalse(host.record_deferral())
            self.assertTrue(host.record_deferral())
        self.assertEqual(host.DEFERRED.read_text(), "100\n")


if __name__ == "__main__":
    unittest.main()
