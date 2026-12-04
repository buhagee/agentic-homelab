#!/usr/bin/python3
"""Preview or apply native Codex user approvals without touching credentials."""
import argparse
import os
from pathlib import Path
import re
import stat
import tempfile
import tomllib

SETTINGS = {'approval_policy': 'on-request', 'approvals_reviewer': 'user',
            'sandbox_mode': 'workspace-write'}
RULES = '''# Qacey native administration: request approval for each sudo invocation.
prefix_rule(pattern = ["sudo"], decision = "prompt")
prefix_rule(pattern = ["/usr/bin/sudo"], decision = "prompt")
prefix_rule(pattern = ["/bin/sudo"], decision = "prompt")
'''


def render_config(text):
    original = tomllib.loads(text)
    # Only replace simple top-level assignments. Semantic comparison below rejects
    # complex representations rather than risking edits to unrelated settings.
    table = re.search(r'^\s*\[', text, re.MULTILINE)
    end = table.start() if table else len(text)
    header, remainder = text[:end], text[end:]
    for key in SETTINGS:
        header = re.sub(r'^' + key + r'\s*=.*(?:\n|$)', '', header, flags=re.MULTILINE)
    output = ''.join(f'{key} = "{value}"\n' for key, value in SETTINGS.items()) + header + remainder
    if tomllib.loads(output) != dict(original, **SETTINGS):
        raise ValueError('Complex configuration requires manual review.')
    return output


def checked(path, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022
            or (not directory and info.st_nlink != 1)):
        raise ValueError(f'Unexpected owner, permissions or link at {path}')


def publish(path, text):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fchmod(stream.fileno(), 0o600)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def configure(home, apply=False):
    if home.resolve() != home:
        raise ValueError('Use a real Codex home without symlink ancestors.')
    checked(home, directory=True)
    config = home / 'config.toml'
    old = ''
    if config.exists() or config.is_symlink():
        checked(config)
        old = config.read_text()
    new = render_config(old)
    rules_dir = home / 'rules'
    target = rules_dir / 'qacey-admin.rules'
    if rules_dir.exists() or rules_dir.is_symlink():
        checked(rules_dir, directory=True)
        for path in rules_dir.glob('*.rules'):
            checked(path)
        if target.exists() and target.read_text() != RULES:
            raise ValueError('Existing Qacey approval rules differ; review before replacing.')
    backup = home / 'config.toml.before-qacey-admin'
    if old != new and (backup.exists() or backup.is_symlink()):
        checked(backup)
        if backup.read_text() != old:
            raise ValueError('Existing backup differs; preserve it and review manually.')
    print('Set workspace-write, on-request, user review; add sudo prompt rules.')
    print('Review active profiles, managed policy and other rules in the actual client.')
    if not apply:
        print('Preview only. Use --apply to update this user configuration.')
        return
    if old != new:
        publish(backup, old)
        publish(config, new)
    rules_dir.mkdir(mode=0o700, exist_ok=True)
    publish(target, RULES)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise PermissionError('Run as the development user, without sudo.')
    configure(Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))), args.apply)


if __name__ == '__main__':
    main()
