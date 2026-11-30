"""Fixed host boundaries for the native updater; root never executes user runtimes."""
from contextlib import closing
import grp
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import stat
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

import deployment as core


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Host:
    def __init__(self, policy):
        self.policy = policy
        self.root = core.HOST_ROOT
        self.web = core.load_module('qacey_deployment_web', Path(__file__).with_name('web_config.py'))
        self.records = None
        self.native_secrets = None

    def check_records(self, *, recovery=False):
        paths = ('etc/qacey-codex/installation.json', 'etc/qacey-dev/installation.json',
                 'etc/qacey-dev/web/installation.json')
        records = [core.json_load(self.root / path) for path in paths]
        for record in records:
            if (not isinstance(record, dict) or record.get('schema') != 1
                    or type(record.get('ready')) is not bool or (not recovery and record['ready'] is not True)
                    or any(record.get(k) != self.policy[k] for k in ('user', 'uid', 'gid', 'home'))):
                raise core.Blocked('installation-records-not-ready-or-identity-changed')
        basis, native, gateway = records
        if ((native.get('port'), native.get('node')) != (self.policy['port'], self.policy['node'])
                or gateway.get('settings') != self.policy['gateway']):
            raise core.Blocked('local-selections-changed-reenrol-required')
        self.web.validate_settings(self.policy['gateway'])
        account, group = pwd.getpwnam(self.policy['user']), grp.getgrnam(self.policy['user'])
        if (account.pw_uid != self.policy['uid'] or account.pw_gid != self.policy['gid']
                or account.pw_dir != self.policy['home'] or account.pw_gecos != basis.get('marker')
                or group.gr_gid != self.policy['gid'] or set(group.gr_mem) - {account.pw_name}
                or set(os.getgrouplist(account.pw_name, account.pw_gid)) != {account.pw_gid}
                or any(p.pw_name != account.pw_name and p.pw_gid == account.pw_gid for p in pwd.getpwall())):
            raise core.Blocked('development-account-or-groups-changed')
        home = Path(account.pw_dir)
        core.parents(home)
        info = home.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != account.pw_uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise core.Blocked('development-home-changed')
        locked = core.run(['/usr/bin/passwd', '--status', account.pw_name], 'account-check').stdout.split()
        if locked[:2] != [account.pw_name, 'L']:
            raise core.Blocked('development-password-is-not-locked')
        self.web.verify_files(self.root / 'etc/qacey-dev/web', gateway,
                              pending=gateway['ready'] is not True, upgrade=True)
        self.records = records
        return records

    def credentials(self):
        paths = {'native': self.root / 'etc/qacey-dev/openchamber.env',
                 'oauth': self.root / 'etc/qacey-dev/web/oauth2.env'}
        result = {}
        for name, path in paths.items():
            core.parents(path)
            core.trusted(path, private=True)
            try:
                values = self.web.secret_values(path, name)
            except Exception:
                raise core.Blocked('missing-invalid-or-drifted-service-credentials') from None
            result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            if name == 'native':
                self.native_secrets = values
        return result

    def managed_paths(self):
        result = []
        for directory in ('usr/local/lib/qacey-codex', 'usr/local/lib/qacey-dev', 'usr/local/lib/qacey-dev-web'):
            base = self.root / directory
            core.parents(base)
            core.trusted(base, directory=True)
            for path in base.rglob('*'):
                if path.is_dir() and not path.is_symlink():
                    core.trusted(path, directory=True)
                else:
                    core.trusted(path)
                    result.append(path)
        result.extend(self.root / 'etc/systemd/system' / name for name in core.UNITS)
        result.extend(self.root / 'usr/local/bin' / name for name in ('qacey-codex', 'qacey-dev', 'qacey-dev-web'))
        return result

    def managed_files(self):
        values = {}
        for path in self.managed_paths():
            core.parents(path)
            core.trusted(path)
            values[str(path.relative_to(self.root))] = hashlib.sha256(path.read_bytes()).hexdigest()
        return values

    def verify_managed(self, expected):
        if not expected or self.managed_files() != expected:
            raise core.Blocked('installed-managed-files-drifted-review-and-reenrol')

    def prepare_preview(self, source):
        """Only root-owned renderer/baseline files become readable to the user.

        The private Git source stays private. Candidate sync code is executed with
        the existing UID/GID, without supplementary groups or inherited variables.
        """
        revision = source.name
        if not core.SHA.fullmatch(revision):
            raise core.Blocked('invalid-preview-source')
        stage = self.root / core.LIBRARY / 'preview' / revision
        core.parents(stage, optional=True)
        if not stage.exists():
            stage.mkdir(mode=0o755, parents=True)
        core.trusted(stage, directory=True)
        for directory in (stage.parent, stage):
            directory.chmod(0o755)
        for name in ('sync_config.py', 'mcp_config.py', 'shared/AGENTS.md', 'shared/mcp.json'):
            destination = stage / name
            destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            core.parents(destination)
            destination.parent.chmod(0o755)
            core.atomic(destination, (source / 'infrastructure/dev-agent' / name).read_bytes(), 0o644)
        code = ('import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); '
                'import sync_config; sync_config.sync(Path(sys.argv[2]), Path(sys.argv[1]) / "shared", False)')
        core.run(['/usr/bin/python3', '-I', '-B', '-c', code, str(stage), self.policy['home']],
                 'shared-configuration-preflight', identity=self.policy)
        # Read settings as the development identity. Never read provider files as root.
        code = ('import sys; sys.path.insert(0,"/usr/local/lib/qacey-dev"); '
                'import dev_context; a,r=dev_context.current(); dev_context.check_openchamber_settings(a)')
        core.run(['/usr/bin/python3', '-I', '-B', '-c', code], 'native-settings-preflight', identity=self.policy)

    def preflight(self, source):
        web = core.load_module('qacey_candidate_gateway', source / 'infrastructure/dev-agent/web_config.py')
        files = web.render(self.policy['gateway'], self.policy, web.read_versions(source / 'versions.env'),
                           source / 'infrastructure/dev-agent/web')
        if hashlib.sha256(files[web.ORACLE_ROUTE]).hexdigest() != self.policy['verified_oracle_route']:
            raise core.Blocked('oracle-route-changed-explicit-edge-verification-and-reenrol-required')
        settings = self.root / core.STATE / 'gateway-settings.json'
        core.save(settings, self.policy['gateway'])
        arguments = (
            ('install-codex.py', ['--user', self.policy['user'], '--home', self.policy['home']]),
            ('install-dev-agent.py', ['--port', str(self.policy['port']), '--node', self.policy['node']]),
            ('install-dev-web.py', ['--settings', str(settings)]),
        )
        for name, args in arguments:
            core.run(['/usr/bin/python3', '-I', '-B', str(source / 'scripts/setup' / name), *args],
                     'provision-preflight-' + name[:-3])
        self.prepare_preview(source)
        core.run(['/usr/local/bin/qacey-dev-web', 'check'], 'gateway-preflight')

    def unit(self, name):
        properties = ('LoadState,ActiveState,SubState,UnitFileState,MainPID,ControlGroup,'
                      'ExecMainStartTimestampMonotonic,FragmentPath,User,Group,DropInPaths')
        raw = core.run(['/usr/bin/systemctl', 'show', '--no-pager', '--property=' + properties, name],
                       'unit-inspection').stdout
        values = {}
        for line in raw.splitlines():
            key, separator, value = line.partition('=')
            if not separator or key in values:
                raise core.Blocked('unexpected-systemd-inspection')
            values[key] = value
        if (values.get('LoadState') != 'loaded' or values.get('UnitFileState') in ('masked', 'masked-runtime')
                or values.get('FragmentPath') != '/etc/systemd/system/' + name or values.get('DropInPaths')):
            raise core.Blocked('unmanaged-masked-or-shadowed-native-unit')
        active = values.get('ActiveState')
        if active not in ('active', 'inactive') or values.get('SubState') not in ('running', 'listening', 'dead', 'exited'):
            raise core.Blocked('native-unit-failed-or-transitional')
        if name in (core.APP, core.TMUX, core.CODEX, core.PROXY) and (
                values.get('User') != self.policy['user'] or values.get('Group') != self.policy['user']):
            raise core.Blocked('native-service-identity-changed')
        # Sockets have no service process properties; systemctl normally omits
        # them rather than printing MainPID=0.
        pid = values.get('MainPID', '0' if name == core.SOCKET else '')
        start = values.get('ExecMainStartTimestampMonotonic', '0' if name == core.SOCKET else '')
        if not pid.isdigit() or (start and not start.isdigit()):
            raise core.Blocked('unexpected-systemd-process-identity')
        return dict(active=active == 'active', sub=values['SubState'], enabled=values.get('UnitFileState'),
                    pid=int(pid), start=start, cgroup=values.get('ControlGroup', ''))

    def docker(self, args, label='gateway-inspection'):
        return core.run([*self.web.DOCKER, *args], label).stdout

    def containers(self):
        ids = self.docker(['container', 'ls', '--all', '--filter', 'label=com.docker.compose.project=qacey-dev-web',
                           '--format', '{{.ID}}']).splitlines()
        if any(not re.fullmatch(r'[a-f0-9]{12,64}', value) for value in ids):
            raise core.Blocked('unexpected-gateway-container-id')
        result = {}
        # Inspect only selected nonsecret fields; full Docker inspect includes env secrets.
        # Docker's typed inspect result uses ID. Id selects the raw JSON
        # fallback, where State.Health is absent on containers without a check.
        template = ('{"id":{{json .ID}},"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
                    '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
                    '"status":{{json .State.Status}},"running":{{json .State.Running}},'
                    '"paused":{{json .State.Paused}},"image":{{json .Config.Image}},'
                    '"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},'
                    '"networks":{{json .NetworkSettings.Networks}}}')
        for identifier in ids:
            value = json.loads(self.docker(['container', 'inspect', '--format', template, identifier]))
            service = value.get('service')
            if (value.get('project') != 'qacey-dev-web' or service not in ('oauth', 'adapter')
                    or service in result or value.get('paused') is not False
                    or value.get('status') not in ('running', 'exited', 'created')
                    or value.get('health') not in (None, 'healthy')
                    or type(value.get('running')) is not bool):
                raise core.Blocked('partial-or-unhealthy-gateway-needs-review')
            result[service] = value
        if result and (set(result) != {'oauth', 'adapter'} or len({v['running'] for v in result.values()}) != 1):
            raise core.Blocked('partial-gateway-needs-review')
        return result

    def snapshot(self, *, ingress_closed=False):
        units = {name: self.unit(name) for name in core.UNITS}
        containers = self.containers()
        gateway_active = bool(containers and containers['oauth']['running'])
        if gateway_active and (not units[core.APP]['active'] or not units[core.SOCKET]['active']):
            raise core.Blocked('active-gateway-prerequisites-inconsistent')
        if units[core.SOCKET]['active'] and not units[core.APP]['active']:
            raise core.Blocked('proxy-without-active-application')
        return dict(units=units, gateway_active=gateway_active,
                    containers={name: value['id'] for name, value in containers.items()})

    def process_identity(self, snapshot):
        app = snapshot['units'][core.APP]
        boot = (self.root / 'proc/sys/kernel/random/boot_id').read_text().strip()
        return [boot, app['active'], app['pid'], app['start'], app['cgroup']]

    def user_process_activity(self, snapshot):
        managed_tmux = snapshot['units'][core.TMUX]['pid']
        for entry in (self.root / 'proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                status = (entry / 'status').read_text()
                uid = next(line for line in status.splitlines() if line.startswith('Uid:')).split()[1]
                if int(uid) != self.policy['uid']:
                    continue
                executable = os.readlink(entry / 'exe').removesuffix(' (deleted)')
                args = (entry / 'cmdline').read_bytes().split(b'\0')
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (OSError, ValueError, StopIteration):
                return {'state': 'unknown', 'reason': 'development-process-inspection-unavailable'}
            if Path(executable).name in ('codex', 'codex-rs') or b'_codex-run' in args:
                return {'state': 'busy', 'reason': 'codex-process-active'}
            if Path(executable).name == 'tmux' and int(entry.name) != managed_tmux:
                return {'state': 'busy', 'reason': 'additional-tmux-process-active'}
            runtime = str(Path(self.policy['home']) / '.local/share/qacey-dev/runtime') + '/'
            texts = [argument.decode('utf-8', errors='replace') for argument in args]
            opencode = executable.startswith(runtime + 'opencode-') and Path(executable).name == 'opencode'
            chamber = any(argument.startswith(runtime + 'openchamber-') and argument.endswith('/build/bin/cli.js')
                          for argument in texts)
            launching = '/usr/local/lib/qacey-dev/qacey-dev.py' in texts and 'openchamber' in texts
            if opencode or chamber or launching:
                # A supported foreground client also owns native config/runtime.
                # Exempt only the active systemd service's actual cgroup; managed
                # OpenCode uses a detached process group, so ancestry is inadequate.
                app = snapshot['units'][core.APP]
                try:
                    groups = [line.split(':', 2)[2] for line in (entry / 'cgroup').read_text().splitlines()
                              if line.startswith('0::') or ':name=systemd:' in line]
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    return {'state': 'unknown', 'reason': 'native-process-cgroup-unavailable'}
                if not groups:
                    return {'state': 'unknown', 'reason': 'native-process-cgroup-unavailable'}
                if (not app['active'] or not app['cgroup'] or not all(
                        group == app['cgroup'] or group.startswith(app['cgroup'] + '/') for group in groups)):
                    return {'state': 'busy', 'reason': 'foreground-native-client-active'}
        if snapshot['units'][core.TMUX]['active']:
            result = core.run(['/usr/bin/tmux', '-N', '-S', '/run/qacey-codex-tmux/server.sock',
                               'list-sessions', '-F', '#{session_id}'], 'tmux-activity',
                              identity=self.policy, check=False)
            if result.returncode:
                return {'state': 'unknown', 'reason': 'tmux-activity-unavailable'}
            if result.stdout.strip():
                return {'state': 'busy', 'reason': 'tmux-session-active'}
        return {'state': 'idle', 'reason': 'no-codex-or-tmux-work'}

    def listener_owned(self, port, role):
        if role not in ('openchamber', 'opencode') or type(port) is not int or not 1024 <= port <= 65535:
            return False
        try:
            before = self.unit(core.APP)
            if not before['active'] or before['pid'] <= 0 or not before['cgroup'].startswith('/'):
                return False
            inodes = set()
            for name, loopback in (('tcp', '0100007F'), ('tcp6', '00000000000000000000000001000000')):
                for line in (self.root / 'proc/net' / name).read_text().splitlines()[1:]:
                    fields = line.split()
                    address, raw_port = fields[1].split(':')
                    if fields[3] != '0A' or int(raw_port, 16) != port:
                        continue
                    if address != loopback or int(fields[7]) != self.policy['uid']:
                        return False
                    inodes.add(fields[9])
            if not inodes:
                return False
            found = set()
            for entry in (self.root / 'proc').iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    owned = {os.readlink(fd)[8:-1] for fd in (entry / 'fd').iterdir()
                             if os.readlink(fd).startswith('socket:[')} & inodes
                    if not owned:
                        continue
                    status = (entry / 'status').read_text()
                    uid = int(next(line for line in status.splitlines() if line.startswith('Uid:')).split()[1])
                    groups = [line.split(':', 2)[2] for line in (entry / 'cgroup').read_text().splitlines()
                              if line.startswith('0::') or ':name=systemd:' in line]
                    if uid != self.policy['uid'] or not groups or not all(
                            g == before['cgroup'] or g.startswith(before['cgroup'] + '/') for g in groups):
                        return False
                    found.update(owned)
                except (FileNotFoundError, ProcessLookupError):
                    continue
            return found == inodes and self.unit(core.APP) == before
        except Exception:
            return False

    def probe(self, *, health_only=False, budget=30.0):
        from deployment_probe import probe
        native = self.records[1]
        if native.get('ready') is not True:
            return {'state': 'unknown', 'reason': 'native-record-incomplete'}
        self.credentials()
        return probe(port=self.policy['port'], expected_openchamber=native['openchamber_version'],
                     expected_opencode=native['opencode_version'],
                     expected_binary=str(Path(self.policy['home']) / '.local/share/qacey-dev/runtime' /
                                         ('opencode-' + native['opencode_version']) / 'opencode'),
                     ui_password=self.native_secrets['OPENCHAMBER_UI_PASSWORD'],
                     backend_password=self.native_secrets['OPENCODE_PASSWORD'],
                     validate_listener=self.listener_owned, health_only=health_only, budget=budget)

    def activity(self, snapshot, *, recovery=False):
        if snapshot['units'][core.CODEX]['active']:
            return {'state': 'busy', 'reason': 'experimental-codex-service-active'}
        activity = self.user_process_activity(snapshot)
        if activity['state'] != 'idle':
            return activity
        if snapshot['units'][core.APP]['active']:
            return self.probe()
        return {'state': 'idle', 'reason': 'application-stopped'}

    def systemctl(self, action, unit=None):
        if unit == core.TMUX or action not in ('start', 'stop', 'daemon-reload'):
            raise core.Blocked('forbidden-native-lifecycle-operation')
        core.run(['/usr/bin/systemctl', action, *([unit] if unit else [])], 'native-' + action)

    def close_ingress(self, original):
        # Revocation works without valid credentials/configuration and does not
        # need a child gateway lock held across provisioner calls.
        ids = self.docker(['container', 'ls', '--filter', 'label=com.docker.compose.project=qacey-dev-web',
                           '--format', '{{.ID}}']).splitlines()
        if any(not re.fullmatch(r'[a-f0-9]{12,64}', value) for value in ids):
            raise core.Blocked('unexpected-gateway-container-id')
        if ids:
            self.docker(['container', 'stop', '--time', '10', *ids], 'gateway-close')
        # Stop socket and forwarder explicitly; never depend on app BindsTo timing.
        for name in (core.SOCKET, core.PROXY):
            self.systemctl('stop', name)

    def stop_app(self, current):
        if current['units'][core.APP]['active']:
            self.systemctl('stop', core.APP)

    def publish(self, source):
        settings = self.root / core.STATE / 'gateway-settings.json'
        core.save(settings, self.policy['gateway'])
        for name, args in (
            ('install-codex.py', ['--user', self.policy['user'], '--home', self.policy['home']]),
            ('install-dev-agent.py', ['--port', str(self.policy['port']), '--node', self.policy['node']]),
            ('install-dev-web.py', ['--settings', str(settings)]),
        ):
            core.run(['/usr/bin/python3', '-I', '-B', str(source / 'scripts/setup' / name), *args, '--apply'],
                     'publish-' + name[:-3])
        self.check_records()

    def install_runtime_and_sync(self):
        for command, label in ((['/usr/local/bin/qacey-dev', 'install-runtime', '--apply'], 'native-runtime'),
                               (['/usr/local/bin/qacey-dev', 'sync', '--apply'], 'shared-configuration')):
            core.run(command, label, identity=self.policy, timeout=1800)

    def reload_units(self):
        self.systemctl('daemon-reload')

    def restore_app(self, original):
        current = self.unit(core.APP)
        if original['units'][core.APP]['active'] and not current['active']:
            self.systemctl('start', core.APP)
        elif not original['units'][core.APP]['active'] and current['active']:
            raise core.Blocked('originally-stopped-application-is-active')

    def health(self, original):
        self.check_records()
        self.credentials()
        # Verify native version and selected binary as the user, even when stopped.
        code = ('import sys; sys.path.insert(0,"/usr/local/lib/qacey-dev"); '
                'import dev_context, install_runtime; a,r=dev_context.current(); '
                's=dev_context.runtime_selection(a,r); '
                'install_runtime.verify(s["opencode"].parent,"opencode",r["opencode_version"],s["node"],a.environment(),a.home); '
                'install_runtime.verify(s["openchamber"],"openchamber",r["openchamber_version"],s["node"],a.environment(),a.home)')
        core.run(['/usr/bin/python3', '-I', '-B', '-c', code], 'native-version-and-selection', identity=self.policy)
        if original['units'][core.APP]['active']:
            # Type=simple reports active before Node and its managed backend are
            # ready. This bounded startup wait is separate from the cross-timer
            # idle gate; every attempt repeats independent listener ownership.
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                result = self.probe(health_only=True, budget=min(10.0, max(0.1, deadline - time.monotonic())))
                if result['state'] == 'healthy':
                    break
                time.sleep(min(1.0, max(0, deadline - time.monotonic())))
            else:
                raise core.Blocked('application-health-not-ready-fix-forward-required')

    def protected_socket(self):
        path = self.root / 'run/qacey-dev-proxy/backend.sock'
        core.parents(path)
        info = path.lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != self.policy['uid']
                or info.st_gid != self.policy['gid'] or stat.S_IMODE(info.st_mode) != 0o600):
            raise core.Blocked('unprotected-native-proxy-socket')

    def restore_ingress(self, original):
        for name in (core.SOCKET, core.PROXY):
            if original['units'][name]['active']:
                self.systemctl('start', name)
        if original['units'][core.SOCKET]['active']:
            self.protected_socket()
        if original['gateway_active']:
            core.run(['/usr/local/bin/qacey-dev-web', 'start', '--verified-oracle-route',
                      self.policy['verified_oracle_route']], 'gateway-restore', timeout=180)

    def gateway_readiness(self, containers):
        versions = self.web.read_versions(self.root / 'etc/qacey-dev/web/versions.env')
        images = {'oauth': 'quay.io/oauth2-proxy/oauth2-proxy:' + versions['OAUTH2_PROXY_VERSION'],
                  'adapter': 'caddy:' + versions['CADDY_VERSION']}
        opener = build_opener(ProxyHandler({}), NoRedirect())
        for name, value in containers.items():
            if not value['running'] or value['image'] != images[name]:
                raise core.Blocked('gateway-image-or-running-state-mismatch')
            addresses = [network.get('IPAddress') for network in value['networks'].values() if network.get('IPAddress')]
            if not addresses or any(not ipaddress.ip_address(address).is_private for address in addresses):
                raise core.Blocked('gateway-network-inspection-failed')
            # The adapter's wrong-host check proves readiness without opening a
            # backend socket or activating an originally dormant proxy service.
            port, path, expected = (4180, '/ping', 200) if name == 'oauth' else (8080, '/health', 421)
            request = Request('http://' + addresses[0] + ':' + str(port) + path,
                              headers={'Host': 'qacey-deploy-readiness.invalid'})
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    with opener.open(request, timeout=min(3, max(0.1, deadline - time.monotonic()))) as response:
                        actual = response.status
                except HTTPError as response:
                    actual = response.code
                    response.close()
                except Exception:
                    actual = None
                if actual == expected:
                    break
                time.sleep(min(1.0, max(0, deadline - time.monotonic())))
            else:
                raise core.Blocked('gateway-not-ready-fix-forward-required')

    def refresh_watchdog_after_restore(self, original, *, managed_restart):
        # The caller owns the deployment lock and has restored the recorded
        # ingress. Baseline adoption is observational, not lifecycle authority.
        # A notification/state/probe failure must not roll back a valid update.
        try:
            watch = Watchdog(self.policy, self)
            if core.trusted(watch.path, optional=True, private=True) is not None:
                watch.adopt_managed_restore(original, managed_restart=managed_restart)
        except Exception as exc:
            print('Native watchdog: managed baseline not adopted (' + type(exc).__name__ + ').',
                  file=sys.stderr)

    def verify_restored(self, original):
        current = self.snapshot()
        for name in core.UNITS:
            before, after = original['units'][name], current['units'][name]
            if before['enabled'] != after['enabled']:
                raise core.Blocked('native-unit-enablement-changed')
            # Socket activation may naturally start its forwarder after ingress
            # reopens. The updater itself starts only a previously active proxy.
            dormant_proxy = name == core.PROXY and not before['active'] and original['units'][core.SOCKET]['active']
            if before['active'] != after['active'] and not dormant_proxy:
                raise core.Blocked('native-unit-active-state-mismatch')
        if current['gateway_active'] != original['gateway_active']:
            raise core.Blocked('gateway-active-state-mismatch')
        if original['units'][core.SOCKET]['active']:
            self.protected_socket()
        if original['gateway_active']:
            self.gateway_readiness(self.containers())



