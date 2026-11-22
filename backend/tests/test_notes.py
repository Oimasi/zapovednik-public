import sqlite3
import uuid
from contextlib import closing
from unittest.mock import patch

from test_api import ApiBase


class HorseNotesTests(ApiBase):
    def setUp(self):
        super().setUp()
        self.path, self.other_path = [f"/v1/catalog/{i['id']}/notes" for i in self.catalog['individuals'][:2]]
        self.origin = {'Origin': self.config.public_origin}
        self.owner = self.session()
        self.reader = self.session()

    def session(self):
        _, headers, _ = self.call('GET', '/v1/catalog', actor='web')
        return headers['Set-Cookie'].split(';')[0]

    def publish(self, text='  У водопоя\r\n<не разметка>  ', *, key=None, cookie=None):
        return self.call('POST', self.path, {'text': text}, actor='web', cookie=cookie or self.owner,
                         headers={**self.origin, 'Idempotency-Key': key or str(uuid.uuid4())})

    def notes(self, path=None, cookie=None):
        status, headers, data = self.call('GET', path or self.path, actor='web', cookie=cookie or self.reader)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        return data['notes']

    def remove(self, note_id, cookie, path=None, headers=None):
        return self.call('DELETE', f'{path or self.path}/{note_id}', actor='web', cookie=cookie,
                         headers=self.origin if headers is None else headers)

    def test_shared_text_survives_restart_and_is_scoped_to_catalog_id(self):
        status, _, note = self.publish()
        self.assertEqual(status, 201)
        self.assertEqual(set(note), {'id', 'text', 'createdAt', 'canDelete'})
        self.assertEqual(note['text'], 'У водопоя\n<не разметка>')
        self.assertTrue(note['canDelete'])
        self.stop()
        self.start()
        self.assertEqual(self.notes(), [{**note, 'canDelete': False}])
        self.assertEqual(self.notes(cookie=self.owner), [note])
        self.assertEqual(self.notes(self.other_path), [])
        self.assertEqual(self.call('GET', '/v1/catalog')[2], self.catalog)
        self.assertNotIn(note['text'].encode(), self.call('GET', '/metrics')[2])

    def test_delete_uses_only_own_signed_session_and_correct_horse(self):
        status, _, note = self.publish()
        self.assertEqual(status, 201)
        note_id = note['id']
        self.assertEqual(self.remove(note_id, self.reader)[0], 404)
        self.assertEqual(self.remove(note_id, 'cushki_session=forged')[0], 404)
        self.assertEqual(self.remove(note_id, self.owner, self.other_path)[0], 404)
        self.assertEqual(self.remove(note_id, self.owner, headers={})[0], 403)
        self.assertEqual(self.remove(note_id, self.owner, headers={'Origin': 'https://example.org'})[0], 403)
        self.assertEqual(len(self.notes()), 1)
        self.assertEqual(self.remove(note_id, self.owner)[0], 200)
        self.assertEqual(self.notes(), [])

    def test_publication_retry_is_durable_and_does_not_duplicate(self):
        key = str(uuid.uuid4())
        status, _, note = self.publish('Первая', key=key)
        self.assertEqual(status, 201)
        self.stop()
        self.start()
        self.assertEqual(self.publish('Первая', key=key)[2], note)
        self.assertEqual(self.publish('Вторая', key=key)[0], 409)
        self.assertEqual(self.publish('Первая', key=key, cookie=self.reader)[0], 409)
        self.assertEqual(len(self.notes()), 1)

    def test_input_and_web_write_boundaries(self):
        headers = {**self.origin, 'Idempotency-Key': str(uuid.uuid4())}
        for text in ('', '  \n\t', 'x' * 601, '\x00', '\ud800', ['заметка']):
            with self.subTest(text=repr(text)[:25]):
                self.assertEqual(self.publish(text)[0], 400)
        self.assertEqual(self.call('POST', self.path, {'text': 'ok', 'author': 'x'}, actor='web', headers=headers)[0], 400)
        self.assertEqual(self.call('POST', self.path, b'x' * 4097, actor='web', headers={**headers, 'Content-Type': 'application/json'})[0], 413)
        self.assertEqual(self.call('POST', self.path, b'text', actor='web', headers=headers)[0], 415)
        self.assertEqual(self.call('POST', self.path, {'text': 'ok'}, actor='web', headers=self.origin)[0], 400)
        self.assertEqual(self.call('POST', self.path, {'text': 'ok'}, actor='web')[0], 403)
        self.assertEqual(self.call('POST', self.path, {'text': 'ok'}, actor='web', headers={**headers, 'Origin': 'https://example.org'})[0], 403)
        self.assertEqual(self.call('POST', self.path, {'text': 'ok'}, actor='bot', headers=headers)[0], 403)
        self.assertEqual(self.call('GET', self.path, actor=None)[0], 401)
        for path in ('/v1/catalog//notes', '/v1/catalog/not-in-catalog/notes'):
            self.assertEqual(self.call('GET', path, actor='web')[0], 404)
            self.assertEqual(self.call('POST', path, {'text': 'ok'}, actor='web', headers=headers)[0], 404)
        self.assertEqual(self.notes(), [])

    def test_list_only_returns_latest_thirty(self):
        for i in range(32):
            self.assertEqual(self.publish(f'Заметка {i}')[0], 201)
        self.assertEqual([n['text'] for n in self.notes()], [f'Заметка {i}' for i in range(31, 1, -1)])

    def test_rate_limit_applies_across_sessions(self):
        with patch('backend.server.NOTE_WRITES_PER_MINUTE', 2):
            self.assertEqual(self.publish('Первая')[0], 201)
            self.assertEqual(self.publish('Вторая')[0], 201)
            self.assertEqual(self.publish('Третья', cookie=self.reader)[0], 429)
        self.assertEqual(len(self.notes()), 2)

    def test_storage_rejection_does_not_acknowledge_or_add_a_note(self):
        with patch.object(self.server.store, 'check_storage', side_effect=sqlite3.OperationalError):
            status, _, body = self.publish()
            self.assertEqual((status, body['error']['code']), (503, 'storage_unavailable'))
        with closing(self.server.store.connect()) as db, db:
            db.execute('DROP TABLE horse_notes')
        self.assertEqual(self.call('GET', self.path, actor='web')[0], 503)
        self.stop()
        self.start()
        self.assertEqual(self.notes(), [])
