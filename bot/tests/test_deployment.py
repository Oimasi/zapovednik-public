import json
import os
import signal
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from bot.__main__ import main, poll
from bot.backend import DemoBackend, HttpBackend
from bot.config import Config
from bot.health import Heartbeat
from bot.transport import SafeError
from test_bot import FakeTelegram, callback, message, png
from bot.app import Bot


class DeploymentTest(unittest.TestCase):
    def test_http_catalog_demo_is_visible_without_answer(self):
        for metadata in ({'mode': 'demo'}, {'demo': True}, {}):
            with self.subTest(metadata=metadata):
                catalog = DemoBackend.load_manifest()
                catalog.update(metadata)
                catalog['note'] = '<b>Примечание сервера</b>'
                for photo in [*catalog['examples'], *(r for i in catalog['individuals'] for r in i['references'])]:
                    photo['image'] = '/v1/media/photo.png'
                    photo.pop('answer', None)
                backend = HttpBackend('http://127.0.0.1:18701/v1', 'test')
                example = catalog['examples'][0]
                # Детектор чуть сдвинул рамки: цель выбирается по IoU, а не по точному совпадению.
                detection = {'imageW': 1600, 'imageH': 1067, 'instances': [
                    {'instanceId': f'det-{n}', 'box': {**box, 'x': box['x'] * 0.98}, 'polygon': None, 'score': 0.9}
                    for n, box in enumerate(example['detections'])]}
                recognition = {'requestId': 'http-only', 'createdAt': 'now', 'side': 'unknown', 'candidates': [],
                               'isNewSuspected': False, 'target': {'box': example['detections'][example['target']], 'polygon': None}}
                with patch.object(backend, 'request', side_effect=[catalog, detection, recognition, catalog]) as request, patch.object(backend, 'image', return_value=png()):
                    telegram = FakeTelegram()
                    bot = Bot(telegram, backend, {1})
                    bot.handle(message('/start'))
                    self.assertEqual(backend.demo, bool(metadata))
                    self.assertIn('Демо' if metadata else 'не подтверждён', telegram.text())
                    self.assertNotIn('Примечание сервера', telegram.text())
                    bot.handle(callback(telegram.button(example['title'])))
                    self.assertEqual(bot.sessions[1].recognition, recognition)
                    self.assertEqual([c.args for c in request.call_args_list[1:]], [('/detect',), ('/identify',), ('/catalog',)])
                    sent = request.call_args_list[2].kwargs['data']
                    self.assertIn(f'det-{example["target"]}'.encode(), sent)
                    self.assertIn(b'name="exampleId"', sent)
                    self.assertNotIn(b'name="box"', sent)

    def test_heartbeat_only_after_valid_poll_and_atomic_failure_stays_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'health.json'
            path.write_text('old', encoding='utf-8')
            heartbeat = Heartbeat(path, 'revision', 123, 'demo')
            telegram, bot = Mock(), Mock()
            telegram.call.side_effect = [SafeError('conflict', status=409), {'bad': True}, [], KeyboardInterrupt()]
            observed = []
            with self.assertRaises(KeyboardInterrupt):
                poll(telegram, bot, sleep=lambda _: observed.append(path.read_text()), heartbeat=heartbeat)
            self.assertEqual(observed, ['old', 'old'])
            payload = json.loads(path.read_text())
            self.assertEqual({k: payload[k] for k in ('status', 'revision', 'botId', 'mode')},
                             {'status': 'ok', 'revision': 'revision', 'botId': 123, 'mode': 'demo'})
            self.assertTrue(payload['updatedAt'].endswith('Z'))
            old = path.read_bytes()
            telegram.call.side_effect = [[], KeyboardInterrupt()]
            with patch('bot.health.os.replace', side_effect=OSError('private-path')), self.assertRaises(KeyboardInterrupt):
                poll(telegram, bot, sleep=lambda _: observed.append(path.read_text()), heartbeat=heartbeat)
            self.assertEqual(path.read_bytes(), old)
            self.assertEqual(list(Path(tmp).iterdir()), [path])
            with patch('bot.health.os.fsync', side_effect=OSError('private-path')), self.assertRaises(SafeError):
                heartbeat.write()
            self.assertEqual(path.read_bytes(), old)
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_startup_checks_cannot_publish_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'health.json'
            path.write_text('old', encoding='utf-8')
            env = {'TELEGRAM_BOT_TOKEN': '123:abc', 'TELEGRAM_ALLOWED_USER_IDS': '1',
                   'BOT_BACKEND_MODE': 'http', 'BACKEND_URL': 'http://127.0.0.1:18701/v1',
                   'BACKEND_TOKEN': 'test', 'BOT_HEALTH_PATH': str(path)}
            for replies in ([{'id': True}], [{'id': 123}, {'url': 'https://example.org/webhook'}],
                            [SafeError('Telegram недоступен')]):
                with self.subTest(replies=replies):
                    backend, telegram = Mock(), Mock()
                    telegram.call.side_effect = replies
                    with patch.dict(os.environ, env, clear=True), patch('bot.__main__.HttpBackend', return_value=backend), patch('bot.__main__.Telegram', return_value=telegram), patch('bot.__main__.poll') as polling:
                        self.assertEqual(main([]), 2)
                    polling.assert_not_called()
                    backend.close.assert_called_once()
                    self.assertEqual(path.read_text(), 'old')

    def test_stop_finishes_active_handler_without_starting_queued_update(self):
        stop = Event()
        telegram, bot = Mock(), Mock()
        telegram.call.return_value = [{'update_id': 1}, {'update_id': 2}]
        bot.handle.side_effect = lambda _: stop.set()
        poll(telegram, bot, stop=stop)
        bot.handle.assert_called_once_with({'update_id': 1})
        telegram.call.assert_called_once()

    def test_config_and_check_config_do_not_write_health(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'missing' / 'health.json'
            env = {'TELEGRAM_BOT_TOKEN': '123:abc', 'TELEGRAM_ALLOWED_USER_IDS': '1',
                   'BOT_BACKEND_MODE': 'http', 'BACKEND_URL': 'http://127.0.0.1:18701/v1',
                   'BACKEND_TOKEN': 'test', 'BOT_HEALTH_PATH': str(path), 'RELEASE_SHA': 'revision'}
            config = Config.from_env(env)
            self.assertEqual(config.health_path, path)
            self.assertEqual(config.revision, 'revision')
            self.assertIsNone(Config.from_env({**env, 'BOT_HEALTH_PATH': ''}).health_path)
            with patch.dict(os.environ, env, clear=True), patch('bot.__main__.Telegram') as telegram:
                self.assertEqual(main(['--check-config']), 0)
                telegram.assert_not_called()
            self.assertFalse(path.parent.exists())

    def test_main_readiness_and_sigterm_close_backend(self):
        env = {'TELEGRAM_BOT_TOKEN': '123:abc', 'TELEGRAM_ALLOWED_USER_IDS': '1',
               'BOT_BACKEND_MODE': 'http', 'BACKEND_URL': 'http://127.0.0.1:18701/v1', 'BACKEND_TOKEN': 'test'}
        backend, telegram = Mock(), Mock()
        backend.demo = True
        telegram.call.side_effect = [{'id': 123}, {'url': ''}]
        handlers = {}

        def install(sig, handler):
            old = handlers.get(sig)
            handlers[sig] = handler
            return old

        def polling(*args, **kwargs):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            self.assertTrue(kwargs['stop'].is_set())
            backend.close.assert_not_called()

        with patch.dict(os.environ, env, clear=True), patch('bot.__main__.HttpBackend', return_value=backend), patch('bot.__main__.Telegram', return_value=telegram), patch('bot.__main__.signal.signal', side_effect=install), patch('bot.__main__.poll', side_effect=polling):
            self.assertEqual(main([]), 0)
        self.assertEqual([c.args[0] for c in telegram.call.call_args_list], ['getMe', 'getWebhookInfo'])
        backend.catalog.assert_called_once()
        backend.close.assert_called_once()
