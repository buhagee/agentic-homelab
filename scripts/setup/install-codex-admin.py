#!/usr/bin/python3
"""Preview, install or revoke the explicit account-wide Codex sudo grant."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('admin_foundation', ROOT / 'scripts/setup/install-codex.py')
foundation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(foundation)
GRANT = Path('/etc/sudoers.d/90-qacey-codex-admin')
IDENTITY = Path('/etc/qacey-codex/installation.json')
VISUDO = '/usr/sbin/visudo'
HEADER = '# Managed by Qacey install-codex-admin.py; account-wide standing root authority.\n'


def account_name():
    foundation.trusted_parents(IDENTITY)
    foundation.trusted(IDENTITY, directory=False)
    record = json.loads(IDENTITY.read_text())
    name = record.get('user', '')
    if (record.get('schema') != 1 or record.get('ready') is not True
            or not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', name)):
        raise ValueError('Invalid or incomplete Codex installation identity.')
    account = pwd.getpwnam(name)
    if (account.pw_uid <= 0 or account.pw_gid <= 0
            or (account.pw_uid, account.pw_gid, account.pw_dir)
            != (record.get('uid'), record.get('gid'), record.get('home'))):
        raise ValueError('Codex account differs from its installation record.')
    return name


def validate(path=None):
    command = [VISUDO, '-c']
    if path is not None:
        command += ['-f', str(path)]
    subprocess.run(command, env=foundation.SYSTEM_ENV, check=True)


def publish(content):
    # Hidden candidates are excluded by sudoers includedir processing.
    with tempfile.NamedTemporaryFile(prefix='.qacey-admin-', dir=GRANT.parent,
                                     delete=False) as candidate:
        temporary = Path(candidate.name)
        try:
            candidate.write(content)
            candidate.flush()
            os.fchmod(candidate.fileno(), 0o440)
            validate(temporary)
            os.replace(temporary, GRANT)
        finally:
            temporary.unlink(missing_ok=True)


def update(name, *, apply=False, revoke=False):
    foundation.trusted_parents(GRANT)
    existing = foundation.trusted(GRANT, directory=False, optional=True)
    content = (HEADER + f'{name} ALL=(ALL:ALL) NOPASSWD: ALL\n').encode()
    previous = GRANT.read_bytes() if existing else None
    if previous is not None and previous != content:
        raise ValueError('Conflicting sudoers file; administrator review required.')
    validate()
    print(('Revoke' if revoke else 'Install') + f' standing sudo for {name} at {GRANT}')
    print('All processes under this account can execute arbitrary root commands.')
    if not apply:
        print('Preview only. Use --apply to change host policy.')
        return
    if revoke:
        GRANT.unlink(missing_ok=True)
        validate()
        return
    publish(content)

    try:
        validate()
    except subprocess.CalledProcessError:
        if previous is None:
            GRANT.unlink()
        else:
            publish(previous)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--revoke', action='store_true')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise PermissionError('Run from the existing administrator terminal through sudo.')
    with foundation.provision_lock():
        update(account_name(), apply=args.apply, revoke=args.revoke)


if __name__ == '__main__':
    main()
