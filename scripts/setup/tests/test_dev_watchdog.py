"""Recovery logic tests. No host service, socket, or container is changed."""
from contextlib import closing, nullcontext
import sqlite3
from unittest.mock import Mock, patch

from test_dev_autodeploy import Fixture, core
from deployment_host import Watchdog, active_identity, crash_receipt_matches, WATCHDOG_INCIDENTS, observe_watchdog_incident


def app(pid=43, start=1000, restarts=0, active='active', sub='running', result='success'):
    return dict(active=active, sub=sub, pid=pid, start=start, restarts=restarts,
                result=result, invocation='a' * 32 if start == 1000 else 'b' * 32)


class WatchdogTests(Fixture):
    def setUp(self):
        super().setUp()
        self.enrolled()
        (self.root / 'run').mkdir()
        self.host = Mock()
        self.host.web.gateway_lock.return_value = nullcontext()
        self.host.unit.return_value = {'active': True}
        self.now = 1000
        self.watch = Watchdog(self.p, self.host, clock=lambda: self.now)
        self.watch.boot = Mock(return_value='boot-one')
        self.watch.app = Mock(return_value=app())
        self.watch.gateway = Mock(return_value={'oauth': 'one', 'adapter': 'two'})
        self.watch.healthy = Mock(return_value={'state': 'healthy', 'reason': 'healthy'})
        self.watch.verify = Mock()
        self.watch.restart_hung = Mock(return_value=active_identity(app(pid=44, start=2000)))
        self.watch.guarded_restore = Mock()

    def arm(self):
        self.watch.command('arm')

    def tick(self, seconds=60):
        self.now += seconds
        self.watch.command('check')
        return self.watch.load()

    def fail(self, reason='http_unavailable'):
        self.watch.healthy.return_value = {'state': 'unknown', 'reason': reason}

    def receipt(self, **changes):
        baseline = self.watch.load()['baseline']
        record = dict(boot='boot-one', when=self.now + 1,
                      app=app(pid=0, active='activating', sub='auto-restart', result='signal'))
        record.update(changes)
        core.save(self.watch.receipt, record)
        self.assertIsNotNone(baseline)

    def test_monitor_only_never_restarts(self):
        self.fail()
        for _ in range(5):
            self.tick()
        self.assertFalse(self.watch.load()['armed'])
        self.watch.restart_hung.assert_not_called()
        self.watch.guarded_restore.assert_not_called()

    def test_three_spaced_transport_failures_and_persisted_latch(self):
        self.arm()
        self.fail()
        self.assertEqual(self.tick()['failures'], 1)
        self.assertEqual(self.tick(5)['failures'], 1)
        self.assertEqual(self.tick(55)['failures'], 2)
        def restart(identity, gateway):
            self.assertFalse(self.watch.load()['armed'])
            self.assertEqual(self.watch.load()['status'], 'recovering-hung-application')
            return active_identity(app(pid=44, start=2000))
        self.watch.restart_hung.side_effect = restart
        state = self.tick()
        self.watch.restart_hung.assert_called_once()
        self.assertTrue(state['armed'])
        self.assertEqual(state['status'], 'recovered-healthy')
        self.assertEqual(state['failures'], 0)

    def test_recovery_is_rate_limited_and_failure_latches_off(self):
        self.arm()
        state = self.watch.load()
        state['last_attempt'] = self.now
        core.save(self.watch.path, state)
        self.fail()
        self.tick()
        self.tick()
        with self.assertRaisesRegex(core.Blocked, 'cooldown'):
            self.tick()
        self.assertFalse(self.watch.load()['armed'])
        self.watch.restart_hung.assert_not_called()

    def test_failed_recovery_does_not_repeat(self):
        self.arm()
        self.fail()
        self.watch.restart_hung.side_effect = core.Blocked('synthetic-restart-failure')
        self.tick()
        self.tick()
        with self.assertRaisesRegex(core.Blocked, 'synthetic'):
            self.tick()
        self.assertFalse(self.watch.load()['armed'])
        self.tick()
        self.watch.restart_hung.assert_called_once()

    def test_unverified_health_and_success_reset_streak(self):
        self.arm()
        self.fail()
        self.tick()
        self.tick()
        self.fail('listener_unverified')
        self.assertEqual(self.tick()['failures'], 0)
        self.fail()
        self.tick()
        self.watch.healthy.return_value = {'state': 'healthy', 'reason': 'healthy'}
        self.assertEqual(self.tick()['failures'], 0)
        self.watch.restart_hung.assert_not_called()

    def test_pause_and_transaction_prevent_any_probes_or_actions(self):
        self.arm()
        for change in ({'paused': True}, {'paused': False, 'transaction': {'revision': 'a'*40,
                         'digest': 'a'*64, 'phase': 'prepared', 'original': {}, 'credentials': {}}}):
            state = core.empty_state()
            state.update(change)
            core.save(self.root / core.STATE / 'state.json', state)
            self.watch.healthy.reset_mock()
            self.assertEqual(self.tick()['status'], 'maintenance-no-recovery')
            self.watch.healthy.assert_not_called()
        self.watch.restart_hung.assert_not_called()

    def test_intentional_stop_or_gateway_revocation_never_starts(self):
        self.arm()
        self.watch.app.return_value = app(pid=0, active='inactive', sub='dead')
        self.assertFalse(self.tick()['armed'])
        self.watch.app.return_value = app()
        self.arm()
        self.watch.gateway.return_value = None
        self.assertFalse(self.tick()['armed'])
        self.watch.restart_hung.assert_not_called()
        self.watch.guarded_restore.assert_not_called()

    def test_spontaneous_crash_requires_receipt_and_new_systemd_restart(self):
        self.arm()
        self.receipt()
        self.watch.app.return_value = app(pid=0, active='activating', sub='auto-restart', result='signal')
        self.assertEqual(self.tick()['status'], 'systemd-crash-restart-observed')
        self.watch.app.return_value = app(pid=44, start=2000, restarts=1)
        self.host.unit.return_value = {'active': False}
        self.fail()
        self.assertEqual(self.tick()['status'], 'crash-restart-awaiting-authenticated-readiness')
        self.watch.guarded_restore.assert_not_called()
        self.watch.healthy.return_value = {'state': 'healthy', 'reason': 'healthy'}
        self.assertEqual(self.tick()['status'], 'recovered-healthy')
        self.watch.guarded_restore.assert_called_once_with(
            active_identity(self.watch.app.return_value), self.watch.gateway.return_value)
        self.watch.restart_hung.assert_not_called()

    def test_explicit_socket_stop_receipt_cannot_authorize_crash_repair(self):
        self.arm()
        self.receipt(app=app())
        self.watch.app.return_value = app(pid=44, start=2000, restarts=1)
        self.host.unit.return_value = {'active': False}
        with self.assertRaisesRegex(core.Blocked, 'stop-cause-unverified'):
            self.tick()
        self.assertFalse(self.watch.load()['armed'])
        self.watch.guarded_restore.assert_not_called()

    def test_missing_receipt_and_reboot_never_reopen_socket(self):
        self.arm()
        self.watch.app.return_value = app(pid=44, start=2000, restarts=1)
        self.host.unit.return_value = {'active': False}
        with self.assertRaisesRegex(core.Blocked, 'stop-cause-unverified'):
            self.tick()
        self.host.unit.return_value = {'active': True}
        self.arm()
        self.watch.boot.return_value = 'boot-two'
        self.host.unit.return_value = {'active': False}
        with self.assertRaisesRegex(core.Blocked, 'stop-cause-unverified'):
            self.tick()
        self.watch.guarded_restore.assert_not_called()

    def test_guard_admission_requires_exact_active_invocation(self):
        identity = active_identity(app())
        core.save(self.watch.guard, dict(boot='boot-one', app=identity))
        self.watch.admit_guarded_socket()
        self.watch.app.return_value = app(pid=44, start=2000)
        with self.assertRaisesRegex(core.Blocked, 'application-changed'):
            self.watch.admit_guarded_socket()
        self.watch.app.return_value = app(pid=0, active='inactive', sub='dead')
        with self.assertRaisesRegex(core.Blocked, 'application-changed'):
            self.watch.admit_guarded_socket()

    def test_guarded_restore_uses_no_dependency_bypass_or_app_start(self):
        self.watch.guarded_restore = Watchdog.guarded_restore.__get__(self.watch)
        self.host.unit.side_effect = [{'active': False}, {'active': True}]
        identity = active_identity(app())
        def run(command, *args, **kwargs):
            self.assertTrue(self.watch.guard.is_file())
            self.assertEqual(command, ['/usr/bin/systemctl', '--job-mode=fail', 'start', core.SOCKET])
            self.watch.admit_guarded_socket()
        with patch.object(core, 'run', side_effect=run):
            self.watch.guarded_restore(identity, self.watch.gateway.return_value)
        self.assertFalse(self.watch.guard.exists())
        self.host.protected_socket.assert_called_once()

    def test_guard_retained_if_timed_out_start_cannot_be_closed(self):
        self.watch.guarded_restore = Watchdog.guarded_restore.__get__(self.watch)
        self.host.unit.return_value = {'active': False}
        with patch.object(core, 'run', side_effect=core.Blocked('synthetic-job-timeout')):
            with self.assertRaises(core.Blocked):
                self.watch.guarded_restore(active_identity(app()), self.watch.gateway.return_value)
        self.assertTrue(self.watch.guard.exists())

    def test_crash_evidence_rejects_old_boot_old_receipt_and_no_restart(self):
        self.arm()
        self.receipt()
        baseline = self.watch.load()['baseline']
        receipt = core.json_load(self.watch.receipt, private=True)
        current = active_identity(app(pid=44, start=2000, restarts=1))
        self.assertTrue(crash_receipt_matches(receipt, baseline, current, 'boot-one', self.now+2))
        self.assertFalse(crash_receipt_matches(receipt, baseline, current, 'boot-two', self.now+2))
        self.assertFalse(crash_receipt_matches(receipt, baseline, current, 'boot-one', self.now+700))
        current['restarts'] = 0
        self.assertFalse(crash_receipt_matches(receipt, baseline, current, 'boot-one', self.now+2))

    def outbox(self):
        with closing(sqlite3.connect(self.watch.path.with_name(WATCHDOG_INCIDENTS))) as db:
            return db.execute('SELECT phase,reason FROM watchdog_outbox ORDER BY id').fetchall()

    def test_automatic_recovery_between_mail_polls_persists_both_transitions(self):
        self.arm()
        self.fail()
        self.tick()
        self.tick()
        self.tick()
        self.assertEqual(self.outbox(), [('failed', 'recovering-hung-application')])
        self.watch.app.return_value = app(pid=44, start=2000)
        self.watch.healthy.return_value = {'state': 'healthy', 'reason': 'healthy'}
        self.tick(60)
        self.tick(60)
        self.assertEqual(self.outbox(), [('failed', 'recovering-hung-application'),
                                        ('recovered', 'automatic')])

    def test_unverified_health_warns_once_but_never_restarts(self):
        self.arm()
        self.fail('listener_unverified')
        for _ in range(8):
            self.tick()
        self.assertEqual(self.outbox(), [('failed', 'unverified-health-no-restart')])
        self.watch.restart_hung.assert_not_called()

    def test_failed_application_not_restarted_after_systemd_exhaustion(self):
        self.arm()
        self.watch.app.return_value = app(pid=0, active='failed', sub='failed', result='signal')
        self.tick()
        self.tick()
        self.assertEqual(self.outbox(), [('failed', 'app-failed-manual-review')])
        self.watch.restart_hung.assert_not_called()

    def test_maintenance_and_new_boot_do_not_create_false_recovery(self):
        p = self.watch.path.with_name(WATCHDOG_INCIDENTS)
        def sample(status, now, boot='boot-one', armed=True):
            observe_watchdog_incident(p, status, boot=boot, now=now, armed=armed)
        sample('recovering-hung-application', 100)
        sample('recovered-healthy', 110)
        sample('maintenance-no-recovery', 140)
        sample('armed-healthy', 220)
        sample('armed-healthy', 300, boot='boot-two')
        self.assertEqual(len(self.outbox()), 1)
        sample('armed-healthy', 360, boot='boot-two')
        self.assertEqual(self.outbox(), [('failed', 'recovering-hung-application'),
                                        ('recovered', 'automatic')])
        sample('disarmed', 400, boot='boot-two', armed=False)
        sample('stopped-or-revoked-no-recovery', 460, boot='boot-two', armed=False)
        self.assertEqual(len(self.outbox()), 2)

    def test_mail_state_failure_does_not_break_recovery(self):
        with patch('deployment_host.observe_watchdog_incident', side_effect=OSError('disk')):
            self.arm()
            self.fail()
            self.tick()
            self.tick()
            self.tick()
        self.watch.restart_hung.assert_called_once()
        self.assertTrue(self.watch.load()['armed'])

    def restore_snapshot(self, identity, gateway):
        return {'units': {core.APP: {'active': True, 'pid': identity['pid'],
                                     'start': str(identity['start'])},
                          core.SOCKET: {'active': True}},
                'gateway_active': True, 'containers': gateway}

    def test_managed_restore_transfers_existing_armed_baseline(self):
        self.arm()
        old = self.restore_snapshot(active_identity(app()), self.watch.gateway.return_value)
        state = self.watch.load()
        state['last_attempt'] = 500
        core.save(self.watch.path, state)
        self.watch.app.return_value = app(pid=44, start=2000)
        self.watch.gateway.return_value = {'oauth': 'new-one', 'adapter': 'new-two'}
        self.host.snapshot.return_value = self.restore_snapshot(
            active_identity(self.watch.app.return_value), self.watch.gateway.return_value)
        self.assertTrue(self.watch.adopt_managed_restore(old, managed_restart=True))
        state = self.watch.load()
        self.assertTrue(state['armed'])
        self.assertEqual(state['last_attempt'], 500)
        self.assertEqual(state['baseline']['gateway'], self.watch.gateway.return_value)
        self.assertEqual(state['baseline']['app']['pid'], 44)
        self.assertTrue(self.tick()['armed'])
        self.watch.restart_hung.assert_not_called()
        self.watch.guarded_restore.assert_not_called()

    def test_aborted_update_adopts_only_unchanged_app_invocation(self):
        self.arm()
        old = self.restore_snapshot(active_identity(app()), self.watch.gateway.return_value)
        self.watch.gateway.return_value = {'oauth': 'new-one', 'adapter': 'new-two'}
        self.watch.app.return_value = app(pid=44, start=2000)
        self.host.snapshot.return_value = self.restore_snapshot(
            active_identity(self.watch.app.return_value), self.watch.gateway.return_value)
        self.assertFalse(self.watch.adopt_managed_restore(old, managed_restart=False))
        self.watch.app.return_value = app()
        self.host.snapshot.return_value = self.restore_snapshot(
            active_identity(app()), self.watch.gateway.return_value)
        self.assertTrue(self.watch.adopt_managed_restore(old, managed_restart=False))

    def test_managed_restore_never_grants_new_opt_in_or_adopts_revoked_gateway(self):
        self.arm()
        old = self.restore_snapshot(active_identity(app()), self.watch.gateway.return_value)
        self.watch.command('disarm')
        self.assertFalse(self.watch.adopt_managed_restore(old, managed_restart=True))
        self.assertFalse(self.watch.load()['armed'])
        self.arm()
        self.host.snapshot.return_value = self.restore_snapshot(active_identity(app()), self.watch.gateway.return_value)
        self.watch.gateway.return_value = None
        self.assertFalse(self.watch.adopt_managed_restore(old, managed_restart=True))
        self.watch.restart_hung.assert_not_called()
        self.watch.guarded_restore.assert_not_called()

    def test_managed_restore_requires_original_baseline_and_fresh_health(self):
        self.arm()
        old = self.restore_snapshot(active_identity(app()), self.watch.gateway.return_value)
        self.host.snapshot.return_value = self.restore_snapshot(active_identity(app()), self.watch.gateway.return_value)
        wrong = self.restore_snapshot(active_identity(app()), {'oauth': 'other', 'adapter': 'other'})
        self.assertFalse(self.watch.adopt_managed_restore(wrong, managed_restart=True))
        self.fail()
        self.assertFalse(self.watch.adopt_managed_restore(old, managed_restart=True))
        self.assertEqual(self.watch.load()['baseline']['gateway'], old['containers'])
