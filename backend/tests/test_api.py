import concurrent.futures
import http.client
import socket
import json
import sqlite3
import struct
import tempfile
import threading
import unittest
import uuid
import zlib
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path


def png(width=200, height=200):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\0' + b'\x80' * width * 3) * height)) + chunk(b'IEND', b''))


def multipart(fields, file=None, filename='photo.png', mime='image/png'):
    boundary = 'test-boundary-1234'
    parts = []
    for name, value in fields.items():
        value = value if isinstance(value, str) else json.dumps(value)
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + value.encode() + b'\r\n')
    if file is not None:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'.encode() + file + b'\r\n')
    return b''.join(parts) + f'--{boundary}--\r\n'.encode(), 'multipart/form-data; boundary=' + boundary


class ApiBase(unittest.TestCase):
    """Временная БД, ассеты и настоящий loopback HTTP; configure() меняет конфиг в наследниках."""

    def configure(self, config):
        return config

    def setUp(self):
        from backend.server import Config, create_server
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = Config(host='127.0.0.1', port=0, bot_token='b' * 40, web_token='w' * 40,
                             session_secret='s' * 40, db_path=self.root / 'demo.sqlite', assets_path=self.root / 'assets',
                             public_origin='https://cushki.example', revision='test-revision')
        self.config = self.configure(self.config)
        self.create_server = create_server
        self.start()
        self.cookie = None
        self.status, _, self.catalog = self.call('GET', '/v1/catalog')
        self.example = self.catalog['examples'][0]
        self.box = self.example['detections'][self.example['target']]
        photo = self.config.assets_path / 'demo/photos' / (self.example['id'] + '.jpg')
        photo.parent.mkdir(parents=True)
        photo.write_bytes(png())

    def start(self):
        self.server = self.create_server(self.config)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def tearDown(self):
        self.stop()
        self.temp.cleanup()

    def call(self, method, path, body=None, *, actor='bot', cookie=None, headers=None):
        h = {}
        if actor:
            h['Authorization'] = 'Bearer ' + (self.config.bot_token if actor == 'bot' else self.config.web_token)
        if cookie:
            h['Cookie'] = cookie
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        h.update(headers or {})
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        conn.request(method, path, body=body, headers=h)
        response = conn.getresponse()
        data, response_headers = response.read(), dict(response.getheaders())
        status = response.status
        conn.close()
        if response_headers.get('Content-Type', '').startswith('application/json'):
            data = json.loads(data)
        return status, response_headers, data

    def identify(self, *, actor='bot', cookie=None, file=None, fields=None, headers=None):
        values = {'channel': 'telegram' if actor == 'bot' else 'web', 'box': self.box}
        if file is None:
            values['exampleId'] = self.example['id']
        values.update(fields or {})
        body, content_type = multipart(values, file)
        return self.call('POST', '/v1/identify', body, actor=actor, cookie=cookie,
                         headers={'Content-Type': content_type, **(headers or {})})

    def decision(self, recognition, kind='confirm', individual=None, key=None, actor='bot', cookie=None):
        if kind == 'confirm' and individual is None:
            individual = recognition['candidates'][0]['individualId']
        return self.call('POST', '/v1/requests/' + recognition['requestId'] + '/decisions',
                         {'type': kind, 'individualId': individual, 'channel': 'telegram' if actor == 'bot' else 'web'},
                         actor=actor, cookie=cookie, headers={'Idempotency-Key': key or str(uuid.uuid4())})