# Independent supervision uses the same root-owned updater, verified records and
# native lock. It does not run from a coding account or user-owned checkout.
WATCHDOG_STATE = 'watchdog.json'
GUARD = 'run/qacey-dev-proxy-restore.guard'
STOP_RECEIPT = 'run/qacey-dev-proxy-stop.json'
RECOVERY_COOLDOWN = 1800
SAMPLE_SPACING = 50
FAILURE_WINDOW = 600
CRASH_RESULTS = {'exit-code', 'signal', 'core-dump', 'watchdog', 'timeout', 'oom-kill'}


def parse_watchdog_app(raw, policy):
    values = {}
    for line in raw.splitlines():
        key, sep, value = line.partition('=')
        if not sep or key in values:
            raise core.Blocked('watchdog-systemd-inspection-invalid')
        values[key] = value
    if (values.get('LoadState') != 'loaded'
            or values.get('FragmentPath') != '/etc/systemd/system/' + core.APP
            or values.get('DropInPaths') or values.get('User') != policy['user']
            or values.get('Group') != policy['user']
            or values.get('UnitFileState') in ('masked', 'masked-runtime')):
        raise core.Blocked('watchdog-unmanaged-application')
    for key in ('MainPID', 'ExecMainStartTimestampMonotonic', 'NRestarts'):
        if not values.get(key, '').isdigit():
            raise core.Blocked('watchdog-systemd-inspection-invalid')
    return dict(active=values.get('ActiveState'), sub=values.get('SubState'),
                pid=int(values['MainPID']), start=int(values['ExecMainStartTimestampMonotonic']),
                restarts=int(values['NRestarts']), result=values.get('Result'),
                invocation=values.get('InvocationID', ''))


