import contextlib
import importlib.util
import json
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('deploy', Path(__file__).parents[1] / 'deploy.py')
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)
A, B, C, D = (letter * 40 for letter in 'abcd')


class FakeHost:
    def __init__(self):
        self.refs = {'backend': A, 'bot': A, 'web': A}
        self.calls = []
        self.fail = None
        self.during_ci = None
        self.health_ok = True
        self.sent = []
        self.current = {}

    def fetch(self):
        return dict(self.refs)

    def prepare(self, component, sha):
        self.calls.append(('prepare', component, sha))

    def ci(self, component, sha, stage, unit):
        self.calls.append((stage, component, sha))
        if self.during_ci:
            callback, self.during_ci = self.during_ci, None
            callback()
        if self.fail == stage:
            raise deploy.DeployError('command_failed')

    def publish(self, component, sha):
        self.calls.append(('publish', component, sha))

    def backup(self, component, sha):
        self.calls.append(('backup', component, sha))

    def switch(self, component, sha):
        self.calls.append(('switch', component, sha))
        self.current[component] = sha

    def current_sha(self, component):
        return self.current.get(component)

    def restart(self, component):
        self.calls.append(('restart', component))

    def healthy(self, component, sha, since):
        self.calls.append(('health', component, sha))
        return self.health_ok or sha == A

    def cleanup(self, component, sha, keep):
        self.calls.append(('cleanup', component, sha, keep))

    def discard_workspace(self, component, sha):
        self.calls.append(('discard_workspace', component, sha))

    def prune_logs(self, component):
        self.calls.append(('prune_logs', component))

    def stop_ci(self, unit):
        self.calls.append(('stop', unit))

    def notify(self, event):
        if self.fail == 'notify':
            raise deploy.DeployError('notification_unavailable')
        self.sent.append(event)


class MachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1000
        self.host = FakeHost()
        self.store = deploy.Store(Path(self.tmp.name), lock_factory=lambda _: contextlib.nullcontext())
        self.engine = deploy.Engine(self.store, self.host, clock=lambda: self.now,
                                    lock_factory=lambda _: contextlib.nullcontext())

    def state(self):
        return self.store.read()

    def stable(self):
        self.engine.scan()
        self.now += 21
        self.engine.scan()

    def test_debounce_latest_wins_per_component_and_fair_selection(self):
        self.engine.scan()
        self.now += 10
        self.host.refs['web'] = B
        self.engine.scan()
        self.now += 11
        self.engine.scan()
        self.assertTrue(self.engine.work())
        self.assertEqual(self.state()['components']['backend']['deployed'], A)
        self.assertTrue(self.engine.work())
        self.assertEqual(self.state()['components']['bot']['deployed'], A)
        self.assertFalse(self.engine.work())
        self.now += 10
        self.assertTrue(self.engine.work())
        self.assertEqual(self.state()['components']['web']['deployed'], B)
        self.assertNotIn(('prepare', 'web', A), self.host.calls)

    def test_tests_failure_does_not_activate_or_retry_same_sha(self):
        self.stable()
        self.host.fail = 'tests'
        self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['stage'], 'failed')
        self.assertEqual(item['failed_stage'], 'tests')
        self.assertEqual(item['attempted'], A)
        self.assertIsNone(item['deployed'])
        self.assertNotIn(('switch', 'backend', A), self.host.calls)
        self.engine.scan()
        self.engine.work()  # bot, not backend again
        self.assertEqual(self.host.calls.count(('prepare', 'backend', A)), 1)
        self.host.fail = None
        self.host.refs['backend'] = B
        self.engine.scan()
        self.now += 21
        self.engine.work()  # web is fair before backend
        self.engine.work()
        self.assertEqual(self.state()['components']['backend']['deployed'], B)

    def test_explicit_retry_allows_failed_sha(self):
        self.stable()
        self.host.fail = 'tests'
        self.engine.work()
        self.host.fail = None
        self.engine.retry('backend')
        self.engine.work()
        self.engine.work()
        self.engine.work()
        self.assertEqual(self.state()['components']['backend']['deployed'], A)

    def test_superseded_is_not_failure_and_new_pending_survives(self):
        self.stable()
        self.host.during_ci = lambda: self.host.refs.update(backend=B)
        self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['stage'], 'superseded')
        self.assertEqual(item['pending']['sha'], B)
        self.assertNotIn(('switch', 'backend', A), self.host.calls)
        self.assertFalse(any(e.get('kind') == 'failure' for e in self.state()['notifications']))

    def test_other_component_commit_does_not_cancel_activation(self):
        self.stable()

        def concurrent_scan():
            self.host.refs.update(bot=B, web=C)
            self.engine.scan()
            state = self.state()
            self.assertEqual(state['components']['backend']['stage'], 'deps')
            self.assertEqual(state['components']['bot']['observed'], B)
            self.assertEqual(state['components']['web']['observed'], C)

        self.host.during_ci = concurrent_scan
        self.engine.work()
        self.assertEqual(self.state()['components']['backend']['deployed'], A)
        self.assertEqual(self.state()['components']['bot']['pending']['sha'], B)

    def test_health_failure_rolls_back_and_preserves_deployed_sha(self):
        self.stable()
        self.engine.work()
        self.engine.work()
        self.engine.work()
        self.host.refs['backend'] = B
        self.engine.scan()
        self.now += 21
        self.host.health_ok = False
        self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['deployed'], A)
        self.assertEqual(item['stage'], 'failed')
        self.assertEqual(item['rollback'], 'verified')
        self.assertIn(('switch', 'backend', A), self.host.calls)
        self.assertIn(('health', 'backend', A), self.host.calls)

    def test_notification_failure_never_rolls_back_deployment(self):
        self.stable()
        self.host.fail = 'notify'
        self.engine.work()
        with patch.object(self.host, 'notify', wraps=self.host.notify) as send:
            self.engine.flush_notifications()
            self.assertEqual(self.state()['components']['backend']['stage'], 'deployed')
            self.assertTrue(self.state()['notifications'])
            self.engine.flush_notifications()
            self.assertEqual(send.call_count, 1)
            self.now += 31
            self.engine.flush_notifications()
            self.assertEqual(send.call_count, 2)

    def test_terminal_outbox_metadata_is_not_evicted_before_ack(self):
        with self.store.edit() as state:
            for index in range(65):
                deploy.enqueue(state, 'backend', A, 'success', self.now + index)
        self.assertEqual(len(self.state()['notifications']), 65)
        first_id = self.state()['notifications'][0]['id']
        self.host.fail = 'notify'
        self.engine.flush_notifications()
        self.assertEqual(self.state()['notifications'][0]['id'], first_id)
        self.assertEqual(len(self.state()['notifications']), 65)

    def test_first_health_failure_removes_current_and_stops_new_service(self):
        self.host.refs = dict.fromkeys(deploy.COMPONENTS, B)
        self.stable()
        self.host.health_ok = False
        self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['stage'], 'failed')
        self.assertIsNone(item['deployed'])
        self.assertEqual(item['rollback'], 'stopped_no_previous')
        self.assertIsNone(self.host.current['backend'])

    def test_public_status_has_no_internal_paths_or_notification_payload(self):
        self.stable()
        self.engine.work()
        public = json.loads((Path(self.tmp.name) / 'public-status.json').read_text())
        self.assertEqual(public['components']['backend']['deployed'], A)
        self.assertNotIn('notifications', public)
        self.assertNotIn('ci_unit', public['components']['backend'])

    def test_public_projection_write_failure_cannot_fail_healthy_release(self):
        self.stable()
        actual = deploy.atomic_json

        def fail_projection(path, value, mode=0o600):
            if path.name == 'public-status.json':
                raise OSError('disk problem')
            actual(path, value, mode)

        with patch.object(deploy, 'atomic_json', side_effect=fail_projection), contextlib.redirect_stderr(io.StringIO()):
            self.engine.work()
        self.assertEqual(self.state()['components']['backend']['stage'], 'deployed')

    def test_crashed_activation_is_rolled_back_before_other_work(self):
        self.stable()
        with self.store.edit() as state:
            item = state['components']['backend']
            item.update(stage='activating', attempted=B, deployed=A,
                        activation={'sha': B, 'previous': A, 'started': 900})
        self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['stage'], 'failed')
        self.assertEqual(item['rollback'], 'verified')
        self.assertIn(('switch', 'backend', A), self.host.calls)

    def test_global_worker_lock_prevents_second_worker(self):
        self.stable()

        @contextlib.contextmanager
        def busy(_):
            raise deploy.Busy()
            yield

        self.engine.lock_factory = busy
        self.assertFalse(self.engine.work())
        self.assertFalse(self.host.calls)

    def test_initial_backend_failure_blocks_clients_without_retry(self):
        self.stable()
        self.host.fail = 'tests'
        self.engine.work()
        self.assertFalse(self.engine.work())
        self.assertEqual(self.state()['components']['bot']['stage'], 'blocked')
        self.assertEqual(self.state()['components']['web']['stage'], 'blocked')
        self.assertEqual(self.host.calls.count(('prepare', 'backend', A)), 1)

    def test_crashed_healthy_activation_is_committed_without_restart(self):
        self.stable()
        self.host.current['backend'] = B
        with self.store.edit() as state:
            item = state['components']['backend']
            item.update(stage='activating', attempted=B, deployed=A,
                        activation={'sha': B, 'previous': A, 'started': 900})
        self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['stage'], 'deployed')
        self.assertEqual(item['deployed'], B)
        self.assertIsNone(item['previous'])
        self.assertFalse(any(call[0] == 'restart' for call in self.host.calls))

    def test_failed_rollback_does_not_delete_still_current_release(self):
        self.stable()
        self.host.current['backend'] = B
        self.host.health_ok = False
        with self.store.edit() as state:
            item = state['components']['backend']
            item.update(stage='activating', attempted=B, deployed=A,
                        activation={'sha': B, 'previous': A, 'started': 900})
        with patch.object(self.host, 'switch', side_effect=deploy.DeployError('switch_failed')):
            self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['rollback'], 'failed')
        self.assertIn(B, self.engine._keep('backend'))
        self.assertIn(('cleanup', 'backend', B, {A, B}), self.host.calls)

    def test_success_forgets_previous_and_cleanup_failure_retries_on_scan(self):
        self.stable()
        self.engine.work()
        self.host.refs['backend'] = B
        self.engine.scan()
        self.now += 21
        with patch.object(self.host, 'cleanup', side_effect=OSError('disk busy')):
            self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['stage'], 'deployed')
        self.assertEqual(item['deployed'], B)
        self.assertIsNone(item['previous'])
        self.assertEqual(item['housekeeping'], 'needs_attention')
        self.engine.scan()
        self.assertNotIn('housekeeping', self.state()['components']['backend'])
        self.assertIn(('cleanup', 'backend', B, {B}), self.host.calls)

    def test_crashed_ci_stops_unit_checks_old_health_preserves_new_pending(self):
        self.stable()
        self.host.current['backend'] = A
        with self.store.edit() as state:
            item = state['components']['backend']
            item.update(stage='build', attempted=B, deployed=A,
                        pending={'sha': C, 'since': 900},
                        ci_unit='cushki-ci-backend-' + B[:12])
        self.engine.work()
        item = self.state()['components']['backend']
        self.assertEqual(item['stage'], 'failed')
        self.assertEqual(item['deployed'], A)
        self.assertEqual(item['pending']['sha'], C)
        self.assertIn(('stop', 'cushki-ci-backend-' + B[:12]), self.host.calls)
        self.assertIn(('health', 'backend', A), self.host.calls)


class SafetyTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'Linux flock')
    def test_real_global_lock_excludes_second_handle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'worker.lock'
            with deploy.file_lock(path):
                with self.assertRaises(deploy.Busy):
                    with deploy.file_lock(path):
                        self.fail('second lock acquired')
            with deploy.file_lock(path):
                pass

    def test_actual_ci_command_has_clean_env_limits_and_test_count(self):
        process = unittest.mock.MagicMock()
        process.__enter__.return_value = process
        process.stdout = io.BytesIO('ℹ tests 3\nℹ pass 3\n'.encode())
        process.wait.return_value = 0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(deploy, 'ROOT', root), patch.object(deploy, 'LOGS', root / 'logs'):
                host = deploy.Host()
                host.secrets = ['3']
                with patch.dict(os.environ, {'NOTIFY_BOT_TOKEN': 'must-not-reach-build'}):
                    with patch.object(deploy.subprocess, 'Popen', return_value=process) as popen:
                        host.ci('web', A, 'tests', 'cushki-ci-web-' + A[:12])
                args, kwargs = popen.call_args
                command = args[0]
                self.assertIn('--uid=cushki-build', command)
                self.assertIn('--property=RuntimeMaxSec=580', command)
                self.assertIn('--property=MemoryMax=768M', command)
                self.assertIn('--property=MemorySwapMax=0', command)
                self.assertIn('--property=CPUQuota=100%', command)
                self.assertIn('--property=KillMode=control-group', command)
                self.assertIn('--property=ProtectProc=invisible', command)
                self.assertEqual(command[-2:], ['npm', 'test'])
                self.assertIn('-i', command)
                self.assertIn('npm_config_cache=' + str(host.workdir('web', A) / '.npm-cache'), command)
                self.assertEqual(kwargs['env'], deploy.SAFE_ENV)
                self.assertNotIn('must-not-reach-build', repr(command))

    def test_fetch_uses_exact_remote_tracking_refs_not_bare_heads(self):
        host = deploy.Host()
        with patch.object(deploy, 'state_lock', side_effect=lambda _: contextlib.nullcontext()):
            with patch.object(host, 'command', side_effect=['', A, B, C]) as command:
                self.assertEqual(host.fetch(), {'backend': A, 'bot': B, 'web': C})
            fetch_command = command.call_args_list[0].args[0]
            self.assertIn('+refs/heads/backend:refs/remotes/origin/backend', fetch_command)
            self.assertIn('+refs/heads/bot:refs/remotes/origin/bot', fetch_command)
            self.assertIn('+refs/heads/web:refs/remotes/origin/web', fetch_command)

    def test_publish_is_immutable_and_generates_exact_web_revision(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(deploy, 'ROOT', Path(tmp)), \
                patch.object(deploy, 'ROOT_UID', os.getuid() if os.name == 'posix' else 0, create=True):
            host = deploy.Host()
            source = host.workdir('web', A) / 'web/dist'
            source.mkdir(parents=True)
            (source / 'index.html').write_text('<html></html>')
            host.publish('web', A)
            release = Path(tmp) / 'releases/web' / A
            self.assertEqual((release / '.release.env').read_text(), f'RELEASE_SHA={A}\n')
            self.assertEqual(json.loads((release / 'web/dist/deploy-version.json').read_text()), {'sha': A})
            (source / 'index.html').write_text('new')
            host.publish('web', A)
            self.assertEqual((release / 'web/dist/index.html').read_text(), '<html></html>')

    @unittest.skipUnless(os.name == 'posix', 'Linux atomic release symlinks')
    def test_real_engine_host_deploy_a_b_a_reuses_previous_immutable_release(self):
        class LocalHost(deploy.Host):
            revision = A

            def __init__(self):
                super().__init__()
                self.calls = []

            def fetch(self):
                return {'backend': self.revision, 'bot': A, 'web': A}

            def prepare(self, component, sha):
                source = self.workdir(component, sha) / component
                source.mkdir(parents=True)
                (source / '__main__.py').write_text(f'# {sha}\n')

            def ci(self, component, sha, stage, unit):
                self.calls.append((stage, sha))

            def backup(self, component, sha):
                raise AssertionError('automatic backup is forbidden')

            def restart(self, component):
                self.calls.append(('restart', self.current_sha(component)))

            def healthy(self, component, sha, since):
                return self.current_sha(component) == sha

            def cleanup(self, component, sha, keep):
                # A survived a partial cleanup after B; reuse must still be possible.
                if self.current_sha(component) == B:
                    raise OSError('cleanup temporarily unavailable')
                return super().cleanup(component, sha, keep)

        with tempfile.TemporaryDirectory() as tmp, patch.object(deploy, 'ROOT', Path(tmp)), \
                patch.object(deploy, 'STATE', Path(tmp) / 'state'), \
                patch.object(deploy, 'LOGS', Path(tmp) / 'logs'), \
                patch.object(deploy, 'ROOT_UID', os.getuid(), create=True):
            host = LocalHost()
            store = deploy.Store(deploy.STATE, lock_factory=lambda _: contextlib.nullcontext())
            now = [1000]
            engine = deploy.Engine(store, host, clock=lambda: now[0],
                                   lock_factory=lambda _: contextlib.nullcontext())
            inode = None
            for sha in (A, B, A):
                host.revision = sha
                engine.scan()
                now[0] += 21
                self.assertTrue(engine.work())
                item = store.read()['components']['backend']
                self.assertEqual(item['stage'], 'deployed')
                self.assertEqual(item['deployed'], sha)
                self.assertEqual(host.current_sha('backend'), sha)
                first = Path(tmp) / 'releases/backend' / A / 'backend/__main__.py'
                if inode is None:
                    inode = first.stat().st_ino
                self.assertEqual(first.stat().st_ino, inode)
            self.assertEqual(host.calls.count(('tests', A)), 2)
            self.assertIsNone(store.read()['components']['backend']['previous'])
            self.assertEqual({path.name for path in (Path(tmp) / 'releases/backend').iterdir()}, {A})

    def test_invalid_existing_release_is_rejected_without_mutation(self):
        for invalid in ('revision', 'component', 'entrypoint', 'version', 'permissions', 'owner'):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(deploy, 'ROOT', Path(tmp)), \
                    patch.object(deploy, 'ROOT_UID', os.getuid() if os.name == 'posix' else 0, create=True):
                host = deploy.Host()
                source = host.workdir('web', A) / 'web/dist'
                source.mkdir(parents=True)
                (source / 'index.html').write_text('original')
                host.publish('web', A)
                release = Path(tmp) / 'releases/web' / A
                if invalid == 'revision':
                    (release / '.release.env').write_text(f'RELEASE_SHA={B}\n')
                elif invalid == 'component':
                    (release / 'bot').mkdir()
                elif invalid == 'entrypoint':
                    (release / 'web/dist/index.html').unlink()
                elif invalid == 'version':
                    (release / 'web/dist/deploy-version.json').write_text(json.dumps({'sha': B}))
                elif invalid == 'permissions':
                    if os.name != 'posix':
                        continue
                    (release / 'web/dist/index.html').chmod(0o666)
                elif invalid == 'owner':
                    if os.name != 'posix':
                        continue
                    deploy.ROOT_UID = os.getuid() + 1
                with self.assertRaisesRegex(deploy.DeployError, 'invalid_existing_release'):
                    host.publish('web', A)
                self.assertTrue(release.exists())
                if invalid != 'entrypoint':
                    self.assertEqual((release / 'web/dist/index.html').read_text(), 'original')

    @unittest.skipUnless(os.name == 'posix', 'Linux symlinks')
    def test_existing_release_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(deploy, 'ROOT', Path(tmp)), \
                patch.object(deploy, 'ROOT_UID', os.getuid(), create=True):
            parent = Path(tmp) / 'releases/web'
            parent.mkdir(parents=True)
            destination = Path(tmp) / 'unrelated'
            destination.mkdir()
            (parent / A).symlink_to(destination, target_is_directory=True)
            with self.assertRaisesRegex(deploy.DeployError, 'invalid_existing_release'):
                deploy.Host().publish('web', A)
            self.assertTrue((parent / A).is_symlink())

    def test_no_automatic_database_backup_code_or_invocation(self):
        source = Path(deploy.__file__).read_text(encoding='utf-8')
        self.assertNotIn('.backup(', source)
        self.assertFalse(hasattr(deploy.Host, 'backup'))
        self.assertNotIn('sqlite3.connect', source)

    def test_current_only_cleanup_preserves_runtime_data_and_pending_failure_log(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(deploy, 'ROOT', Path(tmp) / 'app'), \
                patch.object(deploy, 'STATE', Path(tmp) / 'state'), \
                patch.object(deploy, 'LOGS', Path(tmp) / 'logs'):
            releases = deploy.ROOT / 'releases/backend'
            for sha in (A, B, C):
                (releases / sha).mkdir(parents=True)
            workspace = deploy.ROOT / 'work/backend' / B
            (workspace / 'web/node_modules').mkdir(parents=True)
            (workspace / '.npm-cache').mkdir()
            old_workspace = deploy.ROOT / 'work/backend' / A
            old_workspace.mkdir()
            (releases / ('.publish-' + A)).mkdir()
            data = Path(tmp) / 'backend.sqlite3'
            data.write_text('user feedback must survive')
            deploy.LOGS.mkdir()
            for sha in (A, B, C, D):
                (deploy.LOGS / f'backend-{sha}.txt').write_text('log')
            store = deploy.Store(deploy.STATE, lock_factory=lambda _: contextlib.nullcontext())
            with store.edit() as state:
                state['components']['backend']['deployed'] = C
                state['components']['backend'].update(stage='failed', attempted=A)
                deploy.enqueue(state, 'backend', A, 'failure', 1000, stage='tests')
            host = deploy.Host()
            host.cleanup('backend', B, {C})
            self.assertEqual({p.name for p in releases.iterdir()}, {C})
            self.assertFalse(workspace.exists())
            self.assertFalse(old_workspace.exists())
            self.assertEqual(data.read_text(), 'user feedback must survive')
            self.assertTrue((deploy.LOGS / f'backend-{A}.txt').exists())
            with store.edit() as state:
                state['notifications'] = []
            host.prune_logs('backend')
            self.assertEqual(len(list(deploy.LOGS.glob('*.txt'))), 2)

    def test_notifier_transport_errors_cannot_leak_url_token(self):
        host = deploy.Host()
        token = '123456789:abcdefghijklmnopqrstuvwxyz'
        with patch.dict(os.environ, {'NOTIFY_BOT_TOKEN': token, 'NOTIFY_CHAT_ID': '123'}):
            with patch.object(deploy.urllib.request, 'urlopen', side_effect=ValueError('https://api.telegram.org/bot' + token)):
                with self.assertRaises(deploy.DeployError) as caught:
                    host.notify({'kind': 'success', 'component': 'web', 'sha': A})
        self.assertEqual(str(caught.exception), 'notification_unavailable')
        self.assertNotIn(token, str(caught.exception))

    def test_log_redacts_secrets_even_across_chunks_before_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'log.txt'
            secret = '123456789:abcdefghijklmnopqrstuvwxyz'
            with deploy.SafeLog(path, [secret, 'private-value'], limit=100) as log:
                log.feed('start ' + secret[:15])
                log.feed(secret[15:] + '\nprivate-value\n' + 'x' * 20000)
            text = path.read_text()
            self.assertNotIn(secret, text)
            self.assertNotIn('private-value', text)
            self.assertIn('[REDACTED]', text)
            self.assertLess(len(text), 150)

    def test_archive_rejects_symlink_and_escape(self):
        import io
        import tarfile
        for name, kind in [('../outside', tarfile.REGTYPE), ('link', tarfile.SYMTYPE)]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                buffer = io.BytesIO()
                with tarfile.open(fileobj=buffer, mode='w') as archive:
                    item = tarfile.TarInfo(name)
                    item.type, item.linkname = kind, '/etc/cushki'
                    archive.addfile(item)
                buffer.seek(0)
                with self.assertRaises(deploy.DeployError):
                    deploy.extract_archive(buffer, Path(tmp))

    @unittest.skipUnless(os.name == 'posix', 'Linux symlinks and file permissions')
    def test_publish_copy_rejects_symlink_source_and_publishes_root_readable_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'source').mkdir()
            (root / 'source/index.html').write_text('ok')
            (root / 'link').symlink_to(root / 'source', target_is_directory=True)
            with self.assertRaises(deploy.DeployError):
                deploy.copy_tree_safely(root / 'link', root / 'bad')
            old = os.umask(0o077)
            try:
                deploy.copy_tree_safely(root / 'source', root / 'result')
            finally:
                os.umask(old)
            self.assertEqual((root / 'result').stat().st_mode & 0o777, 0o755)
            self.assertEqual((root / 'result/index.html').stat().st_mode & 0o777, 0o644)

    def test_retention_protects_explicitly_kept_current_and_activation_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sha in (A, B, C, D):
                (root / sha).mkdir()
            deploy.prune_releases(root, {A, B}, retain=0)
            self.assertTrue(all((root / sha).exists() for sha in (A, B)))
            self.assertFalse((root / C).exists())
            self.assertFalse((root / D).exists())

    def test_bot_health_requires_fresh_ready_revision(self):
        self.assertTrue(deploy.bot_ready({'status': 'ready', 'revision': A, 'updatedAt': 1001}, A, 1000, 1002))
        self.assertFalse(deploy.bot_ready({'status': 'ready', 'revision': A, 'updatedAt': 999}, A, 1000, 1002))
        self.assertFalse(deploy.bot_ready({'status': 'ready', 'revision': B, 'updatedAt': 1001}, A, 1000, 1002))
        self.assertFalse(deploy.bot_ready({'status': 'ready', 'revision': A, 'updatedAt': 1001}, A, 1000, 1100))

    def test_zero_tests_is_not_a_successful_ci(self):
        self.assertTrue(deploy.tests_ran('web', 'ℹ tests 8\nℹ pass 8'))
        self.assertTrue(deploy.tests_ran('backend', 'Ran 12 tests in 0.1s\nOK'))
        self.assertFalse(deploy.tests_ran('web', '# tests 0'))
        self.assertFalse(deploy.tests_ran('bot', 'Ran 0 tests in 0.0s\nOK'))


if __name__ == '__main__':
    unittest.main()
