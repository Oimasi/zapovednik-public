import subprocess
import json
import os
import socket
import sqlite3
import threading
import time
import unittest
import uuid
from contextlib import closing
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from test_api import ApiBase, multipart, png

MODEL_TOKEN = 'm' * 40
POLYGON = [[0.45, 0.16], [0.6, 0.2], [0.55, 0.78]]


class FakeModel(BaseHTTPRequestHandler):
    """Сервис модели по контракту backend; поведение задаёт тест через server.mode."""

    def log_message(self, format, *args):
        return

    def reply(self, status, data, content_type='application/json'):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except BrokenPipeError:
            pass  # backend уже закрыл соединение по своему таймауту

    def do_GET(self):
        self.reply(200 if self.server.mode != 'down' else 503, {'status': 'ok'})

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        message = BytesParser(policy=policy.default).parsebytes(
            b'Content-Type: ' + self.headers['Content-Type'].encode() + b'\r\n\r\n' + body)
        parts = {part.get_param('name', header='content-disposition'): part for part in message.iter_parts()}
        self.server.calls.append({'path': self.path, 'auth': self.headers['Authorization'], 'parts': {
            name: part.get_content() if name == 'image' else json.loads(part.get_content()) for name, part in parts.items()}})
        mode = self.server.mode
        if mode == 'slow':
            time.sleep(1)
        if mode == 'error':
            return self.reply(500, {'detail': 'boom'})
        if self.headers['Authorization'] != 'Bearer ' + MODEL_TOKEN:
            return self.reply(401, {'detail': 'auth'})
        if self.path == '/detect':
            data = {'imageW': 200, 'imageH': 200, 'model_version': 'yolo-test-1', 'instances': [
                {'instanceId': 'a', 'box': {'x': 0.1, 'y': 0.1, 'w': 0.4, 'h': 0.5}, 'polygon': POLYGON, 'score': 0.96},
                {'instanceId': 'b', 'box': {'x': 0.5, 'y': 0.2, 'w': 0.5, 'h': 0.6}, 'polygon': None, 'score': 0.5}]}
        else:
            box = json.loads(parts['box'].get_content())
            data = {'side': 'left', 'isNewSuspected': False, 'model_version': 'reid-test-1',
                    'candidates': [{'individualId': 'buran', 'confidence': 0.08}, {'individualId': 'kovyl', 'confidence': 0.87}],
                    'target': {'box': box, 'polygon': POLYGON}}
        if mode == 'invalid':
            try:
                data = self.server.invalid(data)
            except KeyError:
                pass  # подмена относится к другому ответу (detect/identify)
        self.reply(200, data)