def active_identity(app):
    if (app['active'] != 'active' or app['sub'] != 'running' or app['pid'] <= 0
            or app['start'] <= 0 or not re.fullmatch(r'[0-9a-f]{32}', app['invocation'])):
        return None
    return {key: app[key] for key in ('pid', 'start', 'restarts', 'invocation')}


def crash_receipt_matches(receipt, baseline, current, boot, now):
    if not isinstance(receipt, dict) or not isinstance(baseline, dict):
        return False
    try:
        stopped = receipt['app']
        old = baseline['app']
        return (receipt['boot'] == baseline['boot'] == boot
                and baseline['when'] < receipt['when'] <= now
                and now - receipt['when'] <= FAILURE_WINDOW
                and stopped['start'] == old['start']
                and stopped['pid'] == 0
                and stopped['result'] in CRASH_RESULTS
                and (stopped['active'] == 'failed'
                     or (stopped['active'], stopped['sub']) == ('activating', 'auto-restart'))
                and current['start'] != old['start']
                and current['restarts'] > old['restarts'])
    except (KeyError, TypeError, ValueError):
        return False


WATCHDOG_INCIDENTS = 'watchdog-incidents.sqlite'
WATCHDOG_HEALTHY = {'monitor-healthy', 'armed-healthy', 'recovered-healthy'}
WATCHDOG_CONFIRMED = {'recovering-hung-application', 'recovering-crashed-proxy',
                      'crash-restart-awaiting-authenticated-readiness',
                      'app-failed-manual-review', 'blocked-disarmed-operator-review',
                      'systemd-crash-restart-observed'}