class ApiTests(ApiBase):
    def test_health_catalog_auth_and_media(self):
        status, headers, health = self.call('GET', '/health', actor=None)
        self.assertEqual((status, health), (200, {'status': 'ok', 'mode': 'demo', 'revision': 'test-revision'}))
        self.assertEqual(self.call('GET', '/v1/catalog', actor=None)[0], 401)
        self.assertEqual(self.call('GET', '/v1/catalog', headers={'Authorization': 'Bearer wrong'})[0], 401)
        self.assertEqual(self.status, 200)
        self.assertEqual((self.catalog['mode'], self.catalog['demo']), ('demo', True))
        self.assertEqual(self.catalog['note'], 'Демо')
        self.assertNotIn('Commons', self.catalog['note'])
        self.assertNotIn('SHA256', self.catalog['note'])
        self.assertEqual(len(self.catalog['individuals']), 6)
        photos = [r for i in self.catalog['individuals'] for r in i['references']] + self.catalog['examples']
        self.assertEqual(len(photos), 22)
        for photo in photos:
            self.assertNotIn('answer', photo)
            self.assertTrue(photo['image'].startswith('/v1/media/'))
            self.assertEqual(photo['image'], photo['thumb'])
            self.assertIn('licenseUrl', photo['source'])
        status, headers, data = self.call('GET', self.example['image'])
        self.assertEqual((status, headers['Content-Type'], data), (200, 'image/png', png()))
        for path in ('/v1/media/../demo.sqlite', '/v1/media/%2e%2e%2fsecret.jpg', '/v1/media/demo.sqlite', '/v1/media/no.jpg'):
            self.assertEqual(self.call('GET', path)[0], 404)

    def test_sessions_csrf_and_actor_cannot_be_selected_by_channel(self):
        status, headers, _ = self.call('GET', '/v1/catalog', actor='web')
        cookie = headers['Set-Cookie'].split(';')[0]
        for flag in ('HttpOnly', 'Secure', 'SameSite=Lax', 'Path=/api'):
            self.assertIn(flag, headers['Set-Cookie'])
        status, _, recognition = self.identify(actor='web', cookie=cookie)
        self.assertEqual(status, 200)
        path = '/v1/requests/' + recognition['requestId']
        self.assertEqual(self.call('GET', path, actor='web', cookie=cookie)[0], 200)
        self.assertEqual(self.call('GET', path, actor='web')[0], 404)
        self.assertEqual(self.call('GET', path)[0], 404)
        other = self.call('GET', '/v1/catalog', actor='web')[1]['Set-Cookie'].split(';')[0]
        self.assertEqual(self.call('GET', path, actor='web', cookie=other)[0], 404)
        self.assertEqual(self.decision(recognition, actor='web', cookie=other)[0], 404)
        self.assertEqual(self.identify(actor='web', cookie=cookie, headers={'Origin': 'https://evil.test'})[0], 403)
        self.assertEqual(self.identify(actor='web', cookie=cookie, headers={'Origin': self.config.public_origin})[0], 200)
        self.assertEqual(self.identify(fields={'channel': 'web'})[0], 403)
        self.assertEqual(self.identify(actor='web', cookie=cookie, fields={'channel': 'telegram'})[0], 403)
        self.assertEqual(self.call('GET', path, actor='web', cookie=cookie + 'x')[0], 404)

    def test_same_input_candidates_new_request_and_immutable_persistence(self):
        cookie = self.call('GET', '/v1/catalog', actor='web')[1]['Set-Cookie'].split(';')[0]
        a = self.identify(file=png())[2]
        b = self.identify(actor='web', cookie=cookie, file=png())[2]
        self.assertEqual(a['candidates'], b['candidates'])
        self.assertNotEqual(a['requestId'], b['requestId'])
        key = str(uuid.uuid4())
        saved = self.decision(a, key=key)
        self.assertEqual(saved[0], 200)
        self.assertIs(saved[2]['persistent'], True)
        retry = self.decision(a, key=key)
        self.assertEqual((saved[0], saved[2]), (retry[0], retry[2]))
        self.assertEqual(self.decision(a, 'unknown', key=key)[0], 409)
        self.assertEqual(self.decision(a, 'unknown')[0], 200)
        self.assertEqual(self.decision(a, 'correct', a['candidates'][1]['individualId'])[0], 200)
        self.stop()
        self.start()
        result = self.call('GET', '/v1/requests/' + a['requestId'])[2]
        self.assertEqual(result['recognition'], a)
        self.assertEqual(len(result['decisions']), 3)
        self.assertNotIn('persistent', result['decisions'][0])
        self.assertEqual(self.call('GET', '/v1/requests/' + b['requestId'], actor='web', cookie=cookie)[0], 200)
        with closing(sqlite3.connect(self.config.db_path)) as db:
            original, box = db.execute('SELECT original, box FROM requests WHERE id=?', (a['requestId'],)).fetchone()
            self.assertEqual(original, png())
            self.assertEqual(json.loads(box), self.box)
            for table in ('requests', 'decisions'):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(f'DELETE FROM {table}')
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE requests SET original=?', (b'replaced',))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE decisions SET result='{}'")

    def test_atomic_idempotency(self):
        recognition = self.identify()[2]
        key = str(uuid.uuid4())
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.decision(recognition, key=key), range(6)))
        self.assertTrue(all(r[0] == 200 for r in results))
        self.assertEqual(len({r[2]['decisionId'] for r in results}), 1)
        self.assertEqual(len(self.call('GET', '/v1/requests/' + recognition['requestId'])[2]['decisions']), 1)

    def test_target_decision_and_json_validation(self):
        recognition = self.identify()[2]
        first, second = (c['individualId'] for c in recognition['candidates'][:2])
        for kind, individual in [('bad', None), ('confirm', 'not-real'), ('confirm', second),
                                 ('correct', first), ('unknown', 'kovyl'), ('correct', [])]:
            self.assertEqual(self.decision(recognition, kind, individual)[0], 400)
        self.assertEqual(self.decision(recognition, key='not-uuid')[0], 400)
        path = '/v1/requests/' + recognition['requestId'] + '/decisions'
        for raw in (b'{', b'[]', b'{"type":NaN}', b'{"type":"unknown","type":"confirm"}'):
            self.assertEqual(self.call('POST', path, raw, headers={'Content-Type': 'application/json', 'Idempotency-Key': str(uuid.uuid4())})[0], 400)
        for box in ({'x': 0, 'y': 0, 'w': 0, 'h': 1}, {'x': False, 'y': 0, 'w': 1, 'h': 1},
                    {'x': 0, 'y': 0, 'w': 2, 'h': 1}, 'NaN', {'x': 0, 'y': 0, 'w': 1, 'h': 1}):
            self.assertEqual(self.identify(fields={'box': box})[0], 400)
        self.assertEqual(self.identify(fields={'exampleId': 'absent'})[0], 400)

    def test_multipart_file_limits_mime_and_parse(self):
        for data in (b'not-photo', png(199, 200), png()[:-5]):
            self.assertEqual(self.identify(file=data)[0], 400)
        self.assertEqual(self.identify(file=png(), fields={'exampleId': self.example['id']})[0], 400)
        body, content_type = multipart({'channel': 'telegram', 'box': self.box}, png(), mime='image/jpeg')
        self.assertEqual(self.call('POST', '/v1/identify', body, headers={'Content-Type': content_type})[0], 400)
        body, content_type = multipart({'channel': 'telegram', 'box': self.box}, png(), filename='../photo.png')
        self.assertEqual(self.call('POST', '/v1/identify', body, headers={'Content-Type': content_type})[0], 400)
        self.assertEqual(self.call('POST', '/v1/identify', b'', headers={'Content-Type': 'multipart/form-data', 'Content-Length': str(21 * 1024 * 1024)})[0], 413)
        for raw in (b'bad', body[:-15]):
            self.assertEqual(self.call('POST', '/v1/identify', raw, headers={'Content-Type': content_type})[0], 400)
        self.assertEqual(self.call('POST', '/v1/identify', b'{}', headers={'Content-Type': 'application/json'})[0], 415)

    def test_malformed_http_headers_and_unicode_auth_stay_safe(self):
        self.assertEqual(self.call('GET', '/v1/catalog', headers={'Authorization': 'Bearer \xe9'})[0], 401)
        status, headers, _ = self.call('GET', '/v1/catalog', actor='web', cookie='cushki_session=\xe9.bad.signature')
        self.assertEqual(status, 200)
        self.assertIn('Set-Cookie', headers)
        for content_length in ('-1', 'bad', '99999999999999999999'):
            self.assertEqual(self.call('POST', '/v1/identify', b'', headers={
                'Content-Type': 'multipart/form-data; boundary=abc', 'Content-Length': content_length})[0], 400)
        self.assertEqual(self.call('POST', '/v1/identify', b'', headers={
            'Content-Type': 'multipart/form-data; boundary=abc', 'Transfer-Encoding': 'chunked'})[0], 400)

    def test_slow_incomplete_body_times_out_and_storage_errors_are_safe(self):
        with patch('backend.server.BODY_TIMEOUT', 0.15):
            with socket.create_connection(self.server.server_address, timeout=3) as client:
                client.sendall(('POST /v1/identify HTTP/1.0\r\nAuthorization: Bearer ' + self.config.bot_token
                                + '\r\nContent-Type: multipart/form-data; boundary=abc\r\nContent-Length: 100\r\n\r\nx').encode())
                self.assertIn(b' 408 ', client.recv(4096))
        with patch.object(self.server.store, 'connect', side_effect=sqlite3.OperationalError('private path/token')):
            status, _, result = self.call('GET', '/health', actor=None)
            self.assertEqual(status, 503)
            self.assertNotIn('private', json.dumps(result))

    def test_request_and_media_absent_source_are_not_fabricated(self):
        self.assertEqual(self.call('GET', '/v1/requests/' + str(uuid.uuid4()))[0], 404)
        photo = self.catalog['individuals'][0]['references'][0]
        self.assertEqual(self.call('GET', photo['image'])[0], 503)
        self.assertNotIn('answer', json.dumps(self.catalog))

    def test_empty_candidates_allow_unknown_and_correct_but_not_confirm(self):
        answer = {'side': 'unknown', 'candidates': [], 'isNewSuspected': True}
        example = dict(self.server.store.examples[self.example['id']], answer=answer)
        self.server.store.examples[self.example['id']] = example
        recognition = self.identify()[2]
        self.assertEqual(recognition['candidates'], [])
        self.assertEqual(self.decision(recognition, 'confirm', 'kovyl')[0], 400)
        self.assertEqual(self.decision(recognition, 'unknown')[0], 200)
        self.assertEqual(self.decision(recognition, 'correct', 'kovyl')[0], 200)

    def test_duplicate_fields_large_mime_and_decision_body(self):
        body, content_type = multipart({'box': self.box, 'channel': 'telegram', 'exampleId': self.example['id']})
        duplicate = body.replace(b'name="exampleId"', b'name="channel"')
        self.assertEqual(self.call('POST', '/v1/identify', duplicate, headers={'Content-Type': content_type})[0], 400)
        oversized = body.replace(b'name="exampleId"', b'name="exampleId"; unused="' + b'x' * 4096 + b'"')
        self.assertEqual(self.call('POST', '/v1/identify', oversized, headers={'Content-Type': content_type})[0], 400)
        recognition = self.identify()[2]
        path = '/v1/requests/' + recognition['requestId'] + '/decisions'
        self.assertEqual(self.call('POST', path, b'x' * 4097, headers={'Content-Type': 'application/json'})[0], 413)

    def test_bounded_threads_reject_overload(self):
        for _ in range(8):
            self.assertTrue(self.server.slots.acquire(blocking=False))
        try:
            self.assertEqual(self.call('GET', '/health', actor=None)[0], 503)
        finally:
            for _ in range(8):
                self.server.slots.release()

    def test_failed_save_is_not_acknowledged_as_persistent(self):
        recognition = self.identify()[2]
        with patch.object(self.server.store, 'connect', side_effect=sqlite3.OperationalError('private path/token')):
            status, _, result = self.decision(recognition)
            self.assertEqual(status, 503)
            self.assertNotIn('persistent', result)
            self.assertNotIn('private', json.dumps(result))
        self.assertEqual(self.call('GET', '/v1/requests/' + recognition['requestId'])[2]['decisions'], [])

    def test_storage_quota_rejects_new_original_without_changing_old_records(self):
        recognition = self.identify()[2]
        key = str(uuid.uuid4())
        saved = self.decision(recognition, key=key)[2]
        original = self.call('GET', '/v1/requests/' + recognition['requestId'])[2]
        before = self.config.db_path.stat().st_size
        self.server.store.config = replace(self.config, max_storage_bytes=before + 1)
        for response in (self.identify(file=png()), self.decision(recognition, 'unknown')):
            self.assertEqual(response[0], 507)
            self.assertEqual(response[2]['error']['code'], 'storage_full')
            self.assertNotIn('persistent', response[2])
            self.assertNotIn(str(self.config.db_path), json.dumps(response[2]))
        self.assertEqual(self.call('GET', '/v1/requests/' + recognition['requestId'])[2], original)
        self.assertEqual(self.decision(recognition, key=key)[2], saved)
        with closing(sqlite3.connect(self.config.db_path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM requests').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT original FROM requests').fetchone()[0], png())

    def test_storage_reserve_applies_to_blob_and_feedback_but_not_saved_retry(self):
        recognition = self.identify()[2]
        key = str(uuid.uuid4())
        saved = self.decision(recognition, key=key)[2]
        reserve = self.config.min_free_disk_bytes
        with patch('backend.server.shutil.disk_usage', return_value=SimpleNamespace(free=reserve + 1)):
            self.assertEqual(self.identify(file=png())[0], 507)
            self.assertEqual(self.decision(recognition, 'unknown')[0], 507)
            self.assertEqual(self.decision(recognition, key=key)[2], saved)
            self.assertEqual(self.call('GET', '/health', actor=None)[0], 200)
            self.assertEqual(len(self.call('GET', '/v1/requests/' + recognition['requestId'])[2]['decisions']), 1)

    def test_storage_measurement_failure_is_safe_and_read_only_paths_still_work(self):
        recognition = self.identify()[2]
        with patch('backend.server.shutil.disk_usage', side_effect=OSError('private filesystem path')):
            for response in (self.identify(file=png()), self.decision(recognition, 'unknown')):
                self.assertEqual(response[0], 503)
                self.assertNotIn('persistent', response[2])
                self.assertNotIn('private', json.dumps(response[2]))
            self.assertEqual(self.call('GET', '/v1/requests/' + recognition['requestId'])[2]['decisions'], [])

    def test_concurrent_storage_guard_allows_only_one_original_near_quota(self):
        # Валидный ancillary chunk увеличивает BLOB до 300 КиБ без большого image decode/allocation.
        comment = b'comment\0' + b'a' * (300 * 1024)
        chunk = struct.pack('>I', len(comment)) + b'tEXt' + comment + struct.pack('>I', zlib.crc32(b'tEXt' + comment))
        image = png()[:-12] + chunk + png()[-12:]
        before = self.config.db_path.stat().st_size
        self.server.store.config = replace(self.config, max_storage_bytes=before + 4 * len(image) + 576 * 1024)
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.identify(file=image), range(6)))
        self.assertEqual(sorted(r[0] for r in results), [200, 507, 507, 507, 507, 507])
        with closing(sqlite3.connect(self.config.db_path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM requests').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT original FROM requests').fetchone()[0], image)
        success = next(r[2] for r in results if r[0] == 200)
        self.assertEqual(self.call('GET', '/v1/requests/' + success['requestId'])[2]['recognition'], success)

    def test_metrics_auth_real_counts_histograms_feedback_and_privacy(self):
        for actor in (None, 'web'):
            self.assertEqual(self.call('GET', '/metrics', actor=actor)[0], 401)
        recognition = self.identify()[2]
        self.assertEqual(self.identify(fields={'exampleId': 'private-invalid-example'})[0], 400)
        key = str(uuid.uuid4())
        self.assertEqual(self.decision(recognition, key=key)[0], 200)
        self.assertEqual(self.decision(recognition, key=key)[0], 200)
        cookie = self.call('GET', '/v1/catalog', actor='web')[1]['Set-Cookie'].split(';')[0]
        web = self.identify(actor='web', cookie=cookie)[2]
        self.assertEqual(self.decision(web, 'unknown', actor='web', cookie=cookie)[0], 200)
        status, headers, data = self.call('GET', '/metrics')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'text/plain; version=0.0.4; charset=utf-8')
        text = data.decode()
        self.assertIn('cushki_backend_info{mode="demo",revision="test-revision"} 1', text)
        self.assertIn('cushki_requests_total{channel="telegram",operation="identify",outcome="success"} 1', text)
        self.assertIn('cushki_requests_total{channel="telegram",operation="identify",outcome="error"} 1', text)
        self.assertIn('cushki_requests_total{channel="telegram",operation="save",outcome="success"} 2', text)
        self.assertIn('cushki_feedback_total{type="confirm",channel="telegram"} 1', text)
        self.assertIn('cushki_feedback_total{type="unknown",channel="web"} 1', text)
        self.assertIn('cushki_requests_in_flight{channel="telegram"} 0', text)
        buckets = [float(line.rsplit(' ', 1)[1]) for line in text.splitlines()
                   if line.startswith('cushki_request_duration_seconds_bucket{channel="telegram",operation="identify",')]
        self.assertEqual(len(buckets), 12)
        self.assertEqual(buckets, sorted(buckets))
        self.assertEqual(buckets[-1], 2)
        self.assertIn('cushki_request_duration_seconds_count{channel="telegram",operation="identify"} 2', text)
        for private in (recognition['requestId'], key, cookie, self.config.bot_token, 'private-invalid-example', str(self.config.db_path)):
            self.assertNotIn(private, text)
        self.assertEqual(self.call('GET', '/metrics')[2], data)

    def test_metrics_records_in_flight_and_persistent_feedback_after_restart(self):
        recognition = self.identify()[2]
        self.decision(recognition)
        self.stop()
        self.start()
        data = self.call('GET', '/metrics')[2].decode()
        self.assertIn('cushki_feedback_total{type="confirm",channel="telegram"} 1', data)
        self.assertIn('cushki_requests_total{channel="telegram",operation="identify",outcome="success"} 0', data)
        entered, release = threading.Event(), threading.Event()
        original = self.server.store.identify
        def waiting(*args, **kwargs):
            entered.set()
            release.wait(3)
            return original(*args, **kwargs)
        with patch.object(self.server.store, 'identify', side_effect=waiting):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.identify)
                try:
                    self.assertTrue(entered.wait(2))
                    text = self.call('GET', '/metrics')[2].decode()
                    self.assertIn('cushki_requests_in_flight{channel="telegram"} 1', text)
                finally:
                    release.set()
                self.assertEqual(future.result()[0], 200)


