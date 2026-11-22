#!/usr/bin/env python3
"""CUshki: доверенный root orchestrator; код веток исполняется только cushki-build."""
import argparse
import contextlib
import datetime
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import uuid

COMPONENTS = ('backend', 'bot', 'web')
ROOT = Path('/opt/cushki')
STATE = Path('/var/lib/cushki/deploy')
LOGS = Path('/var/log/cushki')
CONFIG = Path('/etc/cushki')
ROOT_UID = 0
SHA = re.compile(r'[0-9a-f]{40}')
BUILD_PATH = '/opt/cushki/tools/node/bin:/usr/bin:/bin'
SAFE_ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}


class DeployError(Exception):
    pass


class Busy(Exception):
    pass


def valid_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise DeployError('invalid_revision')
    return value


@contextlib.contextmanager
def file_lock(path):
    import fcntl  # Linux only; portable state-machine tests inject a lock.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy() from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextlib.contextmanager
def state_lock(path):
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def atomic_json(path, value, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
            handle.flush()
            os.fchmod(handle.fileno(), mode) if hasattr(os, 'fchmod') else None
            os.fsync(handle.fileno())
        os.replace(name, path)
        if os.name == 'posix':
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def sync_directory(path):
    if os.name == 'posix':
        descriptor = os.open(path, os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def initial_state():
    return {'version': 1, 'cursor': 0, 'notifications': [], 'notify_after': 0,
            'components': {name: {'observed': None, 'pending': None, 'attempted': None,
                                  'deployed': None, 'previous': None, 'stage': 'idle',
                                  'updated': 0, 'superseded': 0, 'timestamps': {}}
                           for name in COMPONENTS}}


class Store:
    def __init__(self, directory=None, lock_factory=state_lock):
        self.directory = STATE if directory is None else directory
        self.lock_factory = lock_factory

    def read(self):
        path = self.directory / 'state.json'
        if not path.exists():
            return initial_state()
        value = json.loads(path.read_text(encoding='utf-8'))
        if value.get('version') != 1 or set(value['components']) != set(COMPONENTS):
            raise DeployError('unsupported_state')
        return value

    @contextlib.contextmanager
    def edit(self):
        with self.lock_factory(self.directory / 'state.lock'):
            value = self.read()
            yield value
            atomic_json(self.directory / 'state.json', value)
            try:
                atomic_json(self.directory / 'public-status.json', public_status(value), 0o644)
            except OSError:
                # The authoritative commit already succeeded. A projection error cannot
                # retroactively roll back a healthy release; retry on the next state write.
                print('CUshki: public-status.json не обновлён; проверьте диск/права.', file=sys.stderr)


def public_status(value):
    fields = ('observed', 'pending', 'attempted', 'deployed', 'previous', 'stage', 'updated',
              'timestamps', 'fetched', 'fetched_at', 'failed_stage', 'error', 'health',
              'rollback', 'superseded', 'housekeeping')
    return {'scan': value.get('scan'),
            'components': {name: {key: item[key] for key in fields if key in item}
                           for name, item in value['components'].items()}}


def transition(item, stage, now):
    item['stage'], item['updated'] = stage, now
    item.setdefault('timestamps', {})[stage] = now


def observe(state, refs, now):
    for name in COMPONENTS:
        sha = valid_sha(refs[name])
        item = state['components'][name]
        item['fetched'], item['fetched_at'] = True, now
        if item['observed'] == sha:
            continue
        if item['pending'] and item['pending']['sha'] not in (sha, item['attempted']):
            item['superseded'] += 1
        item['observed'] = sha
        item['pending'] = {'sha': sha, 'since': now}
        # A scan never rewrites a running component's stage/activation journal.
        if not item.get('ci_unit') and not item.get('activation'):
            transition(item, 'fetched', now)


def enqueue(state, component, sha, kind, now, **extra):
    event = {'id': uuid.uuid4().hex, 'component': component, 'sha': sha,
             'kind': kind, 'created': now, **extra}
    # Progress is durable in status; notifications are only terminal, not one per tick.
    if kind == 'progress':
        state['notifications'] = [e for e in state['notifications']
                                  if not (e['component'] == component and e['kind'] == 'progress')]
    if kind == 'success':
        state['notifications'] = [e for e in state['notifications']
                                  if not (e['component'] == component and e['kind'] == 'progress'
                                          and e['sha'] == sha)]
    state['notifications'].append(event)


class Engine:
    def __init__(self, store, host, clock=time.time, lock_factory=file_lock):
        self.store, self.host, self.clock = store, host, clock
        self.lock_factory = lock_factory

    def scan(self):
        # A shared repository lock serializes fetch/archive without blocking state reads.
        # Also serialize observe: an older fetch must not overwrite a newer observation.
        with self.store.lock_factory(self.store.directory / 'scan.lock'):
            try:
                refs = self.host.fetch()
            except Exception:
                with self.store.edit() as state:
                    state['scan'] = {'ok': False, 'at': self.clock(), 'error': 'fetch_failed'}
                raise DeployError('fetch_failed') from None
            with self.store.edit() as state:
                observe(state, refs, self.clock())
                state['scan'] = {'ok': True, 'at': self.clock()}
        # Serialize cleanup with activation; never prune another worker's candidate.
        try:
            with self.lock_factory(self.store.directory / 'worker.lock'):
                for name, item in self.store.read()['components'].items():
                    if ((item.get('housekeeping') or item['stage'] == 'deployed')
                            and not item.get('activation') and not item.get('ci_unit')):
                        self._housekeeping(name, item['attempted'])
        except Busy:
            pass

    def retry(self, component):
        with self.store.edit() as state:
            item = state['components'][component]
            if item.get('ci_unit') or item.get('activation'):
                raise DeployError('component_busy')
            if item['stage'] != 'failed':
                raise DeployError('retry_requires_failed_state')
            item['attempted'] = None
            item['pending'] = {'sha': item['observed'], 'since': self.clock() - 21}
            transition(item, 'fetched', self.clock())

    def work(self):
        try:
            with self.lock_factory(self.store.directory / 'worker.lock'):
                return self._work()
        except Busy:
            return False

    def _work(self):
        # Recover a killed worker conservatively. Never blindly retry its SHA.
        state = self.store.read()
        for name, item in state['components'].items():
            if item.get('activation'):
                journal = item['activation']
                if (self.host.current_sha(name) == journal['sha']
                        and self.host.healthy(name, journal['sha'], journal['started'])):
                    self._committed(name, journal['sha'])
                    self._housekeeping(name, journal['sha'])
                    return True
                self._failed(name, item['attempted'], 'activating', 'interrupted_activation')
                self._housekeeping(name, item['attempted'])
                return True
            if item.get('ci_unit'):
                self.host.stop_ci(item['ci_unit'])
                if item['deployed'] and self.host.current_sha(name) == item['deployed']:
                    ok = self.host.healthy(name, item['deployed'], 0)
                    with self.store.edit() as latest:
                        latest['components'][name]['health'] = {'ok': ok, 'revision': item['deployed'],
                                                                'checked': self.clock()}
                self._failed(name, item['attempted'], item['stage'], 'interrupted_ci')
                self._housekeeping(name, item['attempted'])
                return True
        with self.store.edit() as state:
            selected = None
            for offset in range(len(COMPONENTS)):
                index = (state['cursor'] + offset) % len(COMPONENTS)
                name = COMPONENTS[index]
                item = state['components'][name]
                pending = item['pending']
                backend = state['components']['backend']
                blocked = (name != 'backend' and (not backend['deployed']
                           or backend['observed'] != backend['deployed']))
                blocked = blocked or (name == 'web' and not state['components']['bot']['deployed'])
                if blocked:
                    if pending and pending['sha'] not in (item['attempted'], item['deployed']):
                        transition(item, 'blocked', self.clock())
                    continue
                if (pending and self.clock() - pending['since'] >= 20
                        and pending['sha'] not in (item['attempted'], item['deployed'])):
                    selected = (name, pending['sha'])
                    state['cursor'] = (index + 1) % len(COMPONENTS)
                    item['attempted'] = pending['sha']
                    item['timestamps'] = {}
                    for key in ('error', 'failed_stage', 'rollback'):
                        item.pop(key, None)
                    item['ci_unit'] = f'cushki-ci-{name}-{pending["sha"][:12]}-deps'
                    transition(item, 'deps', self.clock())
                    break
        if selected is None:
            return False
        name, sha = selected
        stage = 'deps'
        try:
            self.host.prepare(name, sha)
            with self.store.edit() as state:
                enqueue(state, name, sha, 'progress', self.clock())
            for stage in ('deps', 'tests', 'build'):
                with self.store.edit() as state:
                    item = state['components'][name]
                    transition(item, stage, self.clock())
                    item['ci_unit'] = f'cushki-ci-{name}-{sha[:12]}-{stage}'
                    unit = item['ci_unit']
                self.host.ci(name, sha, stage, unit)
            stage = 'publish'
            self.host.publish(name, sha)
            self.host.discard_workspace(name, sha)
            stage = 'preactivate_fetch'
            self.scan()  # exact current branch SHA, not the other components' SHAs
            if self.store.read()['components'][name]['observed'] != sha:
                with self.store.edit() as state:
                    item = state['components'][name]
                    item.pop('ci_unit', None)
                    item['superseded'] += 1
                    transition(item, 'superseded', self.clock())
                self._housekeeping(name, sha)
                return True
            stage = 'activating'
            with self.store.edit() as state:
                item = state['components'][name]
                item.pop('ci_unit', None)
                item['activation'] = {'sha': sha, 'previous': item['deployed'], 'started': self.clock()}
                transition(item, 'activating', self.clock())
            self.host.switch(name, sha)
            self.host.restart(name)
            since = self.store.read()['components'][name]['activation']['started']
            if not self.host.healthy(name, sha, since):
                raise DeployError('health_timeout')
            self._committed(name, sha)
        except Exception as error:
            committed = self.store.read()['components'][name]
            if committed['deployed'] == sha and committed['stage'] == 'deployed':
                self._housekeeping(name, sha)
                return True
            # Exception text can contain credentials; only controlled error codes survive.
            code = str(error) if isinstance(error, DeployError) else 'internal_error'
            if not re.fullmatch(r'[a-z0-9_]{1,64}', code):
                code = 'internal_error'
            self._failed(name, sha, stage, code)
        # Post-deploy housekeeping must never turn a committed healthy release into a failure.
        self._housekeeping(name, sha)
        return True

    def _housekeeping(self, name, sha):
        try:
            self.host.cleanup(name, sha, self._keep(name))
            with self.store.edit() as state:
                state['components'][name].pop('housekeeping', None)
        except Exception:
            with self.store.edit() as state:
                state['components'][name]['housekeeping'] = 'needs_attention'

    def _committed(self, name, sha):
        with self.store.edit() as state:
            item = state['components'][name]
            item['previous'], item['deployed'] = None, sha
            item.pop('activation', None)
            item['health'] = {'ok': True, 'revision': sha, 'checked': self.clock()}
            transition(item, 'deployed', self.clock())
            enqueue(state, name, sha, 'success', self.clock(), superseded=item['superseded'])
            item['superseded'] = 0

    def _keep(self, name):
        item = self.store.read()['components'][name]
        return {value for value in (item['deployed'], self.host.current_sha(name)) if value}

    def _failed(self, name, sha, stage, code):
        item = self.store.read()['components'][name]
        activation = item.get('activation')
        rollback = None
        if activation:
            try:
                previous = activation['previous']
                self.host.switch(name, previous)
                since = self.clock()
                self.host.restart(name)
                rollback = ('verified' if previous and self.host.healthy(name, previous, since)
                            else 'stopped_no_previous' if not previous else 'failed')
            except Exception:
                rollback = 'failed'
        with self.store.edit() as state:
            item = state['components'][name]
            item.pop('ci_unit', None)
            item.pop('activation', None)
            item.update(failed_stage=stage, error=code)
            if rollback:
                item['rollback'] = rollback
                item['health'] = {'ok': rollback == 'verified', 'revision': item['deployed'],
                                  'checked': self.clock()}
            transition(item, 'failed', self.clock())
            enqueue(state, name, sha, 'failure', self.clock(), stage=stage, error=code)

    def flush_notifications(self):
        try:
            with self.lock_factory(self.store.directory / 'notify.lock'):
                state = self.store.read()
                if not state['notifications'] or self.clock() < state.get('notify_after', 0):
                    return
                event = state['notifications'][0]
                # Reserve a retry interval before HTTP, including a process crash.
                with self.store.edit() as state:
                    state['notify_after'] = self.clock() + 30
                try:
                    self.host.notify(event)
                except Exception:
                    return
                with self.store.edit() as state:
                    state['notifications'] = [e for e in state['notifications'] if e['id'] != event['id']]
                try:
                    self.host.prune_logs(event['component'])
                except Exception:
                    with self.store.edit() as state:
                        state['components'][event['component']]['housekeeping'] = 'needs_attention'
        except Busy:
            return


def secret_values():
    values = [value for key, value in os.environ.items()
              if any(word in key.upper() for word in ('TOKEN', 'SECRET', 'PASSWORD', 'CHAT_ID'))]
    # Runtime env files are read for redaction only, never passed to build subprocesses.
    for name in ('deploy.env', 'backend.env', 'bot.env', 'nginx-api-auth.conf'):
        path = CONFIG / name
        if not path.exists():
            continue
        for line in path.read_text(encoding='utf-8').splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                value = line.split('=', 1)[1].strip().strip('"\'')
                if value:
                    values.append(value)
            match = re.search(r'proxy_set_header\s+\S+\s+"?([^";]+)', line)
            if match:
                header = match[1].strip()
                values.append(header)
                if header.startswith('Bearer '):
                    values.append(header[7:])
    return sorted(set(value for value in values if value), key=len, reverse=True)


class SafeLog:
    """Redact complete lines/chunks before any disk write; bounded disk and memory."""
    def __init__(self, path, secrets, limit=64 * 1024):
        self.path, self.secrets, self.limit = path, secrets, limit
        self.buffer, self.written = '', 0
        self.tail = max([len(value) for value in secrets] + [128]) + 256

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        self.handle = os.fdopen(fd, 'w', encoding='utf-8')
        return self

    def feed(self, text):
        self.buffer += text
        if len(self.buffer) > self.tail * 2:
            # Cut only after replacement, retaining enough original text for boundary matches.
            cut = len(self.buffer) - self.tail
            for secret in self.secrets:
                start = self.buffer.rfind(secret, max(0, cut - len(secret)), cut + len(secret))
                if start >= 0 and start < cut < start + len(secret):
                    cut = min(cut, start)
            self._write(self.buffer[:cut])
            self.buffer = self.buffer[cut:]

    def _write(self, text):
        for value in self.secrets:
            text = text.replace(value, '[REDACTED]')
        text = re.sub(r'\b\d{6,}:[A-Za-z0-9_-]{15,}', '[REDACTED]', text)
        text = re.sub(r'(https?://)[^\s/@]+:[^\s/@]+@', r'\1[REDACTED]@', text)
        text = ''.join(c for c in text if c in '\n\t' or ord(c) >= 32)
        remaining = self.limit - self.written
        if remaining > 0:
            chunk = text.encode('utf-8')[:remaining].decode('utf-8', errors='ignore')
            self.handle.write(chunk)
            self.written += len(chunk.encode('utf-8'))

    def __exit__(self, *_):
        self._write(self.buffer)
        self.handle.close()


def tests_ran(component, output):
    pattern = r'(?:#|ℹ)\s+tests\s+([0-9]+)' if component == 'web' else r'Ran\s+([0-9]+)\s+tests?\b'
    matches = re.findall(pattern, output)
    return bool(matches and int(matches[-1]) > 0)


def extract_archive(fileobj, destination):
    total = 0
    with tarfile.open(fileobj=fileobj, mode='r|*') as archive:
        for member in archive:
            name = PurePosixPath(member.name)
            if (name.is_absolute() or '..' in name.parts or '\\' in member.name
                    or not (member.isfile() or member.isdir())):
                raise DeployError('unsafe_archive')
            total += member.size
            if total > 128 * 1024 * 1024:
                raise DeployError('source_too_large')
            target = destination.joinpath(*name.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open('xb') as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)


def prune_releases(root, keep, retain=0):
    if not root.exists():
        return
    candidates = sorted((p for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                         and SHA.fullmatch(p.name) and p.name not in keep),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates[retain:]:
        shutil.rmtree(path)


def bot_ready(data, sha, since, now):
    if not isinstance(data, dict):
        return False
    value = data.get('updatedAt')
    try:
        if isinstance(value, str):
            value = datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        return (data.get('status') in ('ready', 'ok') and data.get('revision') == sha
                and isinstance(value, (float, int)) and since <= value <= now + 5
                and now - value <= 40)
    except (ValueError, TypeError):
        return False


def copy_tree_safely(source, target):
    # The build cgroup has exited before this root copy. Never follow branch-created links.
    import stat
    if source.is_symlink() or not source.is_dir():
        raise DeployError('unsafe_build_output')
    target.mkdir(parents=True, exist_ok=False)
    target.chmod(0o755)
    total = 0
    for directory, dirs, files in os.walk(source, followlinks=False):
        relative = Path(directory).relative_to(source)
        for name in dirs + files:
            path = Path(directory) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise DeployError('unsafe_build_output')
            if info.st_nlink > 1 and stat.S_ISREG(info.st_mode):
                raise DeployError('hardlinked_build_output')
        for name in dirs:
            (target / relative / name).mkdir(mode=0o755)
            (target / relative / name).chmod(0o755)
        for name in files:
            src, dst = Path(directory) / name, target / relative / name
            total += src.stat().st_size
            if total > 256 * 1024 * 1024:
                raise DeployError('release_too_large')
            with src.open('rb') as incoming, dst.open('xb') as outgoing:
                shutil.copyfileobj(incoming, outgoing)
            dst.chmod(0o644)


class Host:
    def __init__(self):
        self.secrets = secret_values()

    def command(self, args, *, timeout=90, env=None):
        try:
            result = subprocess.run(args, env=env or SAFE_ENV, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except (subprocess.SubprocessError, OSError):
            raise DeployError('command_unavailable') from None
        if result.returncode:
            raise DeployError('command_failed')
        return result.stdout.decode('utf-8', errors='replace')

    def fetch(self):
        with state_lock(STATE / 'repo.lock'):
            env = dict(SAFE_ENV, GIT_TERMINAL_PROMPT='0',
                       GIT_SSH_COMMAND='/usr/bin/ssh -i /etc/cushki/github_deploy -o IdentitiesOnly=yes '
                                       '-o StrictHostKeyChecking=yes -o UserKnownHostsFile=/etc/cushki/github_known_hosts')
            self.command(['/usr/bin/git', '--git-dir=' + str(ROOT / 'repo.git'), 'fetch', '--no-tags',
                          '--prune', 'origin', *[f'+refs/heads/{name}:refs/remotes/origin/{name}'
                                               for name in COMPONENTS]], env=env)
            return {name: valid_sha(self.command(['/usr/bin/git', '--git-dir=' + str(ROOT / 'repo.git'),
                                                  'rev-parse', f'refs/remotes/origin/{name}']).strip())
                    for name in COMPONENTS}

    def workdir(self, component, sha):
        return ROOT / 'work' / component / valid_sha(sha)

    def prepare(self, component, sha):
        import pwd
        destination = self.workdir(component, sha)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.parent.chmod(0o755)
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir()
        with state_lock(STATE / 'repo.lock'), tempfile.TemporaryFile() as archive:
            # Only a component subtree; no hooks, checked-out .git, or branch deployment script.
            process = subprocess.Popen(['/usr/bin/git', '--git-dir=' + str(ROOT / 'repo.git'),
                                        'archive', valid_sha(sha), component], env=SAFE_ENV,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                size = 0
                started = time.monotonic()
                while chunk := process.stdout.read(65536):
                    size += len(chunk)
                    if size > 128 * 1024 * 1024 or time.monotonic() - started > 60:
                        raise DeployError('archive_limit')
                    archive.write(chunk)
                if process.wait(timeout=10):
                    raise DeployError('archive_failed')
                archive.seek(0)
                extract_archive(archive, destination)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
        account = pwd.getpwnam('cushki-build')
        # Only the fresh workspace, never assets, runtime data or published releases.
        for directory, dirs, files in os.walk(destination):
            for path in [Path(directory), *[Path(directory) / name for name in files]]:
                os.chown(path, account.pw_uid, account.pw_gid)

    def log_path(self, component, sha):
        return LOGS / f'{component}-{valid_sha(sha)}.txt'

    def ci(self, component, sha, stage, unit):
        work = self.workdir(component, sha)
        if component == 'web':
            commands = {'deps': ['npm', 'ci', '--no-audit', '--no-fund'],
                        'tests': ['npm', 'test'], 'build': ['npm', 'run', 'build']}
            cwd = work / 'web'
        else:
            # Current Python components use stdlib only; reject undeclared dependency installs.
            commands = {'deps': ['/usr/bin/python3', '-c', 'import sqlite3, ssl'],
                        'tests': ['/usr/bin/python3', '-m', 'unittest', 'discover', '-s',
                                  f'{component}/tests', '-v'],
                        'build': ['/usr/bin/python3', '-m', 'compileall', '-q', component]}
            cwd = work
        command = ['/usr/bin/systemd-run', '--quiet', '--wait', '--pipe', '--collect',
                   '--unit=' + unit, '--uid=cushki-build', '--gid=cushki-build',
                   '--working-directory=' + str(cwd),
                   '--property=RuntimeMaxSec=580', '--property=TimeoutStopSec=10',
                   '--property=MemoryMax=768M', '--property=MemorySwapMax=0',
                   '--property=CPUQuota=100%', '--property=TasksMax=128',
                   '--property=KillMode=control-group', '--property=NoNewPrivileges=yes',
                   '--property=ProtectSystem=strict', '--property=ProtectHome=yes',
                   '--property=PrivateTmp=yes', '--property=PrivateDevices=yes',
                   '--property=ProtectProc=invisible', '--property=ProcSubset=pid',
                   '--property=InaccessiblePaths=/etc/cushki /var/lib/cushki/backend /var/lib/cushki/bot',
                   '--property=ReadWritePaths=' + str(work),
                   '/usr/bin/env', '-i', 'PATH=' + BUILD_PATH, 'HOME=/tmp', 'CI=true',
                   'npm_config_cache=' + str(work / '.npm-cache'),
                   'LANG=C.UTF-8', 'VITE_API_BASE=/api/v1', *commands[stage]]
        # systemd owns the whole cgroup; timeout applies to children too, not just the shell.
        path = self.log_path(component, sha)
        previous = path.read_text(encoding='utf-8') if stage != 'deps' and path.exists() else ''
        test_summary = ''
        with SafeLog(path, self.secrets) as log:
            log.feed(previous + f'\n== {stage} ==\n')
            try:
                with subprocess.Popen(command, env=SAFE_ENV, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
                    import codecs
                    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
                    while chunk := process.stdout.read(4096):
                        text = decoder.decode(chunk)
                        test_summary = (test_summary + text)[-8192:]
                        log.feed(text)
                    text = decoder.decode(b'', final=True)
                    test_summary = (test_summary + text)[-8192:]
                    log.feed(text)
                    code = process.wait(timeout=620)
            except (OSError, subprocess.SubprocessError):
                self.stop_ci(unit)
                raise DeployError('ci_runner_unavailable') from None
        if code:
            raise DeployError('ci_command_failed')
        # A short secret/config value might match a test count; inspect only a bounded
        # ephemeral summary, never persist unredacted subprocess output.
        if stage == 'tests' and not tests_ran(component, test_summary):
            raise DeployError('zero_tests_or_missing_summary')

    def stop_ci(self, unit):
        if not re.fullmatch(r'cushki-ci-(backend|bot|web)-[0-9a-f]{12}-(deps|tests|build)', unit):
            raise DeployError('invalid_ci_unit')
        # An already collected unit is fine; suppress stderr (never include arbitrary logs).
        subprocess.run(['/usr/bin/systemctl', 'stop', unit], env=SAFE_ENV, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    def publish(self, component, sha):
        release = ROOT / 'releases' / component / valid_sha(sha)
        release.parent.mkdir(parents=True, exist_ok=True)
        release.parent.chmod(0o755)
        if release.exists() or release.is_symlink():
            self.validate_release(component, sha, release)
            return
        temporary = release.parent / ('.publish-' + sha)
        if temporary.exists():
            shutil.rmtree(temporary)
        try:
            source = self.workdir(component, sha)
            temporary.mkdir()
            temporary.chmod(0o755)
            if component == 'web':
                dist = source / 'web' / 'dist'
                if (source / 'web').is_symlink():
                    raise DeployError('unsafe_build_output')
                if not (dist / 'index.html').is_file():
                    raise DeployError('missing_web_dist')
                (temporary / 'web').mkdir()
                (temporary / 'web').chmod(0o755)
                copy_tree_safely(dist, temporary / 'web' / 'dist')
                atomic_json(temporary / 'web' / 'dist' / 'deploy-version.json', {'sha': sha}, 0o644)
            else:
                # Compile caches are not runtime inputs; do not carry them into releases.
                if (source / component).is_symlink():
                    raise DeployError('unsafe_build_output')
                for cache in (source / component).rglob('__pycache__'):
                    if cache.is_dir() and not cache.is_symlink():
                        shutil.rmtree(cache)
                copy_tree_safely(source / component, temporary / component)
            (temporary / '.release.env').write_text(f'RELEASE_SHA={sha}\n', encoding='ascii')
            (temporary / '.release.env').chmod(0o644)
            os.replace(temporary, release)
            sync_directory(release.parent)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)

    def validate_release(self, component, sha, release):
        try:
            if component not in COMPONENTS or release.name != valid_sha(sha):
                raise ValueError()
            if release.is_symlink() or not release.is_dir():
                raise ValueError()
            # A retained release is reusable only as the exact root-owned immutable tree.
            for directory, dirs, files in os.walk(release, followlinks=False):
                for path in [Path(directory), *[Path(directory) / name for name in dirs + files]]:
                    info = path.lstat()
                    if (stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                            or stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
                        raise ValueError()
                    if os.name == 'posix' and (info.st_uid != ROOT_UID or info.st_mode & 0o022):
                        raise ValueError()
            if {path.name for path in release.iterdir()} != {component, '.release.env'}:
                raise ValueError()
            if (release / '.release.env').read_text(encoding='ascii') != f'RELEASE_SHA={sha}\n':
                raise ValueError()
            entry = release / component / ('dist/index.html' if component == 'web' else '__main__.py')
            if not (release / component).is_dir() or not entry.is_file():
                raise ValueError()
            if component == 'web':
                version = json.loads((release / 'web/dist/deploy-version.json').read_text(encoding='utf-8'))
                if version != {'sha': sha}:
                    raise ValueError()
        except (OSError, ValueError, DeployError):
            raise DeployError('invalid_existing_release') from None

    def switch(self, component, sha):
        current = ROOT / 'current' / component
        current.parent.mkdir(parents=True, exist_ok=True)
        current.parent.chmod(0o755)
        if sha is None:
            current.unlink(missing_ok=True)
            sync_directory(current.parent)
            return
        release = ROOT / 'releases' / component / valid_sha(sha)
        if not release.is_dir() or release.is_symlink():
            raise DeployError('missing_release')
        pending = current.parent / ('.' + component + '-next')
        pending.unlink(missing_ok=True)
        pending.symlink_to(release, target_is_directory=True)
        os.replace(pending, current)
        sync_directory(current.parent)

    def current_sha(self, component):
        current = ROOT / 'current' / component
        if not current.is_symlink():
            return None
        target = current.resolve()
        expected = ROOT / 'releases' / component
        return target.name if target.parent == expected and SHA.fullmatch(target.name) else None

    def restart(self, component):
        if component == 'web':
            return
        action = 'restart' if (ROOT / 'current' / component).exists() else 'stop'
        self.command(['/usr/bin/systemctl', action, f'cushki-{component}.service'], timeout=40)

    def healthy(self, component, sha, since):
        duration = 75 if component == 'bot' else 45
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            try:
                if component != 'web':
                    self.command(['/usr/bin/systemctl', 'is-active', '--quiet', f'cushki-{component}.service'], timeout=5)
                if component == 'backend':
                    data = self.get_json('http://127.0.0.1:18701/health')
                    ready = data.get('status') == 'ok' and data.get('mode') == 'demo' and data.get('revision') == sha
                elif component == 'bot':
                    path = Path('/var/lib/cushki/bot/health.json')
                    data = json.loads(path.read_text(encoding='utf-8'))
                    ready = bot_ready(data, sha, since, time.time())
                else:
                    path = ROOT / 'current/web/web/dist/deploy-version.json'
                    local = json.loads(path.read_text(encoding='utf-8'))
                    ready = isinstance(local, dict) and local.get('sha') == sha
                    url = os.environ.get('WEB_HEALTH_URL', '')
                    if not url.startswith('https://'):
                        raise DeployError('web_https_health_required')
                    ready = ready and self.get_json(url + ('&' if '?' in url else '?') + 'revision=' + sha).get('sha') == sha
                if ready:
                    return True
            except (OSError, ValueError, DeployError):
                pass
            time.sleep(2)
        return False

    def get_json(self, url):
        # Ignore proxy env; loopback must stay loopback, public HTTPS validates TLS normally.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=5) as response:
            value = json.loads(response.read(65536))
        if not isinstance(value, dict):
            raise DeployError('invalid_health_response')
        return value

    def cleanup(self, component, sha, keep):
        self.discard_workspace(component, sha)
        workspace_root = ROOT / 'work' / component
        if workspace_root.exists():
            for stale in workspace_root.iterdir():
                if SHA.fullmatch(stale.name) and stale.is_dir() and not stale.is_symlink():
                    shutil.rmtree(stale)
        releases = ROOT / 'releases' / component
        # Remove failed/superseded new files only, never a deployed/previous release.
        candidate = releases / valid_sha(sha)
        if sha not in keep and candidate.exists() and not candidate.is_symlink():
            shutil.rmtree(candidate)
        prune_releases(releases, keep, retain=0)
        if releases.exists():
            for partial in releases.iterdir():
                if re.fullmatch(r'\.publish-[0-9a-f]{40}', partial.name):
                    if partial.is_symlink() or not partial.is_dir():
                        raise DeployError('unsafe_partial_release')
                    shutil.rmtree(partial)
        self.prune_logs(component)

    def discard_workspace(self, component, sha):
        work = self.workdir(component, sha)
        if work.exists():
            shutil.rmtree(work)

    def prune_logs(self, component):
        logs = sorted(LOGS.glob(f'{component}-*.txt'), key=lambda p: p.stat().st_mtime, reverse=True)
        state = Store().read()
        queued = {event['sha'] for event in state['notifications']
                  if event['component'] == component and event['kind'] == 'failure'}
        item = state['components'][component]
        queued &= {item['attempted']} if item['stage'] == 'failed' else set()
        for path in logs[2:]:
            if not any(value in path.name for value in queued):
                path.unlink()

    def notify(self, event):
        token, chat = os.environ.get('NOTIFY_BOT_TOKEN', ''), os.environ.get('NOTIFY_CHAT_ID', '')
        if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token) or not re.fullmatch(r'-?[0-9]+', chat):
            raise DeployError('notification_not_configured')
        name = {'web': 'сайт', 'bot': 'бот', 'backend': 'backend'}[event['component']]
        if event['kind'] == 'success':
            count = event.get('superseded', 0)
            text = f'ok — обновлён {name} по коммиту: {event["sha"]}'
            if count:
                text += f', пропущено устаревших: {count}'
        elif event['kind'] == 'test':
            text = 'Проверка уведомлений CUshki: канал доступен.'
        elif event['kind'] == 'progress':
            text = f'{name}: GitHub принял коммит {event["sha"]}; скачан на сервер. CI запущен: deps → tests → build.'
        else:
            text = f'Ошибка обновления: {name}, {event["sha"]}, этап {event["stage"]}.'
        method = 'sendMessage'
        payload = {'chat_id': chat, 'text': text}
        data = json.dumps(payload, ensure_ascii=False).encode()
        content_type = 'application/json'
        if event['kind'] == 'failure':
            method = 'sendDocument'
            path = self.log_path(event['component'], event['sha'])
            content = path.read_text(encoding='utf-8') if path.exists() else 'Журнал этапа отсутствует; проверьте безопасный status.\n'
            # Redact again in case a secret was rotated after the original log was written.
            for secret in self.secrets:
                content = content.replace(secret, '[REDACTED]')
            boundary = 'cushki-' + uuid.uuid4().hex
            prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat}\r\n'
                      f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{text[:900]}\r\n'
                      f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="deploy.txt"\r\n'
                      'Content-Type: text/plain; charset=utf-8\r\n\r\n')
            data = prefix.encode() + content.encode('utf-8')[:64 * 1024] + f'\r\n--{boundary}--\r\n'.encode()
            content_type = 'multipart/form-data; boundary=' + boundary
        try:
            request = urllib.request.Request(f'https://api.telegram.org/bot{token}/{method}', data=data,
                                             headers={'Content-Type': content_type})
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.loads(response.read(65536))
            if result.get('ok') is not True:
                raise ValueError()
        except Exception:
            # urllib errors include the token-bearing URL. Never print or chain them.
            raise DeployError('notification_unavailable') from None


def main(argv=None):
    parser = argparse.ArgumentParser(description='CUshki deployment: scan/work/status/retry/notify-test')
    parser.add_argument('action', choices=('scan', 'work', 'status', 'retry', 'notify', 'notify-test'))
    parser.add_argument('component', nargs='?', choices=COMPONENTS)
    args = parser.parse_args(argv)
    if args.action == 'status':
        try:
            print(json.dumps(public_status(Store().read()), ensure_ascii=False, indent=2))
            return 0
        except Exception:
            print('Не удалось прочитать deployment state; проверьте целостность и права.', file=sys.stderr)
            return 1
    if os.name != 'posix' or os.geteuid() != 0:
        parser.error('Изменения сервера разрешены только root на Linux.')
    os.umask(0o077)
    try:
        engine = Engine(Store(), Host())
        if args.action == 'scan':
            # Notification retries remain available even while GitHub fetch is failing.
            engine.host.command(['/usr/bin/systemctl', 'start', '--no-block', 'cushki-deploy-notify.service'])
            engine.scan()
            engine.host.command(['/usr/bin/systemctl', 'start', '--no-block', 'cushki-deploy-worker.service'])
        elif args.action == 'work':
            engine.work()
        elif args.action == 'notify':
            engine.flush_notifications()
        elif args.action == 'retry':
            if not args.component:
                parser.error('retry требует компонент')
            engine.retry(args.component)
        else:
            engine.host.notify({'kind': 'test', 'component': 'backend', 'sha': '0' * 40})
        return 0
    except Exception:
        # Controlled generic error: no env, command output, URL, or traceback in journald.
        print('Операция не завершена. Проверьте доступ к Git/config и безопасный status.', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