class ModelModeTests(ApiBase):
    """MODEL_URL указывает на фейковый сервис модели на loopback."""

    def configure(self, config):
        from dataclasses import replace
        return replace(config, model_url=self.model_url, model_token=MODEL_TOKEN)

    def setUp(self):
        self.model = ThreadingHTTPServer(('127.0.0.1', 0), FakeModel)
        self.model.mode, self.model.calls = 'ok', []
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.model_url = 'http://127.0.0.1:%d' % self.model.server_address[1]
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.model.shutdown()
        self.model.server_close()

    def detect(self, file=None, actor='bot', cookie=None, fields=None):
        values = {} if file is not None else {'exampleId': self.example['id']}
        values.update(fields or {})
        body, content_type = multipart(values, file)
        return self.call('POST', '/v1/detect', body, actor=actor, cookie=cookie, headers={'Content-Type': content_type})

    def test_health_and_catalog_flags(self):
        status, _, health = self.call('GET', '/health', actor=None)
        self.assertEqual((status, health), (200, {'status': 'ok', 'mode': 'model', 'revision': 'test-revision',
                                                  'model': 'ok', 'catalog': 'demo'}))
        self.assertEqual((self.catalog['mode'], self.catalog['demo'], self.catalog['note']), ('model', True, 'Демо-каталог'))

    def test_notes_accept_registered_horse_id_before_and_after_restart(self):
        before = self.call('GET', '/v1/catalog', actor='web')[1]['Set-Cookie'].split(';')[0]
        photos = [self.identify(actor='web', cookie=before, file=png())[2]['requestId'] for _ in range(3)]
        with patch.dict(os.environ, OPERATOR_CODE='example-test-code'), patch.object(self.server.store.model, 'register',
                          side_effect=lambda name, horse_id, images, boxes: (200, {'individualId': horse_id, 'n_used': 3})):
            status, _, result = self.call('POST', '/v1/individuals',
                                          {'name': 'Условная', 'requestIds': photos, 'channel': 'web'}, actor='web', cookie=before,
                                          headers={'X-Operator-Code': 'example-test-code'})
        self.assertEqual(status, 200)
        horse_id = result['individual']['id']
        notes_path = f'/v1/catalog/{horse_id}/notes'
        headers = {'Origin': self.config.public_origin, 'Idempotency-Key': str(uuid.uuid4())}
        status, _, note = self.call('POST', notes_path, {'text': 'Наблюдение'}, actor='web', cookie=before, headers=headers)
        self.assertEqual(status, 201)
        self.stop()
        self.start()
        self.assertEqual(self.call('GET', notes_path, actor='web')[2], {'notes': [{**note, 'canDelete': False}]})

    def test_empty_model_candidates_allow_unknown_not_confirm(self):
        self.model.mode = 'invalid'
        self.model.invalid = lambda data: {**data, 'candidates': [], 'isNewSuspected': True}
        recognition = self.identify()[2]
        self.assertEqual(recognition['candidates'], [])
        self.assertEqual(self.decision(recognition, 'confirm', 'kovyl')[0], 400)
        self.assertEqual(self.decision(recognition, 'unknown')[0], 200)

    def test_detect_then_identify_by_instance_and_decision(self):
        status, _, detection = self.detect(file=png())
        self.assertEqual(status, 200)
        self.assertEqual((detection['imageW'], detection['imageH'], len(detection['instances'])), (200, 200, 2))
        first = detection['instances'][0]
        self.assertEqual((first['polygon'], first['score']), (POLYGON, 0.96))
        self.assertRegex(first['instanceId'], '^[a-f0-9]{32}-0$')
        call = self.model.calls[-1]
        self.assertEqual((call['path'], call['auth'], call['parts']['image']), ('/detect', 'Bearer ' + MODEL_TOKEN, png()))
        body, content_type = multipart({'channel': 'telegram', 'instanceId': first['instanceId']}, png())
        status, _, recognition = self.call('POST', '/v1/identify', body, headers={'Content-Type': content_type})
        self.assertEqual(status, 200)
        self.assertEqual(set(recognition), {'requestId', 'createdAt', 'side', 'candidates', 'isNewSuspected', 'target'})
        self.assertEqual(recognition['candidates'], [{'individualId': 'kovyl', 'confidence': 0.87},
                                                     {'individualId': 'buran', 'confidence': 0.08}])
        self.assertEqual((recognition['side'], recognition['target']['polygon']), ('left', POLYGON))
        call = self.model.calls[-1]
        self.assertEqual((call['path'], call['parts']['box'], call['parts']['polygon']), ('/identify', first['box'], POLYGON))
        saved = self.decision(recognition)
        self.assertEqual((saved[0], saved[2]['individualId']), (200, 'kovyl'))
        stored = self.call('GET', '/v1/requests/' + recognition['requestId'])[2]
        self.assertEqual(stored['recognition'], recognition)
        with closing(sqlite3.connect(self.config.db_path)) as db:
            metadata = json.loads(db.execute('SELECT metadata FROM requests WHERE id=?', (recognition['requestId'],)).fetchone()[0])
            self.assertEqual((metadata['method'], metadata['model']['version']), ('model', 'reid-test-1'))
            self.assertIn('latencyMs', metadata['model'])
            self.assertEqual(json.loads(metadata['model']['response'])['model_version'], 'reid-test-1')
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('DELETE FROM detections')
        text = self.call('GET', '/metrics')[2].decode()
        self.assertIn('cushki_backend_info{mode="model",revision="test-revision"} 1', text)
        self.assertIn('cushki_model_requests_total{operation="detect",outcome="success"} 1', text)
        self.assertIn('cushki_model_duration_seconds_count{operation="identify"} 1', text)
        self.assertNotIn(first['instanceId'], text)

    def test_identify_by_box_and_example_go_to_model(self):
        box = {'x': 0.2, 'y': 0.2, 'w': 0.5, 'h': 0.5}
        status, _, recognition = self.identify(file=png(), fields={'box': box})
        self.assertEqual((status, recognition['target']['box']), (200, box))
        self.assertEqual(self.model.calls[-1]['parts']['polygon'], None)
        # Готовый пример тоже идёт в модель, а не читает demo-answer.
        status, _, recognition = self.identify(fields={'box': box})
        self.assertEqual((status, recognition['candidates'][0]['individualId']), (200, 'kovyl'))

    def test_foreign_or_stale_instance_is_rejected(self):
        detection = self.detect(file=png())[2]
        instance_id = detection['instances'][0]['instanceId']
        other = png(210, 200)
        cookie = self.call('GET', '/v1/catalog', actor='web')[1]['Set-Cookie'].split(';')[0]
        for file, actor, value in ((other, 'bot', instance_id), (png(), 'web', instance_id),
                                   (png(), 'bot', instance_id[:-1] + '9'), (png(), 'bot', 'not-an-instance')):
            body, content_type = multipart({'channel': 'telegram' if actor == 'bot' else 'web', 'instanceId': value}, file)
            response = self.call('POST', '/v1/identify', body, actor=actor, cookie=cookie, headers={'Content-Type': content_type})
            self.assertEqual(response[0], 400, value)
        body, content_type = multipart({'channel': 'telegram', 'instanceId': instance_id, 'box': self.box})
        self.assertEqual(self.call('POST', '/v1/identify', body, headers={'Content-Type': content_type})[0], 400)

    def assert_model_unavailable(self):
        def counts():
            with closing(sqlite3.connect(self.config.db_path)) as db:
                return [db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in ('requests', 'detections')]
        before = counts()
        for response in (self.detect(file=png()), self.identify(file=png())):
            self.assertEqual(response[0], 503)
            self.assertEqual(response[2]['error']['code'], 'model_unavailable')
            self.assertNotIn('127.0.0.1', json.dumps(response[2], ensure_ascii=False))
        self.assertEqual(counts(), before)

    def test_invalid_model_responses_are_503(self):
        invalid = [
            lambda d: {**d, 'candidates': [{'individualId': 'stranger', 'confidence': 0.9}]},
            lambda d: {**d, 'candidates': [{'individualId': 'kovyl', 'confidence': 1.5}]},
            lambda d: {**d, 'candidates': [{'individualId': 'kovyl', 'confidence': 0.5}] * 2},
            lambda d: {**d, 'imageW': 999},
            lambda d: {**d, 'instances': [{**d['instances'][0], 'box': {'x': 0.9, 'y': 0, 'w': 0.5, 'h': 1}}]},
            lambda d: {**d, 'instances': [{**d['instances'][0], 'polygon': [[0, 0], [1, 1]]}]},
            lambda d: {k: v for k, v in d.items() if k != 'model_version'},
            lambda d: {**d, 'side': 'top'},
        ]
        self.model.mode = 'invalid'
        for change in invalid:
            self.model.invalid = change
            # Каждая подмена ломает хотя бы один из двух ответов; другой может пройти.
            responses = [self.detect(file=png())[0], self.identify(file=png())[0]]
            self.assertIn(503, responses, change)
        self.model.invalid = lambda d: b'not json'
        self.assert_model_unavailable()
        self.model.mode = 'error'
        self.assert_model_unavailable()
        self.assertIn('cushki_model_requests_total{operation="identify",outcome="unavailable"} 1',
                      self.call('GET', '/metrics')[2].decode())

    def test_model_timeout_is_503(self):
        self.model.mode = 'slow'
        with patch('backend.model.DETECT_TIMEOUT', 0.3), patch('backend.model.IDENTIFY_TIMEOUT', 0.3):
            started = time.monotonic()
            self.assert_model_unavailable()
            self.assertLess(time.monotonic() - started, 2.5)
        self.assertIn('cushki_model_requests_total{operation="detect",outcome="timeout"} 1',
                      self.call('GET', '/metrics')[2].decode())

    def test_model_unreachable_is_503_and_health_reports_it(self):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            closed = 'http://127.0.0.1:%d' % probe.getsockname()[1]
        self.server.store.model.port = int(closed.rsplit(':', 1)[1])
        self.server.store.model.health_checked = float('-inf')
        self.assert_model_unavailable()
        status, _, health = self.call('GET', '/health', actor=None)
        self.assertEqual((status, health['status'], health['model']), (200, 'ok', 'unavailable'))

    def test_model_catalog_path_and_config(self):
        from backend.server import Config, Store
        from backend.metrics import Metrics
        from dataclasses import replace
        source = {'file': 'f.jpg', 'page': 'https://e.test/p', 'author': 'A', 'license': 'CC0', 'licenseUrl': 'https://e.test/l'}
        catalog = {'note': 'Реальные особи', 'examples': [], 'individuals': [{
            'id': 'h-1', 'code': '01', 'name': 'Первая', 'sex': 'кобыла', 'born': 2015, 'references': [
                {'id': 'h-1-l', 'image': 'real/h-1-l.png', 'thumb': 'real/h-1-l.png', 'view': 'бок', 'side': 'left', 'source': source}]}]}
        path = self.root / 'catalog.json'
        path.write_text(json.dumps(catalog), encoding='utf-8')
        store = Store(replace(self.config, model_catalog_path=path, db_path=self.root / 'other.sqlite'), Metrics())
        self.assertEqual((store.catalog['mode'], store.catalog['demo'], store.catalog['note']), ('model', False, 'Реальные особи'))
        self.assertEqual(store.catalog['individuals'][0]['references'][0]['image'], '/v1/media/h-1-l.jpg')
        self.assertEqual(store.ids, ['h-1'])
        for bad in ({**catalog, 'individuals': []},
                    {**catalog, 'individuals': [{**catalog['individuals'][0], 'references': [
                        {**catalog['individuals'][0]['references'][0], 'side': 'front'}]}]},
                    {**catalog, 'individuals': [{**catalog['individuals'][0], 'references': [
                        {**catalog['individuals'][0]['references'][0], 'image': '../secret.png'}]}]}):
            path.write_text(json.dumps(bad), encoding='utf-8')
            with self.assertRaises(ValueError):
                Store(replace(self.config, model_catalog_path=path, db_path=self.root / 'other.sqlite'), Metrics())
        env = {'BACKEND_TOKEN': 'b' * 40, 'WEB_PROXY_TOKEN': 'w' * 40, 'WEB_SESSION_SECRET': 's' * 40}
        self.assertEqual(Config.from_env({**env, 'MODEL_URL': self.model_url, 'MODEL_TOKEN': MODEL_TOKEN}).model_url, self.model_url)
        for change in ({'MODEL_URL': self.model_url}, {'MODEL_URL': self.model_url, 'MODEL_TOKEN': 'short'},
                       {'MODEL_URL': self.model_url, 'MODEL_TOKEN': 'b' * 40}, {'MODEL_TOKEN': MODEL_TOKEN},
                       {'MODEL_URL': 'http://10.0.0.5:8000', 'MODEL_TOKEN': MODEL_TOKEN},
                       {'MODEL_URL': self.model_url + '/path', 'MODEL_TOKEN': MODEL_TOKEN},
                       {'MODEL_CATALOG_PATH': str(path)}):
            with self.assertRaises(ValueError):
                Config.from_env({**env, **change})
        self.assertEqual(Config.from_env({**env, 'MODEL_URL': 'https://gpu.example.test', 'MODEL_TOKEN': MODEL_TOKEN}).model_token, MODEL_TOKEN)