class StartupTests(unittest.TestCase):
    def test_config_rejects_missing_shared_or_short_secrets_and_public_bind(self):
        from backend.server import Config
        env = {'BACKEND_TOKEN': 'b' * 40, 'WEB_PROXY_TOKEN': 'w' * 40, 'WEB_SESSION_SECRET': 's' * 40}
        self.assertEqual(Config.from_env(env).port, 18701)
        self.assertEqual(Config.from_env(env).max_storage_bytes, 1073741824)
        self.assertEqual(Config.from_env(env).min_free_disk_bytes, 536870912)
        for change in ({'BACKEND_TOKEN': ''}, {'WEB_PROXY_TOKEN': 'b' * 40}, {'WEB_SESSION_SECRET': ''},
                       {'BACKEND_TOKEN': 'short'}, {'BACKEND_HOST': '0.0.0.0'}, {'PUBLIC_ORIGIN': 'https://x.test/path'},
                       {'BACKEND_MAX_STORAGE_BYTES': '0'}, {'BACKEND_MAX_STORAGE_BYTES': '-1'},
                       {'BACKEND_MIN_FREE_DISK_BYTES': '0'}, {'BACKEND_MIN_FREE_DISK_BYTES': 'not-a-number'}):
            with self.assertRaises(ValueError):
                Config.from_env({**env, **change})


if __name__ == '__main__':
    unittest.main()
