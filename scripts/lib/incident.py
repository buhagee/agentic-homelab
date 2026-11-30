"""Durable Qacey incident transitions and bounded mail delivery.

The state store belongs to the deployment operator. Never log mail payloads
or SMTP errors; a failed delivery remains queued for the next observation.
"""
from contextlib import closing
import argparse
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from send_email import send_email, REQUIRED


def record(db, key, status, detail, now):
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,95}', key) or status not in ('failed', 'healthy', 'unknown'):
        raise ValueError('invalid incident observation')
    row = db.execute('SELECT first_good FROM incidents WHERE key=?', (key,)).fetchone()
    transition = None
    if status == 'failed' and row is None:
        db.execute('INSERT INTO incidents VALUES (?,NULL)', (key,))
        transition = 'failed'
    elif row is not None:
        if status != 'healthy':
            db.execute('UPDATE incidents SET first_good=NULL WHERE key=?', (key,))
        elif row[0] is None or now < row[0]:
            db.execute('UPDATE incidents SET first_good=? WHERE key=?', (now, key))
        elif now - row[0] >= 60:
            db.execute('DELETE FROM incidents WHERE key=?', (key,))
            transition = 'recovered'
    if transition:
        db.execute('INSERT INTO mail(key,subject,detail) VALUES (?,?,?)',
                   (key, f'Qacey {key} {transition}', detail))


def schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS incidents (key TEXT PRIMARY KEY, first_good INTEGER)')
    db.execute('CREATE TABLE IF NOT EXISTS mail (id INTEGER PRIMARY KEY, key TEXT, subject TEXT, detail TEXT)')


def observe_many(path, observations, *, now=None):
    now = int(time.time() if now is None else now)
    with closing(sqlite3.connect(path, timeout=50, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        schema(db)
        for key, status, detail in observations:
            record(db, key, status, detail, now)
        db.commit()


def drain(path, deliver, *, key=None, prefix=None, limit=2):
    if not path.exists():
        return
    with closing(sqlite3.connect(path, timeout=50, isolation_level=None)) as db:
        for _ in range(limit):
            db.execute('BEGIN IMMEDIATE')
            schema(db)
            if key is not None:
                pending = db.execute('SELECT id,subject,detail FROM mail WHERE key=? ORDER BY id LIMIT 1', (key,)).fetchone()
            elif prefix is not None:
                pending = db.execute('SELECT id,subject,detail FROM mail WHERE substr(key,1,?)=? ORDER BY id LIMIT 1',
                                     (len(prefix), prefix)).fetchone()
            else:
                raise ValueError('mail scope required')
            if pending is None:
                db.commit()
                return
            deliver(pending[1:])
            db.execute('DELETE FROM mail WHERE id=?', (pending[0],))
            db.commit()


def observe(path, key, status, detail, deliver, *, now=None):
    observe_many(path, [(key, status, detail)], now=now)
    if deliver is not None:
        drain(path, deliver, key=key)


def oracle_mail_env():
    # Compose parses the existing .env.oracle syntax without executing it as a
    # shell script. Capture its complete environment privately; only pass SMTP
    # fields to the mail helper and never print the output or errors.
    root = Path(__file__).resolve().parents[2]
    output = subprocess.run(
        ['/usr/bin/docker', 'compose', '-f', str(root / 'docker-compose.oracle.yml'),
         '--env-file', str(root / 'versions.env'), '--env-file', str(root / '.env.oracle'),
         'config', '--environment'],
        cwd=root, env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root'},
        text=True, capture_output=True, check=True, timeout=20).stdout
    allowed = {*REQUIRED, 'SMTP_PORT', 'SMTP_USER', 'SMTP_PASSWORD', 'SMTP_ENCRYPTION'}
    return {name: value for line in output.splitlines()
            for name, sep, value in [line.partition('=')] if sep and name in allowed}


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--queue-only', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--batch', action='store_true')
    mode.add_argument('--flush', choices=('home.', 'oracle.'))
    parser.add_argument('values', nargs='*')
    args = parser.parse_args(argv)
    if args.batch:
        if not args.queue_only or not args.values or len(args.values) % 3:
            parser.error('--batch requires --queue-only and complete observation triples')
    elif args.flush:
        if args.queue_only or args.values:
            parser.error('--flush accepts only a mail scope')
    elif len(args.values) != 3:
        parser.error('expected key, status and detail')
    os.umask(0o077)
    directory = Path.home() / '.local/state/qacey-incidents'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('incident state directory must be private')
    path = directory / 'state.sqlite'
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError('incident database must be private')
    if args.batch:
        observe_many(path, zip(args.values[::3], args.values[1::3], args.values[2::3]))
    elif args.flush:
        env = oracle_mail_env() if args.flush == 'oracle.' else os.environ
        drain(path, lambda msg: send_email(*msg, env=env), prefix=args.flush)
    else:
        observe(path, *args.values, None if args.queue_only else lambda msg: send_email(*msg))


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception as exc:
        sys.exit(f'incident state or delivery failed ({type(exc).__name__}); retry on next observation')