class RealCatalogTests(ApiBase):
    """MODEL_CATALOG_PATH в формате catalog-v1: null в source, card, фото в refs/ рядом с каталогом."""

    def configure(self, config):
        from dataclasses import replace
        self.model = ThreadingHTTPServer(('127.0.0.1', 0), FakeModel)
        self.model.mode, self.model.calls = 'ok', []
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        folder = self.root / 'catalog-v1'
        (folder / 'refs' / 'thumbs').mkdir(parents=True)
        (folder / 'refs' / 'kovyl-1.jpg').write_bytes(png())
        (folder / 'refs' / 'example-1.jpg').write_bytes(png())
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'escape.jpg').write_bytes(png())
        if os.name == 'nt':
            # NTFS junction реально перенаправляет чтение за пределы каталога без SeCreateSymbolicLinkPrivilege.
            junction = folder / 'refs' / 'escape'
            subprocess.run(f'cmd.exe /d /c mklink /J "{junction}" "{outside}"', check=True, capture_output=True)
            escape = 'refs/escape/escape.jpg'
        else:
            (folder / 'refs' / 'escape.jpg').symlink_to(outside / 'escape.jpg')
            escape = 'refs/escape.jpg'
        self.assertEqual((folder / escape).resolve(), outside / 'escape.jpg')
        self.assertEqual((folder / escape).read_bytes(), png())
        source = {'file': 'CRL_1.JPG', 'page': None, 'author': None, 'license': 'Фото заповедника', 'licenseUrl': None,
                  'sourcePath': 'Фотобанк/CRL_1.JPG'}
        self.card = {'sex': 'самец', 'birthDate': '2016-05-01', 'sire': {'studbook': '1', 'name': 'А'}, 'deathDate': None}
        reference = {'image': 'refs/kovyl-1.jpg', 'thumb': 'refs/thumbs/kovyl-1.jpg', 'view': 'весна', 'side': 'unknown',
                     'targetBox': '0.1,0.1,0.5,0.5'}
        catalog = {'note': 'Реальные особи', 'individuals': [
            {'id': 'kovyl', 'code': '1', 'name': 'Ковыль', 'sex': 'жеребец', 'born': 2016, 'card': self.card,
             'references': [{**reference, 'id': 'kovyl-1', 'source': source},
                            {**reference, 'id': 'kovyl-2', 'image': escape, 'source': {'license': 'x'}}]},
            {'id': 'buran', 'code': '2', 'name': 'Буран', 'sex': 'жеребец', 'born': 2015,
             'references': [{**reference, 'id': 'buran-1', 'image': 'refs/missing.jpg', 'source': source}]}],
            'examples': [{'id': 'example-1', 'image': 'refs/example-1.jpg', 'thumb': 'refs/thumbs/example-1.jpg',
                          'source': source, 'title': 'Пример', 'detections': [{'x': 0.1, 'y': 0.1, 'w': 0.5, 'h': 0.5}],
                          'target': 0, 'truthIdentity': 'kovyl'}]}
        path = folder / 'catalog.json'
        path.write_text(json.dumps(catalog, ensure_ascii=False), encoding='utf-8')
        return replace(config, model_url='http://127.0.0.1:%d' % self.model.server_address[1], model_token=MODEL_TOKEN,
                       model_catalog_path=path)

    def tearDown(self):
        super().tearDown()
        self.model.shutdown()
        self.model.server_close()

    def test_null_sources_card_media_and_hidden_truth(self):
        self.assertEqual((self.status, self.catalog['mode'], self.catalog['demo']), (200, 'model', False))
        individual = self.catalog['individuals'][0]
        self.assertEqual(individual['card'], self.card)
        self.assertEqual(individual['references'][0]['source']['page'], None)
        self.assertNotIn('truthIdentity', json.dumps(self.catalog))
        self.assertEqual(self.call('GET', '/health', actor=None)[2]['catalog'], 'model')
        status, headers, data = self.call('GET', '/v1/media/kovyl-1.jpg')
        self.assertEqual((status, headers['Content-Type'], data), (200, 'image/png', png()))
        self.assertEqual(self.call('GET', '/v1/media/example-1.jpg')[0], 200)
        self.assertNotEqual(self.call('GET', '/v1/media/kovyl-2.jpg')[0], 200)  # symlink за пределы каталога
        self.assertEqual(self.call('GET', '/v1/media/buran-1.jpg')[0], 503)
        for path in ('/v1/media/escape.jpg', '/v1/media/catalog.jpg', '/v1/media/..%2fcatalog.json'):
            self.assertEqual(self.call('GET', path)[0], 404)
        # Пример идёт в модель по байтам из папки каталога.
        status, _, recognition = self.identify(fields={'box': {'x': 0.1, 'y': 0.1, 'w': 0.5, 'h': 0.5}})
        self.assertEqual((status, recognition['candidates'][0]['individualId']), (200, 'kovyl'))
        self.assertEqual(self.model.calls[-1]['parts']['image'], png())


