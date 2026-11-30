#!/usr/bin/env python3
"""Prepare native release data for Renovate; never edit privileged probe code.

Usage: refresh-openchamber-release.py [--opencode] MAJOR.MINOR.PATCH
Renovate may have already changed the version field. Always refresh hashes
and lock data from the exact requested upstream assets, not the current pin.
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    'qacey_runtime_release_tools', Path(__file__).with_name('update-native-runtime.py'))
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


def refresh(root, version, *, opencode=False):
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise ValueError('A stable numeric release version is required.')
    assets = root / 'infrastructure/dev-agent'
    release_file = assets / 'release.json'
    release = json.loads(release_file.read_text())
    runtime = assets / 'runtime/openchamber'
    with tempfile.TemporaryDirectory(prefix='qacey-release-refresh-') as raw:
        stage = Path(raw)
        if opencode:
            pins = {}
            for arch in ('x64', 'arm64'):
                url = (f'https://github.com/anomalyco/opencode/releases/download/v{version}/'
                       f'opencode-linux-{arch}.tar.gz')
                archive = stage / f'{arch}.tgz'
                digest = updater.download_file(url, archive)
                updater.install_runtime.extract(archive, stage / arch, 'opencode')
                pins[arch] = {'url': url, 'sha256': digest}
            release['opencode'] = {'version': version, 'assets': pins}
        else:
            url = (f'https://github.com/openchamber/openchamber/releases/download/v{version}/'
                   f'openchamber-web-{version}.tgz')
            archive = stage / 'web.tgz'
            digest = updater.download_file(url, archive)
            payload = stage / 'payload'
            updater.install_runtime.extract(archive, payload, 'openchamber')
            manifest = (payload / 'package.json').read_bytes()
            package = json.loads(manifest)
            if package.get('version') != version or package.get('name') != '@openchamber/web':
                raise ValueError('Release package name or version differs from the requested pin.')
            lock = updater.generate_lockfile(manifest, (runtime / 'package-lock.json').read_bytes())
            release['openchamber'] = dict(version=version, url=url, sha256=digest,
                                         manifest_sha256=hashlib.sha256(manifest).hexdigest(),
                                         lock_sha256=hashlib.sha256(lock).hexdigest())
            (runtime / 'package.json').write_bytes(manifest)
            (runtime / 'package-lock.json').write_bytes(lock)
        release_file.write_text(json.dumps(release, indent=2) + '\n')
    print(f"Prepared native data: OpenChamber {release['openchamber']['version']} / "
          f"OpenCode {release['opencode']['version']}. Compatibility approval is separate.")


def main(argv):
    args = argv[1:]
    opencode = args[:1] == ['--opencode']
    if opencode:
        args = args[1:]
    if len(args) != 1 or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', args[0]):
        raise SystemExit('usage: refresh-openchamber-release.py [--opencode] MAJOR.MINOR.PATCH')
    refresh(ROOT, args[0], opencode=opencode)


if __name__ == '__main__':
    main(sys.argv)