WATCHDOG_SUSPECT = {'health-failure-observed', 'unverified-health-no-restart',
                    'waiting-for-healthy-baseline'}


def observe_watchdog_incident(path, status, *, boot, now, armed, utc=None):
    """Persist transitions and outbound mail together; never perform SMTP here."""
    core.parents(path)
    core.trusted(path.parent, directory=True, private=True)
    if core.trusted(path, optional=True, private=True) is None:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    core.trusted(path, private=True)
    with closing(sqlite3.connect(path, timeout=1.0, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS watchdog_lifecycle '
                   '(id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS watchdog_outbox '
                   '(id INTEGER PRIMARY KEY AUTOINCREMENT, phase TEXT NOT NULL, '
                   'reason TEXT NOT NULL, created_utc INTEGER NOT NULL)')
        row = db.execute('SELECT payload FROM watchdog_lifecycle WHERE id=1').fetchone()
        state = (json.loads(row[0]) if row else
                 dict(open=False, boot=boot, good_since=None, bad_count=0,
                      last_bad=None, automatic=False))
        if state['boot'] != boot:
            state.update(boot=boot, good_since=None, bad_count=0, last_bad=None)
        event = None
        if status in WATCHDOG_CONFIRMED:
            state.update(good_since=None, bad_count=0, last_bad=None)
            if not state['open']:
                state.update(open=True, automatic=False)
                event = ('failed', status)
        elif status in WATCHDOG_SUSPECT and armed:
            state['good_since'] = None
            last = state['last_bad']
            if last is None or now < last or now - last > FAILURE_WINDOW:
                state.update(bad_count=1, last_bad=now)
            elif now - last >= SAMPLE_SPACING:
                state.update(bad_count=min(3, state['bad_count'] + 1), last_bad=now)
            if state['bad_count'] >= 3 and not state['open']:
                state.update(open=True, automatic=False)
                event = ('failed', status)
        elif status in WATCHDOG_HEALTHY:
            state.update(bad_count=0, last_bad=None)
            if state['open']:
                if status == 'recovered-healthy':
                    state['automatic'] = True
                first = state['good_since']
                if first is None or now < first or now - first > FAILURE_WINDOW:
                    state['good_since'] = now
                elif now - first >= 60:
                    event = ('recovered', 'automatic' if state['automatic'] else 'healthy-observations')
                    state.update(open=False, good_since=None, automatic=False)
        elif status == 'waiting-for-spaced-health-sample':
            # A too-early sample is neither a new failure nor recovery.
            state['good_since'] = None
        else:
            # Disarm, maintenance, intentional/ambiguous stops and lock-busy
            # checks do not open or close an incident.
            state.update(good_since=None, bad_count=0, last_bad=None)
        if event:
            db.execute('INSERT INTO watchdog_outbox(phase,reason,created_utc) VALUES (?,?,?)',
                       (*event, int(time.time() if utc is None else utc)))
        db.execute('INSERT INTO watchdog_lifecycle VALUES (1,?) '
                   'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                   (json.dumps(state, sort_keys=True),))
        db.commit()


class Watchdog:
    """Opt-in recovery, fail closed on uncertain state, never start a stopped app.

    The explicit operator maintenance protocol is mandatory: disarm before
    raw unit/container stops, or use the gateway stop command to revoke browser
    access. A socket stop simultaneous with an app crash cannot by itself
    distinguish the operator's intent. A failed or interrupted recovery is
    latched disarmed; the ordinary systemd crash restart policy is unchanged.
    """
    def __init__(self, policy, host, *, clock=time.monotonic):
        self.policy = policy
        self.host = host
        self.root = core.HOST_ROOT
        self.path = self.root / core.STATE / WATCHDOG_STATE
        self.guard = self.root / GUARD
        self.receipt = self.root / STOP_RECEIPT
        self.clock = clock

    def boot(self):
        return (self.root / 'proc/sys/kernel/random/boot_id').read_text().strip()

    def app(self):
        fields = ('LoadState,UnitFileState,FragmentPath,DropInPaths,User,Group,ActiveState,SubState,'
                  'MainPID,ExecMainStartTimestampMonotonic,NRestarts,Result,InvocationID')
        raw = core.run(['/usr/bin/systemctl', 'show', '--no-pager', '-p', fields, core.APP],
                       'watchdog-app-inspection', timeout=10).stdout
        return parse_watchdog_app(raw, self.policy)

    def load(self):
        default = dict(schema=1, armed=False, boot=None, baseline=None, failures=0,
                       first_failure=None, last_failure=None, last_attempt=None, status='disarmed')
        core.parents(self.path)
        if core.trusted(self.path, optional=True, private=True) is None:
            return default
        state = core.json_load(self.path, private=True)
        if (not isinstance(state, dict) or set(state) != set(default) or state['schema'] != 1
                or type(state['armed']) is not bool or type(state['failures']) is not int
                or not 0 <= state['failures'] <= 3
                or state['baseline'] is not None and not isinstance(state['baseline'], dict)
                or any(state[key] is not None and type(state[key]) not in (int, float)
                       for key in ('first_failure', 'last_failure', 'last_attempt'))):
            raise core.Blocked('watchdog-state-invalid')
        return state

    def persist(self, state, status):
        state['status'] = status
        core.save(self.path, state)
        print('Native watchdog: ' + status + '.')
        # Mail I/O is outside the recovery lock and service. An unavailable
        # incident store cannot disable otherwise-valid service recovery.
        try:
            observe_watchdog_incident(self.path.with_name(WATCHDOG_INCIDENTS), status,
                                      boot=self.boot(), now=self.clock(), armed=state['armed'])
        except Exception as exc:
            print('Native watchdog: incident recording failed (' + type(exc).__name__ + ').',
                  file=sys.stderr)

    @staticmethod
    def clear_failures(state):
        state.update(failures=0, first_failure=None, last_failure=None)

    def record_socket_stop(self):
        # Never wait for the deployment lock from a systemd lifecycle hook.
        # The root-owned receipt records facts, not inferred user intent.
        core.save(self.receipt, dict(boot=self.boot(), when=self.clock(), app=self.app()))

    def admit_guarded_socket(self):
        # The socket's ExecStartPre runs this while the parent holds the locks.
        # No app start, secret read, state mutation or network request here.
        expected = core.json_load(self.guard, private=True)
        if expected != dict(boot=self.boot(), app=active_identity(self.app())) or expected.get('app') is None:
            raise core.Blocked('guarded-proxy-application-changed')

    def verify(self, deployment):
        self.host.check_records()
        self.host.verify_managed(deployment['managed_files'])
        # Recovery is never enabled against an old unit/worker combination.
        app = self.root / 'etc/systemd/system' / core.APP
        socket = self.root / 'etc/systemd/system' / core.SOCKET
        if ('ConditionPathExists=!/run/qacey-dev-proxy-restore.guard' not in app.read_text()
                or 'proxy-admission' not in socket.read_text()
                or 'proxy-stopped' not in socket.read_text()):
            raise core.Blocked('watchdog-managed-units-not-deployed')

    def gateway(self):
        containers = self.host.containers()
        return {name: value['id'] for name, value in containers.items()} if (
            set(containers) == {'oauth', 'adapter'} and all(value['running'] for value in containers.values())) else None

    def healthy(self):
        return self.host.probe(health_only=True, budget=12.0)

    def snapshot(self, identity, gateway):
        return dict(boot=self.boot(), when=self.clock(), app=identity, gateway=gateway)

    def adopt_managed_restore(self, original, *, managed_restart):
        """Transfer only an existing verified opt-in to an explicitly restored gateway.

        Called under the native deployment lock, not from ordinary sampling.
        A manual container replacement, revocation, disarm, failed health
        observation or changed boot never supplies authority to this method.
        """
        state = self.load()
        baseline = state['baseline']
        before = original['units'][core.APP]
        old_gateway = original['containers']
        if (not state['armed'] or state['failures'] or state['status'] not in ('armed-healthy', 'recovered-healthy')
                or not baseline or state['boot'] != self.boot() or baseline['boot'] != state['boot']
                or not original['gateway_active'] or not before['active']
                or not original['units'][core.SOCKET]['active']
                or baseline['gateway'] != old_gateway
                or baseline['app']['pid'] != before['pid']
                or str(baseline['app']['start']) != str(before['start'])):
            return False
        with self.host.web.gateway_lock(self.root):
            self.host.check_records()
            current = self.host.snapshot()
            identity = active_identity(self.app())
            gateway = self.gateway()
            after = current['units'][core.APP]
            if (not identity or not gateway or not current['gateway_active']
                    or not current['units'][core.SOCKET]['active']
                    or gateway != current['containers']
                    or identity['pid'] != after['pid'] or str(identity['start']) != str(after['start'])
                    or (not managed_restart and identity != baseline['app'])):
                return False
            self.host.protected_socket()
            if (self.healthy()['state'] != 'healthy' or active_identity(self.app()) != identity
                    or self.gateway() != gateway or self.boot() != state['boot']
                    or not self.host.unit(core.SOCKET)['active']):
                return False
            self.host.protected_socket()
            state['baseline'] = self.snapshot(identity, gateway)
            self.clear_failures(state)
            self.persist(state, 'armed-healthy')
            return True

    def stop_socket(self):
        core.run(['/usr/bin/systemctl', '--job-mode=fail', 'stop', core.SOCKET],
                 'watchdog-close-proxy', timeout=45)
        if self.host.unit(core.SOCKET)['active']:
            raise core.Blocked('watchdog-proxy-did-not-stop')

    def guarded_restore(self, identity, gateway):
        # BindsTo is retained. While the guard exists, the app unit's
        # ConditionPathExists prevents a new app start, and socket admission
        # checks the exact already-active invocation. No ignore-dependencies.
        if (identity is None or self.gateway() != gateway or not gateway
                or active_identity(self.app()) != identity
                or self.host.unit(core.SOCKET)['active']):
            raise core.Blocked('watchdog-proxy-intent-or-invocation-changed')
        if core.trusted(self.guard, optional=True, private=True) is not None:
            raise core.Blocked('watchdog-stale-start-guard-review-required')
        core.save(self.guard, dict(boot=self.boot(), app=identity))
        try:
            self.admit_guarded_socket()
            core.run(['/usr/bin/systemctl', '--job-mode=fail', 'start', core.SOCKET],
                     'watchdog-restore-proxy', timeout=35)
            if not self.host.unit(core.SOCKET)['active']:
                raise core.Blocked('watchdog-proxy-not-active')
            self.host.protected_socket()
            if (active_identity(self.app()) != identity or self.gateway() != gateway
                    or self.healthy()['state'] != 'healthy'):
                raise core.Blocked('watchdog-proxy-postcheck-failed')
        except Exception:
            # Do not remove the start guard if a timed-out start may still be
            # queued. Close the socket first; if that also fails, preserve the
            # guard for operator review. The watchdog was already disarmed.
            self.stop_socket()
            self.guard.unlink()
            raise
        self.guard.unlink()

    def restart_hung(self, identity, gateway):
        self.stop_socket()
        if active_identity(self.app()) != identity or self.gateway() != gateway:
            raise core.Blocked('watchdog-restart-intent-or-invocation-changed')
        # try-restart cannot start an inactive unit. A concurrent conflicting
        # systemd job must fail, never be replaced by a watchdog operation.
        core.run(['/usr/bin/systemctl', '--job-mode=fail', 'try-restart', core.APP],
                 'watchdog-restart-active-app', timeout=80)
        deadline = self.clock() + 60
        while self.clock() < deadline:
            app = self.app()
            current = active_identity(app)
            if app['active'] in ('inactive', 'failed'):
                break
            if current and current != identity and self.healthy()['state'] == 'healthy':
                self.guarded_restore(current, gateway)
                return current
            time.sleep(2)
        raise core.Blocked('watchdog-app-not-ready-manual-recovery-required')

    def install(self, deployment):
        if deployment['transaction'] is not None or not deployment['applied_revision']:
            raise core.Blocked('watchdog-install-requires-complete-native-deployment')
        self.verify(deployment)
        source = core.Source(self.policy).checkout(deployment['applied_revision'], recovery=True)
        for name in ('qacey-dev-watchdog.service', 'qacey-dev-watchdog.timer'):
            original = source / 'infrastructure/dev-agent' / name
            core.parents(original)
            core.trusted(original)
            destination = self.root / 'etc/systemd/system' / name
            data = original.read_bytes()
            existing = core.trusted(destination, optional=True)
            if existing is not None and destination.read_bytes() != data:
                raise core.Blocked('watchdog-unit-drift-review-required')
            if existing is None:
                core.atomic(destination, data, 0o644)
        core.run(['/usr/bin/systemctl', 'daemon-reload'], 'watchdog-install-reload', timeout=20)
        print('Native watchdog: units installed; timer not enabled.')

    def command(self, operation):
        deployment = core.load_state()
        state = self.load()
        if operation == 'disarm':
            state['armed'] = False
            state['baseline'] = None
            self.clear_failures(state)
            self.persist(state, 'disarmed')
            return
        if operation == 'install':
            self.install(deployment)
            return
        if deployment['paused'] or deployment['transaction'] is not None:
            if operation == 'arm':
                raise core.Blocked('watchdog-arm-requires-unpaused-complete-deployment')
            state['baseline'] = None
            self.clear_failures(state)
            self.persist(state, 'maintenance-no-recovery')
            return
        if state['boot'] != self.boot():
            state.update(boot=self.boot(), baseline=None, last_attempt=None)
            self.clear_failures(state)
        try:
            self.verify(deployment)
            if core.trusted(self.guard, optional=True, private=True) is not None:
                raise core.Blocked('watchdog-stale-start-guard-review-required')
            # The normal gateway stop/start command shares this lock, so a
            # revocation cannot be overwritten by a watchdog restore.
            with self.host.web.gateway_lock(self.root):
                self.sample(state, arm=operation == 'arm')
        except Exception:
            state['armed'] = False
            state['baseline'] = None
            self.clear_failures(state)
            self.persist(state, 'blocked-disarmed-operator-review')
            raise

    def sample(self, state, *, arm=False):
        app = self.app()
        identity = active_identity(app)
        if not identity and app['active'] in ('activating', 'deactivating') and not arm:
            # Systemd already owns crash restart and stop jobs. Do not race
            # them or discard the previous healthy invocation's evidence.
            self.clear_failures(state)
            crash = (state['armed'] and state['baseline']
                     and app['result'] in CRASH_RESULTS
                     and app['sub'] == 'auto-restart')
            self.persist(state, 'systemd-crash-restart-observed' if crash
                         else 'systemd-transition-no-recovery')
            return
        gateway = self.gateway()
        if not identity or not gateway:
            if arm:
                raise core.Blocked('watchdog-arm-requires-live-app-and-gateway')
            failed = state['armed'] and gateway and app['active'] == 'failed'
            state['armed'] = False
            state['baseline'] = None
            self.clear_failures(state)
            self.persist(state, 'app-failed-manual-review' if failed
                         else 'stopped-or-revoked-no-recovery')
            return
        socket = self.host.unit(core.SOCKET)['active']
        if socket:
            self.host.protected_socket()
        observation = self.healthy()
        now = self.clock()
        baseline = state['baseline']
        if arm:
            if not socket or observation['state'] != 'healthy':
                raise core.Blocked('watchdog-arm-requires-healthy-protected-ingress')
            state.update(armed=True, baseline=self.snapshot(identity, gateway))
            self.clear_failures(state)
            self.persist(state, 'armed-healthy')
            return
        if not state['armed']:
            self.persist(state, 'monitor-healthy' if socket and observation['state'] == 'healthy'
                         else 'monitor-unhealthy-no-recovery')
            return
        if baseline and baseline.get('gateway') != gateway:
            raise core.Blocked('watchdog-gateway-identity-changed-rearm-required')
        if not socket:
            receipt = (core.json_load(self.receipt, private=True)
                       if core.trusted(self.receipt, optional=True, private=True) is not None else None)
            if not crash_receipt_matches(receipt, baseline, identity, self.boot(), now):
                # Missing evidence is not permission to reopen an intentionally
                # closed bridge. An ambiguous closure always requires review.
                raise core.Blocked('watchdog-proxy-stop-cause-unverified')
            if observation['state'] != 'healthy':
                self.persist(state, 'crash-restart-awaiting-authenticated-readiness')
                return
            self.begin_recovery(state, now, 'recovering-crashed-proxy')
            self.guarded_restore(identity, gateway)
            self.complete_recovery(state, identity, gateway)
            return
        if observation['state'] == 'healthy':
            state['baseline'] = self.snapshot(identity, gateway)
            self.clear_failures(state)
            self.persist(state, 'armed-healthy')
            return
        if not baseline or baseline.get('app') != identity:
            self.clear_failures(state)
            self.persist(state, 'waiting-for-healthy-baseline')
            return
        # Transport timeout/unavailability from the verified local listener is
        # restartable. Auth, version, listener, schema and other unknown errors
        # are not evidence of a hung service and never trigger a restart.
        if observation.get('reason') != 'http_unavailable':
            self.clear_failures(state)
            self.persist(state, 'unverified-health-no-restart')
            return
        if state['last_failure'] is None or now - state['last_failure'] > FAILURE_WINDOW:
            self.clear_failures(state)
        if state['last_failure'] is not None and now - state['last_failure'] < SAMPLE_SPACING:
            self.persist(state, 'waiting-for-spaced-health-sample')
            return
        if not state['failures']:
            state['first_failure'] = now
        state['failures'] = min(3, state['failures'] + 1)
        state['last_failure'] = now
        if state['failures'] < 3:
            self.persist(state, 'health-failure-observed')
            return
        self.begin_recovery(state, now, 'recovering-hung-application')
        current = self.restart_hung(identity, gateway)
        self.complete_recovery(state, current, gateway)

    def begin_recovery(self, state, now, status):
        if state['last_attempt'] is not None and now - state['last_attempt'] < RECOVERY_COOLDOWN:
            raise core.Blocked('watchdog-recovery-cooldown-operator-review')
        # Persist a disarmed latch BEFORE any lifecycle action. Killing this
        # worker cannot create a repeat recovery or an unjournaled start loop.
        state.update(armed=False, last_attempt=now)
        self.persist(state, status)

    def complete_recovery(self, state, identity, gateway):
        state.update(armed=True, baseline=self.snapshot(identity, gateway))
        self.clear_failures(state)
        self.persist(state, 'recovered-healthy')
