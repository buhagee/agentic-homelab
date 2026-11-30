"""Deliver durable watchdog transitions from the existing root health timer.

No lifecycle operations, credentials in logs, or SQLite transaction held
while waiting on SMTP. The producer is the independently installed worker.
"""
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import sqlite3
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from send_email import send_email

DATABASE = Path('/var/lib/qacey-dev-deploy/watchdog-incidents.sqlite')
FAILURE_REASONS = {
    'recovering-hung-application': 'Sustained authenticated local transport failures; automatic restart attempted.',
    'recovering-crashed-proxy': 'Application restarted after a crash; guarded proxy repair attempted.',
    'crash-restart-awaiting-authenticated-readiness': 'Systemd restarted the application; authenticated readiness is pending.',
    'app-failed-manual-review': 'Application failed while access was expected; manual review required.',
    'blocked-disarmed-operator-review': 'Watchdog could not safely verify or recover service; recovery is disarmed.',
    'systemd-crash-restart-observed': 'Systemd is handling a failed application invocation.',
    'health-failure-observed': 'Sustained local health failures observed.',
    'unverified-health-no-restart': 'Repeated health verification failures; automatic restart not authorised.',
    'waiting-for-healthy-baseline': 'Unable to establish a healthy baseline after repeated observations.',
}


def private_file(path, uid):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('untrusted watchdog mail state')
    return info


def message(phase, reason, created):
    when = datetime.fromtimestamp(created, timezone.utc).isoformat()
    if phase == 'failed':
        detail = FAILURE_REASONS[reason]
    elif phase == 'recovered':
        detail = {'automatic': 'Automatic recovery succeeded; two authenticated healthy observations confirmed.',
                  'healthy-observations': 'Two authenticated healthy observations confirmed; automatic recovery not established.'}[reason]
    else:
        raise ValueError('unrecognised transition')
    return (f'Qacey OpenChamber watchdog {phase}',
            f'{detail}\nObserved: {when}\n'
            'Local runtime/proxy readiness only; external HTTPS and Private Relay are not attested.\n'
            'Inspect: sudo qacey-dev-deploy watchdog status\n'
            'Journal: sudo journalctl -u qacey-dev-watchdog.service --no-pager')


def drain(path, deliver, *, uid=0):
    # The state directory is root-private. Verify all ancestors and never
    # follow links or trust an operator-provided database path in production.
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
            raise ValueError('untrusted watchdog state parent')
    if stat.S_IMODE(path.parent.lstat().st_mode) != 0o700:
        raise ValueError('watchdog state parent must be private')
    try:
        private_file(path, uid)
    except FileNotFoundError:
        return 0
    lock = path.with_name('watchdog-mail.lock')
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        private_file(lock, uid)
        fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(os.fstat(fd), private_file(lock, uid)) or os.fstat(fd).st_size:
            raise ValueError('invalid watchdog mail lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        with closing(sqlite3.connect(path, timeout=1.0, isolation_level=None)) as db:
            sent = 0
            for _ in range(2):
                row = db.execute('SELECT id,phase,reason,created_utc FROM watchdog_outbox ORDER BY id LIMIT 1').fetchone()
                if row is None:
                    break
                # The SELECT has completed. No database transaction spans SMTP.
                deliver(*message(*row[1:]))
                db.execute('DELETE FROM watchdog_outbox WHERE id=?', (row[0],))
                sent += 1
            return sent
    finally:
        os.close(fd)


def main():
    if os.geteuid() != 0:
        raise PermissionError('root healthcheck required')
    os.umask(0o077)
    # Before the helper refresh/first watchdog observation there is no queue.
    if not DATABASE.exists():
        return 0
    sent = drain(DATABASE, send_email)
    if sent:
        print(f'Watchdog incident mail: delivered {sent} queued transition(s).')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        sys.exit(f'Watchdog incident delivery deferred ({type(exc).__name__}); queue retained.')
