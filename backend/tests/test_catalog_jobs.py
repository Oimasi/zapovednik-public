import json
import threading
import time
import unittest
import uuid
from email import policy
from email.parser import BytesParser
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from test_api import ApiBase, png
from test_model import FakeModel, MODEL_TOKEN


class Worker(FakeModel):
    # Только проверка провода backend; это не ML-стенд.
    @staticmethod
    def job(state, phase, completed, total, **extra):
        return dict(state=state, phase=phase, completed=completed, total=total,
                    percent=100 if state == 'completed' else min(99, completed * 100 // total) if total else None,
                    **extra)

    def do_GET(self):
        if self.path == '/health':
            return super().do_GET()
        if self.server.mode == 'no_catalog':
            return self.reply(501, {'error': {'code': 'catalog_not_configured'}})
        job = self.server.jobs.get(self.path)
        self.reply(200, {**job, 'jobId': self.path.rsplit('/', 1)[-1]}) if job else self.reply(404, {})

    def do_PUT(self):
        assert self.headers['Authorization'] == 'Bearer ' + MODEL_TOKEN
        body = self.rfile.read(int(self.headers['Content-Length']))
        form = BytesParser(policy=policy.default).parsebytes(
            b'Content-Type: ' + self.headers['Content-Type'].encode() + b'\r\n\r\n' + body)
        fields = {p.get_param('name', header='content-disposition'): p.get_payload(decode=True)
                  for p in form.iter_parts()}
        if self.server.mode == 'reject_catalog':
            return self.reply(400, {'error': {'code': 'invalid_input', 'message': 'private-worker-debug'}})
        self.server.inputs[self.path] = fields
        job = self.server.jobs.setdefault(self.path, self.job('running', 'embedding', 1, 3))
        self.reply(202, {**job, 'jobId': self.path.rsplit('/', 1)[-1]})

    def do_POST(self):
        if not self.path.endswith('/activate'):
            return super().do_POST()
        path = self.path.removesuffix('/activate')
        job = self.job('completed', 'completed', 3, 3, modelVersion='verified')
        self.server.jobs[path] = job
        self.reply(200, {**job, 'jobId': path.rsplit('/', 1)[-1]})


class CatalogJobTests(ApiBase):
    def configure(self, config):
        from dataclasses import replace
        return replace(config, model_url='http://127.0.0.1:%s' % self.worker.server_port, model_token=MODEL_TOKEN)

    def setUp(self):
        self.worker = ThreadingHTTPServer(('127.0.0.1', 0), Worker)
        self.worker.mode, self.worker.calls, self.worker.jobs, self.worker.inputs = 'ok', [], {}, {}
        thread = threading.Thread(target=self.worker.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.worker.server_close)
        self.addCleanup(self.worker.shutdown)
        self.enterContext(patch.dict('os.environ', {'OPERATOR_CODE': 'test-only-code'}))
        super().setUp()
        self.operator = {'X-Operator-Code': 'test-only-code'}
        self.cookie = self.session()
        self.visitor = self.session()

    def session(self):
        return self.call('GET', '/v1/catalog', actor='web')[1]['Set-Cookie'].split(';')[0]

    def op(self, path, fields, *, cookie=None, operator=None, method='POST', key=None):
        return self.call(method, '/v1/' + path, None if fields is None else {'channel': 'web', **fields},
                         actor='web', cookie=cookie or self.cookie,
                         headers={'Idempotency-Key': key or str(uuid.uuid4()), **(self.operator if operator is None else operator)})

    def progress(self):
        status, _, body = self.call('GET', '/v1/catalog/jobs', actor='web', cookie=self.visitor)
        self.assertEqual(status, 200)
        return body

    def wait(self, state):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            value = self.progress()
            if value['state'] == state:
                return value
            time.sleep(0.05)
        self.fail(f'Ожидалось {state}: {value!r}')

    def accept(self, path, body):
        status, _, value = self.op(path, body)
        self.assertEqual(status, 202, value)
        self.wait('running')
        return '/catalog-jobs/' + value['jobId']

    def finish(self, path):
        self.worker.jobs[path] = Worker.job('validating', 'ready', 2, 3)
        self.wait('completed')

    def test_append_requires_owned_fresh_photo_and_deduplicates_bytes(self):
        endpoint = 'individuals/kovyl/photos'
        original = png(201, 201)
        request = self.identify(actor='web', cookie=self.cookie, file=original)[2]
        body = {'requestIds': [request['requestId']], 'publishPhotos': False}
        self.assertEqual(self.op(endpoint, body, operator={'X-Operator-Code': 'wrong'})[0], 403)
        self.assertEqual(self.op(endpoint, body, cookie=self.visitor)[0], 404)
        example = self.identify(actor='web', cookie=self.cookie)[2]
        self.assertEqual(self.op(endpoint, {**body, 'requestIds': [example['requestId']]})[0], 400)
        key = str(uuid.uuid4())
        status, _, accepted = self.op(endpoint, body, key=key)
        self.assertEqual(status, 202, accepted)
        self.assertEqual(self.op(endpoint, body, key=key)[2], accepted)
        active = self.wait('running')
        self.assertEqual({k: active[k] for k in ('phase', 'completed', 'total', 'percent')},
                         {'phase': 'embedding', 'completed': 1, 'total': 3, 'percent': 33})
        self.assertNotIn(request['requestId'], json.dumps(active))
        self.assertEqual(self.identify(actor='web', cookie=self.visitor)[0], 200)
        path = '/catalog-jobs/' + accepted['jobId']
        self.assertEqual(self.worker.inputs[path]['image_0'], original)
        self.assertEqual(json.loads(self.worker.inputs[path]['boxes']), [self.box])
        self.finish(path)
        catalog = self.call('GET', '/v1/catalog')[2]
        self.assertEqual(catalog['individuals'], self.catalog['individuals'])
        self.assertEqual(self.call('GET', '/v1/media/' + accepted['jobId'] + '-1.jpg')[0], 404)
        repeated = self.identify(actor='web', cookie=self.cookie, file=original)[2]
        self.assertEqual(self.op(endpoint, {**body, 'requestIds': [repeated['requestId']]})[0], 409)

    def test_create_failed_retry_reload_exclude_and_restore_preserve_history(self):
        ids = [self.identify(actor='web', cookie=self.cookie, file=png(210 + n, 210))[2]['requestId'] for n in range(3)]
        path = self.accept('individuals', {'name': 'Заря', 'requestIds': ids, 'publishPhotos': False})
        self.worker.jobs[path] = Worker.job('failed', 'failed', 1, 3, errorCode='bad_photo')
        failure = self.wait('failed')
        self.assertIsInstance(failure['error'], str)
        self.assertNotIn('bad_photo', failure['error'])
        self.assertEqual(self.op('catalog/jobs/retry', {}, cookie=self.visitor)[0], 404)
        path = self.accept('catalog/jobs/retry', {})
        self.stop()
        self.start()
        self.finish(path)
        created = self.worker.inputs[path]['individualId'].decode()
        self.assertTrue(any(i['id'] == created and not i['references'] for i in self.call('GET', '/v1/catalog')[2]['individuals']))
        old = self.identify(actor='web', cookie=self.cookie)[2]
        self.assertEqual(self.decision(old, actor='web', cookie=self.cookie)[0], 200)
        self.assertEqual(self.op('individuals/kovyl/exclude', {'name': 'wrong'})[0], 409)
        name = next(x['name'] for x in self.catalog['individuals'] if x['id'] == 'kovyl')
        path = self.accept('individuals/kovyl/exclude', {'name': name})
        self.assertNotIn('kovyl', [c['individualId'] for c in self.identify()[2]['candidates']])
        self.finish(path)
        self.stop()
        self.start()
        self.assertNotIn('kovyl', [i['id'] for i in self.call('GET', '/v1/catalog')[2]['individuals']])
        history = self.call('GET', '/v1/requests/' + old['requestId'], actor='web', cookie=self.cookie)[2]
        self.assertEqual(history['recognition'], old)
        self.assertEqual(history['decisions'][0]['individualId'], 'kovyl')
        self.assertEqual(history['historicalIndividuals'][0]['name'], name)
        archived = self.op('catalog/archived', None, method='GET')[2]
        self.assertIn({'id': 'kovyl', 'name': name}, archived['individuals'])
        path = self.accept('individuals/kovyl/restore', {'name': name})
        self.finish(path)
        self.assertIn('kovyl', [i['id'] for i in self.call('GET', '/v1/catalog')[2]['individuals']])

    def test_unconfigured_worker_fails_job_without_breaking_recognition(self):
        self.worker.mode = 'no_catalog'
        self.assertEqual(self.op('catalog/jobs/retrain', {})[0], 202)
        failure = self.wait('failed')
        self.assertIn('не настроено', failure['error'])
        self.assertEqual(self.identify(actor='web', cookie=self.visitor)[0], 200)
        self.worker.mode = 'ok'
        self.finish(self.accept('catalog/jobs/retry', {}))

    def test_worker_rejection_unblocks_retry_and_only_explicitly_public_photos_are_served(self):
        source = png(219, 220)
        request = self.identify(actor='web', cookie=self.cookie, file=source)[2]
        self.worker.mode = 'reject_catalog'
        self.assertEqual(self.op('individuals/kovyl/photos', {'requestIds': [request['requestId']], 'publishPhotos': True})[0], 202)
        self.assertNotIn('private-worker-debug', self.wait('failed')['error'])
        self.worker.mode = 'ok'
        path = self.accept('catalog/jobs/retry', {})
        public_path = '/v1/media/upload-' + path.rsplit('/', 1)[-1] + '-1.jpg'
        self.assertEqual(self.call('GET', public_path)[0], 404)
        self.finish(path)
        self.assertEqual(self.call('GET', public_path)[2], source)
        self.assertEqual(self.call('GET', '/v1/catalog')[2]['individuals'], self.server.store.active_catalog()['individuals'])


if __name__ == '__main__':
    unittest.main()