class DemoV2Tests(ApiBase):
    def detect(self, file=None, fields=None):
        values = {} if file is not None else {'exampleId': self.example['id']}
        values.update(fields or {})
        body, content_type = multipart(values, file)
        return self.call('POST', '/v1/detect', body, headers={'Content-Type': content_type})

    def test_demo_v2_detect_identify_format_and_flags(self):
        self.assertEqual(self.call('GET', '/health', actor=None)[2]['mode'], 'demo')
        self.assertEqual((self.catalog['mode'], self.catalog['demo']), ('demo', True))
        sides = {r['side'] for i in self.catalog['individuals'] for r in i['references']}
        self.assertTrue(sides <= {'left', 'right', 'unknown'} and sides)
        status, _, detection = self.detect()
        self.assertEqual((status, detection['imageW'], detection['imageH']), (200, 200, 200))
        self.assertEqual([i['box'] for i in detection['instances']],
                         [{k: float(v) for k, v in box.items()} for box in self.example['detections']])
        target = detection['instances'][self.example['target']]
        body, content_type = multipart({'channel': 'telegram', 'exampleId': self.example['id'], 'instanceId': target['instanceId']})
        status, _, recognition = self.call('POST', '/v1/identify', body, headers={'Content-Type': content_type})
        self.assertEqual(status, 200)
        answer = self.server.store.examples[self.example['id']]['answer']
        self.assertEqual({k: recognition[k] for k in ('side', 'candidates', 'isNewSuspected')}, answer)
        self.assertEqual(recognition['target'], {'box': target['box'], 'polygon': None})
        other = detection['instances'][(self.example['target'] + 1) % len(detection['instances'])]
        if other is not target:
            body, content_type = multipart({'channel': 'telegram', 'exampleId': self.example['id'], 'instanceId': other['instanceId']})
            self.assertEqual(self.call('POST', '/v1/identify', body, headers={'Content-Type': content_type})[0], 400)
        # Без модели у своего фото нет детектора: пустой список, клиент рисует рамку сам.
        status, _, detection = self.detect(file=png())
        self.assertEqual((status, detection['instances']), (200, []))
        recognition = self.identify(file=png())[2]
        self.assertEqual(len(recognition['candidates']), 3)
        self.assertTrue(all(0 <= c['confidence'] <= 1 for c in recognition['candidates']))
        self.assertEqual((recognition['side'], recognition['isNewSuspected']), ('unknown', False))
        self.assertEqual(self.identify(file=png(), fields={'box': {'x': 0, 'y': 0, 'w': 0.05, 'h': 0.05}})[0], 400)

    def test_detect_channel_optional_but_checked(self):
        self.assertEqual(self.detect(fields={'channel': 'telegram'})[0], 200)
        self.assertEqual(self.detect(fields={'channel': 'web'})[0], 403)
        self.assertEqual(self.detect(file=png(), fields={'exampleId': self.example['id']})[0], 400)
        body, content_type = multipart({'channel': 'telegram'})
        self.assertEqual(self.call('POST', '/v1/detect', body, headers={'Content-Type': content_type})[0], 400)


if __name__ == '__main__':
    unittest.main()
