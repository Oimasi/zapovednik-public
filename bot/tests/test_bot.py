import copy
import io
import json
import sqlite3
import struct
import tempfile
import unittest
import subprocess
import sys
import zlib
from pathlib import Path
from unittest.mock import patch

from bot.app import Bot, matching_reference
from bot.backend import DemoBackend, HttpBackend
from bot.config import Config
from bot.images import validate_image
from bot.transport import Network, SafeError, Telegram


def png(width=240, height=240):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\0' + b'\x80' * width * 3) * height)) + chunk(b'IEND', b''))


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.downloads = 0
        self.data = png()
        self.messages = {}
        self.next_message_id = 1

    def call(self, method, fields, file=None):
        self.calls.append((method, copy.deepcopy(fields), file))
        if method.startswith('send'):
            mid = self.next_message_id
            self.next_message_id += 1
            self.messages[mid] = copy.deepcopy(fields)
            return {'message_id': mid}
        if method.startswith('editMessage'):
            mid = fields['message_id']
            previous = self.messages[mid]
            assert previous['chat_id'] == fields['chat_id']
            if method == 'editMessageMedia':
                media = fields['media']
                assert media['type'] in ('photo', 'document')
                assert media['media'] == 'attach://' + file[0]
                assert media['parse_mode'] == 'HTML'
                previous.pop('text', None)
                previous['caption'] = media['caption']
            previous.update(copy.deepcopy(fields))
            return {'message_id': mid}
        return True

    def download(self, file_id, size):
        self.downloads += 1
        return self.data

    def button(self, label):
        for _, fields, _ in reversed(self.calls):
            for row in fields.get('reply_markup', {}).get('inline_keyboard', []):
                for button in row:
                    if label in button['text']:
                        return button['callback_data']
        raise AssertionError('button not found: ' + label)

    def text(self):
        return '\n'.join(fields.get('text', fields.get('caption', fields.get('media', {}).get('caption', '')))
                         for _, fields, _ in self.calls)


def result_v2(request_id='abc', candidates=('kovyl',), side='unknown', new=False):
    """Ответ identify v2; candidates — ID или пары (ID, confidence)."""
    pairs = [c if isinstance(c, tuple) else (c, 0.9 - 0.1 * n) for n, c in enumerate(candidates)]
    return {'requestId': request_id, 'createdAt': 'now', 'side': side, 'isNewSuspected': new,
            'candidates': [{'individualId': i, 'confidence': c} for i, c in pairs],
            'target': {'box': {'x': 0, 'y': 0, 'w': 1, 'h': 1}, 'polygon': None}}


def message(text=None, uid=1, **extra):
    body = {'message_id': 1, 'from': {'id': uid, 'is_bot': False}, 'chat': {'id': uid, 'type': 'private'}, **extra}
    if text:
        body['text'] = text
    return {'message': body}


def callback(data, uid=1):
    return {'callback_query': {'id': 'query', 'from': {'id': uid, 'is_bot': False}, 'data': data,
                               'message': {'message_id': 1, 'chat': {'id': uid, 'type': 'private'}}}}


class BotTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backend = DemoBackend(self.root / 'demo.sqlite', self.root)
        for photo in self.backend.photos():
            path = self.root / photo['image']
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(png())
        self.telegram = FakeTelegram()
        self.bot = Bot(self.telegram, self.backend, {1, 2})

    def tearDown(self):
        self.backend.close()
        self.temp.cleanup()

    def click(self, label):
        data = self.telegram.button(label)
        self.assertLessEqual(len(data.encode()), 64)
        self.bot.handle(callback(data))
        return data

    def recognize(self):
        self.bot.handle(message('/start'))
        self.click(self.backend.catalog()['examples'][0]['title'])

    def test_start_is_one_text_with_four_examples_no_photos_or_catalog_note(self):
        with patch.object(self.backend, 'catalog', return_value={**self.backend.catalog(), 'note': 'PRIVATE catalog note'}):
            self.bot.handle(message('/start'))
        self.assertEqual([m for m, _, _ in self.telegram.calls], ['sendMessage'])
        fields = self.telegram.calls[0][1]
        self.assertIn('Особь', fields['text'])
        self.assertIn('CUshki', fields['text'])
        self.assertIn('Демо', fields['text'])
        self.assertIn('пришлите', fields['text'].lower())
        self.assertNotIn('PRIVATE', fields['text'])
        buttons = [b for row in fields['reply_markup']['inline_keyboard'] for b in row]
        self.assertEqual([b['text'] for b in buttons], [e['title'] for e in self.backend.catalog()['examples'][:4]])

    def test_candidate_without_public_reference_has_its_own_text_card(self):
        session = self.bot.new_session(1)
        kovyl = next(i for i in self.backend.catalog()['individuals'] if i['id'] == 'kovyl')
        self.bot.recognized(1, session, result_v2(candidates=('buran', 'kovyl')), 'Цель')
        kovyl['references'] = []
        with patch.object(self.backend, 'image', wraps=self.backend.image) as image:
            self.click('→')
            image.assert_not_called()
        self.assertEqual(self.telegram.calls[-2][0], 'sendMessage')
        self.assertIn(kovyl['name'], self.telegram.calls[-2][1]['text'])
        self.assertFalse(session.result_media)
        self.click('←')
        self.assertEqual(self.telegram.calls[-1][0], 'editMessageMedia')

    def test_one_result_card_edits_candidate_angle_catalog_and_saved_summary(self):
        self.recognize()
        self.assertEqual(sum(m == 'sendPhoto' for m, _, _ in self.telegram.calls), 2)
        result_id = max(self.telegram.messages)
        self.click('→')
        self.click('Другой ракурс')
        self.click('Другой ID')
        self.assertEqual(self.telegram.calls[-1][0], 'editMessageReplyMarkup')
        self.click('Аргун')
        self.click('Исправить на Аргун')
        self.assertEqual(sum(m == 'sendPhoto' for m, _, _ in self.telegram.calls), 2)
        edits = [(m, f, data) for m, f, data in self.telegram.calls if m.startswith('editMessage')]
        self.assertTrue(edits)
        self.assertTrue(all(f['message_id'] == result_id for _, f, _ in edits))
        for method, fields, file in edits:
            if method == 'editMessageMedia':
                self.assertEqual(fields['media']['type'], 'photo')
                self.assertEqual(fields['media']['media'], 'attach://' + file[0])
                self.assertEqual(file[3], png())
        self.assertEqual(edits[-1][0], 'editMessageCaption')
        self.assertIn('Сохранено', edits[-1][1]['caption'])
        self.assertNotRegex(self.telegram.text(), r'CC BY|Wikimedia|commons\.wikimedia|SHA256|источники|Готовые ответы')

    def test_upload_has_one_text_target_confirmation_no_photo_echo(self):
        self.bot.handle(message(photo=[{'file_id': 'a', 'file_size': 1000}]))
        self.assertEqual([m for m, _, _ in self.telegram.calls], ['sendMessage'])
        self.click('Одна лошадь')
        self.assertEqual(sum(m == 'sendPhoto' for m, _, _ in self.telegram.calls), 1)

    def instances(self, *boxes):
        return {'imageW': 1600, 'imageH': 1000, 'instances': [
            {'instanceId': f'i-{n}', 'box': box, 'polygon': None, 'score': 0.9} for n, box in enumerate(boxes)]}

    def test_upload_with_one_horse_identifies_by_instance_immediately(self):
        box = {'x': .3, 'y': .2, 'w': .4, 'h': .5}
        with patch.object(self.backend, 'detect', return_value=self.instances(box)), \
                patch.object(self.backend, 'identify', wraps=self.backend.identify) as identify:
            self.bot.handle(message(photo=[{'file_id': 'a', 'file_size': 1000}]))
        self.assertEqual(identify.call_args.kwargs, {'file': png(), 'instance_id': 'i-0'})
        self.assertEqual(self.bot.sessions[1].stage, 'results')
        self.assertEqual(self.bot.sessions[1].recognition['target']['box'], box)
        self.assertIsNone(self.bot.sessions[1].upload)
        self.assertEqual([m for m, _, _ in self.telegram.calls], ['sendPhoto'])
        self.assertIn('единственная лошадь', self.telegram.text())
        self.assertRegex(self.telegram.text(), r'— \d+ %')

    def test_upload_with_several_horses_offers_numbered_left_to_right_choice(self):
        right, left, middle = {'x': .7, 'y': .2, 'w': .25, 'h': .5}, {'x': .02, 'y': .3, 'w': .2, 'h': .4}, {'x': .4, 'y': .1, 'w': .2, 'h': .6}
        detection = self.instances(right, left, middle)
        with patch.object(self.backend, 'detect', return_value=detection):
            self.bot.handle(message(photo=[{'file_id': 'a', 'file_size': 1000}]))
            self.assertEqual([m for m, _, _ in self.telegram.calls], ['sendMessage'])
            labels = [b['text'] for row in self.telegram.calls[-1][1]['reply_markup']['inline_keyboard'] for b in row]
            self.assertEqual(labels, ['Лошадь 1 — слева', 'Лошадь 2 — в центре', 'Лошадь 3 — справа'])
            self.assertIn('Лошадей на фото: 3', self.telegram.text())
            self.assertIn('обрезку', self.telegram.text())
            with patch.object(self.backend, 'identify', wraps=self.backend.identify) as identify:
                self.click('Лошадь 3')
        self.assertEqual(identify.call_args.kwargs['instance_id'], 'i-0')
        self.assertEqual(self.bot.sessions[1].recognition['target']['box'], right)
        self.assertIn('лошадь № 3 из 3 слева направо (справа)', self.telegram.text())
        self.assertEqual(sum(m == 'sendPhoto' for m, _, _ in self.telegram.calls), 1)

    def test_upload_with_no_horses_asks_for_crop_or_whole_frame(self):
        self.bot.handle(message(photo=[{'file_id': 'a', 'file_size': 1000}]))
        self.assertIn('не найдена', self.telegram.text())
        with patch.object(self.backend, 'identify', wraps=self.backend.identify) as identify:
            self.click('Одна лошадь')
        self.assertEqual(identify.call_args.kwargs, {'file': png(), 'box': {'x': 0, 'y': 0, 'w': 1, 'h': 1}})

    def test_example_uses_detect_and_instance_matching_catalog_target(self):
        example = self.backend.catalog()['examples'][0]
        with patch.object(self.backend, 'identify', wraps=self.backend.identify) as identify:
            self.recognize()
        self.assertEqual(identify.call_args.kwargs, {'example_id': example['id'], 'instance_id': f'{example["id"]}-{example["target"] + 1}'})
        self.assertEqual([c['individualId'] for c in self.bot.sessions[1].recognition['candidates']],
                         [c['individualId'] for c in example['answer']['candidates']])

    def test_card_shows_rounded_percent_side_matching_reference_and_new_warning(self):
        kovyl = next(i for i in self.backend.catalog()['individuals'] if i['id'] == 'kovyl')
        for side, label, ref in [('left', 'Ракурс: левый бок', 1), ('right', 'Ракурс: правый бок', 0), ('unknown', 'Ракурс не определён', 1)]:
            with self.subTest(side=side):
                self.bot.handle(message('/start'))
                answer = result_v2('r', [('kovyl', 0.874), ('buran', 0.081), ('sarma', 0.005)], side=side, new=side == 'left')
                with patch.object(self.backend, 'identify', return_value=answer):
                    self.click(self.backend.catalog()['examples'][1]['title'])
                fields = self.telegram.calls[-1][1]
                caption = fields['caption']
                self.assertIn('1. Ковыль — 87 %', caption)
                self.assertIn('2. Буран — 8 %', caption)
                self.assertIn('3. Сарма — 1 %', caption)
                self.assertIn(label, caption)
                self.assertIn('Эталон · ' + kovyl['references'][ref]['view'], caption)
                self.assertEqual('Возможно, особи нет в каталоге' in caption, side == 'left')
                self.assertNotRegex(caption, r'0\.87|cosine|model|верси|score')
                labels = [b['text'] for row in fields['reply_markup']['inline_keyboard'] for b in row]
                for expected in ('Подтвердить Ковыль', 'Другой ID', 'Неизвестная особь'):
                    self.assertIn(expected, labels)

    def test_reserve_catalog_null_sources_and_first_candidate_card_line(self):
        from bot.backend import validate_catalog
        catalog = copy.deepcopy(self.backend.catalog())
        reserve = {'author': 'Оренбургский заповедник', 'license': 'Фото предоставлены для хакатона, только демонстрация',
                   'page': None, 'licenseUrl': None}
        for photo in [*catalog['examples'], *(r for i in catalog['individuals'] for r in i['references'])]:
            photo['source'] = dict(reserve)
        kovyl = next(i for i in catalog['individuals'] if i['id'] == 'kovyl')
        kovyl['card'] = {'sex': 'жеребец', 'birthDate': '2016-05-04', 'sire': 'Буран', 'dam': None,
                         'origin': 'заповедник', 'keeping': None, 'sources': ['Паспорт']}
        next(i for i in catalog['individuals'] if i['id'] == 'buran')['card'] = {'sex': None, 'birthDate': None, 'sire': None, 'dam': None}
        self.assertIs(validate_catalog(catalog), catalog)
        for broken in [{**reserve, 'page': 'ftp://x'}, {**reserve, 'license': None}, {**reserve, 'file': 5}, None]:
            bad = copy.deepcopy(catalog)
            bad['examples'][0]['source'] = broken
            with self.subTest(source=broken), self.assertRaises(SafeError):
                validate_catalog(bad)
        for card in ['text', {'sex': 5}, {'sources': 'x'}]:
            bad = copy.deepcopy(catalog)
            bad['individuals'][0]['card'] = card
            with self.subTest(card=card), self.assertRaises(SafeError):
                validate_catalog(bad)
        with patch.object(self.backend, 'catalog', return_value=catalog):
            self.bot.handle(message('/start'))
            with patch.object(self.backend, 'identify', return_value=result_v2('r', ['kovyl', 'buran'])):
                self.click(catalog['examples'][1]['title'])
            self.assertIn('Ковыль: жеребец, 2016 г. р., отец × мать: Буран × ?', self.telegram.calls[-1][1]['caption'])
            self.bot.handle(message('/start'))
            with patch.object(self.backend, 'identify', return_value=result_v2('r', ['buran', 'kovyl'])):
                self.click(catalog['examples'][1]['title'])
            self.assertNotIn('Буран:', self.telegram.calls[-1][1]['caption'])
            self.assertNotIn('жеребец', self.telegram.calls[-1][1]['caption'])

    def test_empty_result_text_has_side_and_new_warning(self):
        self.bot.handle(message('/start'))
        with patch.object(self.backend, 'identify', return_value=result_v2('e', [], side='right', new=True)):
            self.click(self.backend.catalog()['examples'][0]['title'])
        text = self.telegram.calls[-1][1]['text']
        self.assertIn('Не нашлось', text)
        self.assertIn('Ракурс: правый бок', text)
        self.assertIn('Возможно, особи нет в каталоге', text)

    def test_model_unavailable_shows_clear_message_and_no_fake_result(self):
        from bot.transport import MODEL_UNAVAILABLE
        self.bot.handle(message('/start'))
        with patch.object(self.backend, 'identify', side_effect=SafeError(MODEL_UNAVAILABLE, status=503)):
            self.click(self.backend.catalog()['examples'][0]['title'])
        self.assertEqual(self.telegram.calls[-1][1]['text'], 'Распознавание временно недоступно, попробуйте позже.')
        self.assertNotIn('recognition', self.bot.sessions[1].__dict__)
        self.assertFalse(any(m == 'sendPhoto' for m, _, _ in self.telegram.calls))
        self.assertNotRegex(self.telegram.text(), r'%|Подтвердить')
        with patch.object(self.backend, 'detect', side_effect=SafeError(MODEL_UNAVAILABLE, status=503)):
            self.bot.handle(message(photo=[{'file_id': 'a', 'file_size': 1000}]))
        self.assertIn(MODEL_UNAVAILABLE, self.telegram.calls[-1][1]['text'])
        self.assertNotIn('recognition', self.bot.sessions[1].__dict__)

    def test_failed_media_edit_keeps_old_actions_and_never_sends_replacement_photo(self):
        self.recognize()
        token = self.telegram.button('Другой ракурс')
        previous = dict(self.bot.sessions[1].actions)
        real_call = self.telegram.call

        def fail_edit(method, fields, file=None):
            if method == 'editMessageMedia':
                raise SafeError('Telegram не принял действие. Попробуйте позже.')
            return real_call(method, fields, file)

        with patch.object(self.telegram, 'call', side_effect=fail_edit):
            self.bot.handle(callback(token))
        self.assertEqual(self.bot.sessions[1].actions, previous)
        self.assertEqual(sum(m == 'sendPhoto' for m, _, _ in self.telegram.calls), 2)
        self.bot.handle(callback(token))
        self.assertEqual(self.telegram.calls[-1][0], 'editMessageMedia')
        self.assertNotIn('secret', self.telegram.text())

    def test_media_document_type_and_real_multipart_attachment(self):
        self.recognize()
        # A readable but very wide PNG exceeds sendPhoto's aspect-ratio limit.
        with patch.object(self.backend, 'image', return_value=png(5000, 200)):
            self.click('Другой ракурс')
        method, fields, file = self.telegram.calls[-1]
        self.assertEqual(method, 'editMessageMedia')
        self.assertEqual(fields['media']['type'], 'document')
        network = Network()
        with patch.object(network, 'request', return_value=b'{"ok":true,"result":{"message_id":2}}') as request:
            Telegram('123:fake', network, sleep=lambda _: None).call(method, fields, file)
        body = request.call_args.kwargs['data']
        self.assertIn(b'name="media"', body)
        self.assertIn(b'"type":"document"', body)
        self.assertIn(('"media":"attach://' + file[0] + '"').encode(), body)
        self.assertIn(('name="' + file[0] + '"; filename="photo.png"').encode(), body)
        self.assertIn(file[3], body)

    def test_saved_caption_failure_reports_durable_success_once_without_resaving(self):
        self.recognize()
        real_call = self.telegram.call

        def fail_caption(method, fields, file=None):
            if method == 'editMessageCaption':
                raise SafeError('Telegram не принял действие. Попробуйте позже.')
            return real_call(method, fields, file)

        with patch.object(self.telegram, 'call', side_effect=fail_caption):
            self.click('Подтвердить')
        self.assertEqual(self.bot.sessions[1].stage, 'saved')
        self.assertIsNone(self.bot.sessions[1].pending)
        self.assertIn('Сохранено', self.telegram.calls[-1][1]['text'])
        self.assertEqual(sum(m == 'sendMessage' for m, _, _ in self.telegram.calls), 2)
        self.assertEqual(len(self.backend.get_request(self.bot.sessions[1].recognition['requestId'], 1)['decisions']), 1)
        self.click('Изменить решение')
        self.assertEqual(self.telegram.calls[-1][0], 'editMessageMedia')

    def test_missing_demo_photo_has_no_operator_command_in_chat(self):
        example = self.backend.catalog()['examples'][0]
        (self.root / example['image']).unlink()
        self.bot.handle(message('/start'))
        self.click(example['title'])
        text = self.telegram.calls[-1][1]['text']
        self.assertIn('фото', text)
        self.assertNotRegex(text, r'python|bot\.download_demo|\.jpg|SHA256')

    def test_pending_save_survives_upload_credits_and_old_card_callbacks(self):
        self.recognize()
        old_angle = self.telegram.button('Другой ракурс')
        with patch.object(self.backend, 'get_request', side_effect=SafeError('Недоступно')):
            self.click('Подтвердить')
        pending = self.bot.sessions[1].pending
        self.bot.handle(message(photo=[{'file_id': 'new', 'file_size': 1000}]))
        self.bot.handle(message('/credits'))
        self.bot.handle(callback(old_angle))
        self.assertEqual(self.bot.sessions[1].pending, pending)
        self.assertEqual(self.telegram.downloads, 0)
        self.click('Повторить сохранение')
        record = self.backend.get_request(self.bot.sessions[1].recognition['requestId'], 1)
        self.assertEqual(len(record['decisions']), 1)

    def test_all_ids_and_angles_reuse_owned_result_message_and_bounded_candidates(self):
        self.recognize()
        result_id = self.bot.sessions[1].result_message
        for individual in self.backend.catalog()['individuals']:
            self.click('Другой ID')
            self.click(individual['name'])
            refs = individual['references']
            first = matching_reference(refs, self.bot.sessions[1].recognition['side'])
            for ref in refs[first:] + refs[:first]:
                fields = self.telegram.calls[-1][1]
                caption = fields.get('caption', fields.get('media', {}).get('caption'))
                self.assertIn(ref['view'], caption)
                self.click('Другой ракурс')
            self.assertEqual(self.bot.sessions[1].result_message, result_id)
        self.click('К похожим')
        first_confirm = self.telegram.button('Подтвердить')
        self.assertFalse(any(action[:2] == ('reference', 'sarma') for action in self.bot.sessions[1].actions.values()))
        self.click('→')
        self.bot.handle(callback(first_confirm))
        self.assertEqual(self.bot.sessions[1].stage, 'results')
        self.assertEqual(self.backend.get_request(self.bot.sessions[1].recognition['requestId'], 1)['decisions'], [])
        self.click('→')
        self.assertFalse(any(b['text'] == '→' for row in self.telegram.calls[-1][1]['reply_markup']['inline_keyboard'] for b in row))
        self.click('←')
        self.click('←')
        self.assertFalse(any(b['text'] == '←' for row in self.telegram.calls[-1][1]['reply_markup']['inline_keyboard'] for b in row))
        self.assertEqual(sum(m == 'sendPhoto' for m, _, _ in self.telegram.calls), 2)

    def test_catalog_pagination_eight_ids_in_same_keyboard(self):
        self.recognize()
        catalog = copy.deepcopy(self.backend.catalog())
        for n in range(3):
            individual = copy.deepcopy(catalog['individuals'][0])
            individual.update(id=f'extra-{n}', name=f'Extra {n}', code=f'X{n}')
            catalog['individuals'].append(individual)
        with patch.object(self.backend, 'catalog', return_value=catalog):
            self.click('Другой ID')
            rows = self.telegram.calls[-1][1]['reply_markup']['inline_keyboard']
            self.assertEqual(sum(' · ID ' in b['text'] for row in rows for b in row), 8)
            self.click('Дальше')
            self.assertEqual(self.telegram.calls[-1][0], 'editMessageReplyMarkup')
            self.click('Extra 2')
            self.assertIn('Extra 2', self.telegram.text())
            self.click('Другой ID')
            self.click('Дальше')
            self.click('Назад')
            self.assertEqual(self.telegram.calls[-1][0], 'editMessageReplyMarkup')

    def test_example_confirm_correct_unknown_and_idempotent(self):
        self.recognize()
        self.assertIn('Демо', self.telegram.text())
        self.assertIn('Цель', self.telegram.text())
        self.assertEqual(sum(m == 'sendPhoto' for m, _, _ in self.telegram.calls), 2)
        data = self.click('Подтвердить')
        recognition = self.bot.sessions[1].recognition
        self.bot.handle(callback(data))
        self.assertEqual(len(self.backend.get_request(recognition['requestId'], 1)['decisions']), 1)
        self.click('Изменить решение')
        self.click('Другой ID')
        self.click('Аргун')
        self.click('Исправить на Аргун')
        self.click('Изменить решение')
        self.click('Неизвестная особь')
        record = self.backend.get_request(recognition['requestId'], 1)
        self.assertEqual([d['type'] for d in record['decisions']], ['confirm', 'correct', 'unknown'])
        self.assertIsNone(record['decisions'][-1]['individualId'])
        self.assertEqual(record['recognition'], recognition)
        self.assertIn('Сохранено', self.telegram.text())

    def test_upload_explicit_target_and_invalid_inputs(self):
        self.bot.handle(message('/start'))
        self.bot.handle(message(photo=[{'file_id': 'a', 'file_size': 1000}]))
        self.assertNotIn('recognition', self.bot.sessions[1].__dict__)
        self.assertIn('обрезку', self.telegram.text())
        self.click('Одна лошадь')
        self.assertTrue(self.bot.sessions[1].recognition)
        self.bot.handle(message(document={'file_id': 'b', 'file_size': 21 * 1024 * 1024}))
        self.assertEqual(self.telegram.downloads, 1)
        self.telegram.data = b'not a photo'
        self.bot.handle(message(document={'file_id': 'b', 'file_size': 100}))
        self.assertIn('JPEG', self.telegram.text())

    def test_isolation_stale_forged_and_allowlist(self):
        self.bot.handle(message('/start', uid=99))
        self.bot.handle(message('/start', chat={'id': 1, 'type': 'group'}))
        self.bot.handle(message('/start', sender_chat={'id': 1}))
        self.assertEqual(self.telegram.calls, [])
        self.bot.handle(message('/start'))
        data = self.telegram.button(self.backend.catalog()['examples'][0]['title'])
        self.bot.handle(callback(data, uid=2))
        self.bot.handle(callback('forged'))
        self.assertFalse(self.bot.sessions.get(2))
        self.bot.handle(message('/cancel'))
        self.bot.handle(callback(data))
        self.assertEqual(self.backend.db.execute('select count(*) from requests').fetchone()[0], 0)

    def test_failed_save_read_retry_reuses_key(self):
        self.recognize()
        real_get = self.backend.get_request
        with patch.object(self.backend, 'get_request', side_effect=SafeError('Недоступно')):
            self.click('Подтвердить')
        self.assertNotIn('Сохранено', self.telegram.text())
        self.click('Повторить сохранение')
        record = real_get(self.bot.sessions[1].recognition['requestId'], 1)
        self.assertEqual(len(record['decisions']), 1)
        self.assertIn('Сохранено', self.telegram.text())

    def test_save_read_matches_durable_fields_without_post_persistent(self):
        self.recognize()
        real_get = self.backend.get_request

        def read_decisions(request_id, owner):
            record = real_get(request_id, owner)
            for decision in record['decisions']:
                decision.pop('persistent', None)
                decision['extraAuditField'] = 'ignored'
            return record

        with patch.object(self.backend, 'get_request', side_effect=read_decisions):
            self.click('Подтвердить')
        self.assertEqual(self.bot.sessions[1].stage, 'saved')
        self.assertIn('Сохранено', self.telegram.text())

    def test_save_read_rejects_durable_field_or_recognition_mismatch(self):
        real_get = self.backend.get_request
        mismatches = {'decisionId': 'other', 'requestId': 'other', 'type': 'unknown',
                      'individualId': 'other', 'channel': 'web', 'savedAt': 'other', 'recognition': None}
        for field, value in mismatches.items():
            with self.subTest(field=field):
                self.recognize()
                self.telegram.calls.clear()

                def mismatched_read(request_id, owner):
                    record = real_get(request_id, owner)
                    for decision in record['decisions']:
                        decision.pop('persistent', None)
                        if field != 'recognition':
                            decision[field] = value
                    if field == 'recognition' and record['decisions']:
                        record['recognition']['candidates'] = []
                    return record

                # Use the active session token independently of prior fake output.
                token = next(token for token, action in self.bot.sessions[1].actions.items()
                             if action[:2] == ('decision', 'confirm'))
                with patch.object(self.backend, 'get_request', side_effect=mismatched_read):
                    self.bot.handle(callback(token))
                self.assertNotEqual(self.bot.sessions[1].stage, 'saved')
                self.assertIsNotNone(self.bot.sessions[1].pending)
                self.assertNotIn('Сохранено', self.telegram.text())
                self.assertTrue(self.telegram.button('Повторить сохранение'))

    def test_restart_read_append_only_and_key_conflict(self):
        result = self.backend.identify(1, example_id='ex-hill', box={'x': .415, 'y': .15, 'w': .2, 'h': .64})
        decision = self.backend.save(result['requestId'], 1, 'confirm', 'kovyl', 'fixed-key')
        self.assertEqual(decision, self.backend.save(result['requestId'], 1, 'confirm', 'kovyl', 'fixed-key'))
        with self.assertRaises(SafeError):
            self.backend.save(result['requestId'], 1, 'unknown', None, 'fixed-key')
        with self.assertRaises(SafeError):
            self.backend.get_request(result['requestId'], 2)
        with self.assertRaises(sqlite3.DatabaseError):
            self.backend.db.execute('delete from decisions')
        self.backend.close()
        self.backend = DemoBackend(self.root / 'demo.sqlite', self.root)
        self.assertEqual(self.backend.get_request(result['requestId'], 1)['decisions'], [decision])

    def test_catalog_empty_candidates_and_reference_angles(self):
        self.recognize()
        self.click('Другой ракурс')
        self.assertIn('анфас', self.telegram.text())
        self.bot.handle(message('/start'))
        with patch.object(self.backend, 'identify', return_value=result_v2('empty', [])):
            self.click(self.backend.catalog()['examples'][0]['title'])
        self.assertIn('Не нашлось', self.telegram.text())
        self.click('Другой ID')
        self.click('Ковыль')
        self.assertIn('Исправить на Ковыль', str(self.telegram.calls))
        self.assertEqual(self.telegram.calls[-1][0], 'editMessageMedia')
        self.click('Неизвестная особь')
        self.assertEqual(self.bot.sessions[1].stage, 'results')  # The synthetic request cannot be saved.

    def test_empty_result_unknown_saves_by_editing_same_text_message(self):
        self.bot.handle(message('/start'))
        identify = self.backend.identify

        def empty_result(*args, **kwargs):
            result = identify(*args, **kwargs)
            # Keep a real request; model the same empty recognition on durable read.
            result['candidates'] = []
            return result

        with patch.object(self.backend, 'identify', side_effect=empty_result):
            self.click(self.backend.catalog()['examples'][0]['title'])
        result_id = self.bot.sessions[1].result_message
        get_request = self.backend.get_request

        def empty_read(*args, **kwargs):
            record = get_request(*args, **kwargs)
            record['recognition']['candidates'] = []
            return record

        with patch.object(self.backend, 'get_request', side_effect=empty_read):
            self.click('Неизвестная особь')
        self.assertEqual(self.bot.sessions[1].stage, 'saved')
        self.assertEqual(self.telegram.calls[-1][0], 'editMessageText')
        self.assertEqual(self.telegram.calls[-1][1]['message_id'], result_id)
        self.assertIn('Сохранено', self.telegram.calls[-1][1]['text'])

    def test_cross_user_request_callback_and_compact_explicit_credits(self):
        self.recognize()
        data = self.telegram.button('Подтвердить')
        request_id = self.bot.sessions[1].recognition['requestId']
        self.bot.handle(message('/start', uid=2))
        self.bot.handle(callback(data, uid=2))
        self.assertEqual(self.backend.get_request(request_id, 1)['decisions'], [])
        self.bot.handle(message('/credits'))
        caption = self.telegram.calls[-1][1]['text']
        self.assertEqual(caption.count('href='), 1)
        self.assertIn('ATTRIBUTION.md', caption)
        self.assertLess(len(caption), 250)

    def test_session_count_is_bounded_and_upload_memory_released(self):
        from bot.app import MAX_SESSIONS
        for uid in range(MAX_SESSIONS + 5):
            self.bot.new_session(uid)
        self.assertEqual(len(self.bot.sessions), MAX_SESSIONS)
        self.assertNotIn(0, self.bot.sessions)

    def test_session_expiry_releases_upload(self):
        self.bot.handle(message(document={'file_id': 'a', 'file_size': 100}))
        self.assertTrue(self.bot.sessions[1].upload)
        self.bot.sessions[1].touched -= 4000
        self.bot.handle(callback(self.telegram.button('Одна лошадь')))
        self.assertNotIn(1, self.bot.sessions)


class Response(io.BytesIO):
    def __init__(self, data, headers=None):
        super().__init__(data)
        self.headers = headers or {}


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.reply = b'{}'
        self.catalog_reply = None

        def open_request(request, timeout):
            self.calls.append((request, timeout))
            return Response(self.catalog_reply if self.catalog_reply is not None and request.full_url.endswith('/catalog') else self.reply)
        self.network = Network()
        self.network.opener.open = open_request
        self.client = HttpBackend('https://backend.example/v1', 'private-key', self.network)

    def test_catalog_mutations_refresh_after_identify_and_read_archived_history(self):
        catalog = DemoBackend.load_manifest()
        for p in [*catalog['examples'], *(r for i in catalog['individuals'] for r in i['references'])]:
            p['image'] = '/v1/media/a.jpg'
        active = copy.deepcopy(catalog)
        iid = 'new-' + 'a' * 32
        new = {'id': iid, 'name': 'Заря', 'code': iid, 'references': []}
        identify = result_v2(candidates=(iid,))
        historical = {'id': 'kovyl', 'name': 'Ковыль', 'code': '01'}
        record = {'recognition': result_v2('old'), 'historicalIndividuals': [historical], 'decisions': [
            {'type': 'confirm', 'individualId': 'kovyl', 'requestId': 'old', 'decisionId': 'd',
             'savedAt': 'now', 'channel': 'telegram'}]}
        self.catalog_reply = json.dumps(catalog).encode()
        self.client.catalog()
        active['individuals'].append(new)

        def request(path, **kwargs):
            return copy.deepcopy({'/identify': identify, '/catalog': active, '/requests/old': record}[path])

        with patch.object(self.client, 'request', side_effect=request) as wire:
            self.assertEqual(self.client.identify(1, file=png(), box=identify['target']['box']), identify)
            self.assertEqual(wire.call_count, 2)
            new['references'] = [{'image': f'/v1/media/upload-{n}.jpg', 'view': 'Эталон', 'side': 'unknown',
                                  'source': {'author': None, 'license': 'Фото заповедника'}} for n in range(13)]
            active['individuals'] = [i for i in active['individuals'] if i['id'] != 'kovyl']
            self.client.identify(1, file=png(), box=identify['target']['box'])
            self.assertNotIn('kovyl', {i['id'] for i in self.client.catalog()['individuals']})
            self.assertEqual(self.client.catalog()['individuals'][-1]['references'], new['references'])
            self.assertEqual(self.client.get_request('old', 1)['decisions'], record['decisions'])
            self.assertEqual(wire.call_count, 5)
            historical['code'] = None
            with self.assertRaises(SafeError):
                self.client.get_request('old', 1)

    def test_multipart_catalog_save_read_auth(self):
        catalog = DemoBackend.load_manifest()
        for p in [*catalog['examples'], *(r for i in catalog['individuals'] for r in i['references'])]:
            p['image'] = '/v1/media/a.jpg'
        self.catalog_reply = json.dumps(catalog).encode()
        self.client.catalog()
        self.reply = json.dumps(result_v2()).encode()
        self.client.identify(1, file=png(), box={'x': 0, 'y': 0, 'w': 1, 'h': 1})
        req, timeout = self.calls[-2]
        self.assertEqual(req.get_header('Authorization'), 'Bearer private-key')
        self.assertIn(b'name="file"; filename="photo.png"', req.data)
        self.assertIn(b'name="box"', req.data)
        self.assertIn(b'telegram', req.data)
        self.assertIn(png(), req.data)
        self.assertLessEqual(timeout, 45)
        self.client.identify(1, example_id='ex-hill', box={'x': 0, 'y': 0, 'w': 1, 'h': 1})
        self.assertIn(b'name="exampleId"', self.calls[-2][0].data)
        self.assertNotIn(b'name="file"', self.calls[-2][0].data)
        self.reply = b'{"decisionId":"d","requestId":"abc","persistent":true,"type":"unknown","individualId":null,"channel":"telegram","savedAt":"now"}'
        self.client.save('abc', 1, 'unknown', None, 'key')
        self.assertEqual(self.calls[-1][0].get_header('Idempotency-key'), 'key')
        self.assertIsNone(json.loads(self.calls[-1][0].data)['individualId'])
        self.reply = json.dumps({'recognition': result_v2('abc', []), 'decisions': []}).encode()
        self.client.get_request('abc', 1)
        self.assertTrue(self.calls[-1][0].full_url.endswith('/requests/abc'))

    def test_detect_and_identify_by_instance_multipart(self):
        catalog = DemoBackend.load_manifest()
        for p in [*catalog['examples'], *(r for i in catalog['individuals'] for r in i['references'])]:
            p['image'] = '/v1/media/a.jpg'
        self.catalog_reply = json.dumps(catalog).encode()
        self.reply = json.dumps({'imageW': 1600, 'imageH': 1067, 'instances': [
            {'instanceId': 'i-1', 'box': {'x': .4, 'y': .1, 'w': .2, 'h': .6}, 'polygon': [[.4, .1], [.6, .1], [.5, .7]], 'score': .96}]}).encode()
        detection = self.client.detect(file=png())
        self.assertEqual(detection['instances'][0]['instanceId'], 'i-1')
        req = self.calls[-1][0]
        self.assertTrue(req.full_url.endswith('/v1/detect'))
        self.assertIn(b'name="file"; filename="photo.png"', req.data)
        self.assertIn(b'name="channel"', req.data)
        self.assertNotIn(b'name="box"', req.data)
        self.reply = json.dumps(result_v2(side='left')).encode()
        self.client.identify(1, file=png(), instance_id='i-1')
        req = self.calls[-2][0]
        self.assertIn(b'name="instanceId"\r\n\r\ni-1', req.data)
        self.assertNotIn(b'name="box"', req.data)
        with self.assertRaises(SafeError):
            self.client.identify(1, file=png(), instance_id='i-1', box={'x': 0, 'y': 0, 'w': 1, 'h': 1})
        for bad in [{'imageW': 1, 'imageH': 1, 'instances': [{'instanceId': 'a', 'box': {'x': 0, 'y': 0, 'w': 2, 'h': 1}, 'polygon': None, 'score': 1}]},
                    {'imageW': 1, 'imageH': 1, 'instances': [{'instanceId': 'a', 'box': {'x': 0, 'y': 0, 'w': 1, 'h': 1}, 'polygon': [[0, 0]], 'score': 1}]},
                    {'imageW': 1, 'imageH': 1, 'instances': [{'instanceId': 'a', 'box': {'x': 0, 'y': 0, 'w': 1, 'h': 1}, 'polygon': None, 'score': 1}] * 2},
                    {'imageW': 1, 'imageH': 1, 'instances': 'x'}]:
            self.reply = json.dumps(bad).encode()
            with self.subTest(bad=bad), self.assertRaises(SafeError):
                self.client.detect(file=png())

    def test_model_unavailable_503_has_clear_message_without_server_text(self):
        from urllib.error import HTTPError
        self.client._catalog = DemoBackend.load_manifest()
        body = io.BytesIO(b'{"error":{"code":"model_unavailable","message":"GPU secret path /srv/model.pt"}}')
        with patch.object(self.network.opener, 'open', side_effect=HTTPError('secret-url', 503, 'x', {}, body)):
            with self.assertRaises(SafeError) as error:
                self.client.identify(1, file=png(), box={'x': 0, 'y': 0, 'w': 1, 'h': 1})
        self.assertEqual(str(error.exception), 'Распознавание временно недоступно, попробуйте позже.')
        self.assertEqual(error.exception.status, 503)
        with patch.object(self.network.opener, 'open', side_effect=HTTPError('secret-url', 503, 'x', {}, io.BytesIO(b'{}'))):
            with self.assertRaises(SafeError) as error:
                self.client.detect(file=png())
        self.assertNotIn('Распознавание', str(error.exception))

    def test_untrusted_images_and_no_redirects(self):
        self.reply = png()
        self.assertEqual(self.client.image('/v1/media/a.png'), png())
        self.assertEqual(self.client.image('https://backend.example:443/v1/media/a.png'), png())
        for url in ['https://evil.example/a.jpg', '//evil.example/a.jpg', 'file:///etc/passwd',
                    'https://backend.example@evil.example/a', 'http://backend.example/a', '/\\evil/a',
                    'https://backend.example:0/a', '/v1/requests/r/original.jpg', '/v1/media/%2e%2e/a.jpg']:
            with self.subTest(url=url):
                before = len(self.calls)
                with self.assertRaises(SafeError):
                    self.client.image(url)
                self.assertEqual(len(self.calls), before)
        from urllib.error import HTTPError
        with patch.object(self.network.opener, 'open', side_effect=HTTPError('redacted', 302, 'redirect', {}, None)):
            with self.assertRaises(SafeError):
                self.client.image('/v1/media/a.jpg')
        handler = next(h for h in self.network.opener.handlers if h.__class__.__name__ == 'NoRedirect')
        self.assertIsNone(handler.redirect_request(None, None, 302, '', {}, 'https://evil.example'))

    def test_limits_invalid_json_catalog_ids_and_errors(self):
        self.reply = b'x' * 100
        with self.assertRaises(SafeError):
            self.network.request('https://backend.example', limit=10)
        for reply in [b'not json', b'[]', b'{"individuals":{},"examples":[]}',
                      b'{"requestId":"a","candidates":["not-in-catalog"]}']:
            self.reply = reply
            with self.assertRaises(SafeError):
                self.client.catalog()
        from urllib.error import URLError
        with patch.object(self.network.opener, 'open', side_effect=URLError('https://api.telegram.org/botSECRET')):
            with self.assertRaises(SafeError) as caught:
                self.client.catalog()
        self.assertNotIn('SECRET', str(caught.exception))

    def test_bad_recognition_and_persistence_rejected(self):
        catalog = DemoBackend.load_manifest()
        for p in [*catalog['examples'], *(r for i in catalog['individuals'] for r in i['references'])]:
            p['image'] = '/v1/media/a.jpg'
        self.catalog_reply = json.dumps(catalog).encode()
        bad = [result_v2('a', ['kovyl', 'kovyl']), result_v2('a', ['forged']), result_v2('a', ['kovyl', 'buran', 'sarma', 'tayga']),
               result_v2('a', [('kovyl', 0.2), ('buran', 0.7)]), result_v2('a', [('kovyl', 1.5)]), result_v2('a', side='front'),
               {**result_v2('a'), 'isNewSuspected': 'no'}, {**result_v2('a'), 'candidates': ['kovyl']},
               {k: v for k, v in result_v2('a').items() if k != 'target'}]
        for reply in bad:
            self.reply = json.dumps(reply).encode()
            with self.subTest(reply=reply), self.assertRaises(SafeError):
                self.client.identify(1, file=png(), box={'x': 0, 'y': 0, 'w': 1, 'h': 1})
        self.reply = b'{"decisionId":"d","requestId":"a","persistent":false}'
        with self.assertRaises(SafeError):
            self.client.save('a', 1, 'unknown', None, 'key')
        self.reply = json.dumps({'recognition': result_v2('other', []), 'decisions': []}).encode()
        with self.assertRaises(SafeError):
            self.client.get_request('a', 1)
        for box in [{'x': -1, 'y': 0, 'w': 1, 'h': 1}, {'x': 0, 'y': 0, 'w': 0, 'h': 1},
                    {'x': .5, 'y': 0, 'w': 1, 'h': 1}]:
            with self.assertRaises(SafeError):
                self.client.identify(1, file=png(), box=box)

    def test_get_request_accepts_durable_decision_without_persistent(self):
        self.client._catalog = DemoBackend.load_manifest()
        recognition = result_v2('a')
        decision = {'decisionId': 'd', 'requestId': 'a', 'type': 'confirm',
                    'individualId': 'kovyl', 'channel': 'telegram', 'savedAt': 'now'}
        record = {'recognition': recognition, 'decisions': [decision]}
        self.reply = json.dumps(record).encode()
        self.assertEqual(self.client.get_request('a', 1), record)
        for field in decision:
            with self.subTest(missing=field):
                invalid = {key: value for key, value in decision.items() if key != field}
                self.reply = json.dumps({'recognition': recognition, 'decisions': [invalid]}).encode()
                with self.assertRaises(SafeError):
                    self.client.get_request('a', 1)

    def test_http_error_status_and_headers_size(self):
        from urllib.error import HTTPError
        for status in (401, 409, 413, 500):
            with patch.object(self.network.opener, 'open', side_effect=HTTPError('secret-url', status, 'secret', {}, None)):
                with self.assertRaises(SafeError) as error:
                    self.client.request('/catalog')
                self.assertEqual(error.exception.status, status)
                self.assertNotIn('secret', str(error.exception))
        with patch.object(self.network.opener, 'open', return_value=Response(b'', {'Content-Length': str(21 * 1024 * 1024)})):
            with self.assertRaises(SafeError):
                self.client.image('/v1/media/photo.jpg')

    def test_partial_network_response_does_not_crash_or_leak(self):
        from http.client import IncompleteRead
        with patch.object(self.network.opener, 'open', side_effect=IncompleteRead(b'secret private bytes', 100)):
            with self.assertRaises(SafeError) as error:
                self.client.request('/catalog')
        self.assertNotIn('secret', str(error.exception))

    def test_telegram_download_size_path_and_retry_after(self):
        telegram = Telegram('123:secret', self.network, sleep=lambda _: None)
        with self.assertRaises(SafeError):
            telegram.download('id', 21 * 1024 * 1024)
        self.assertEqual(self.calls, [])
        self.reply = b'{"ok":true,"result":{"file_path":"../secret","file_size":12}}'
        with self.assertRaises(SafeError):
            telegram.download('id', 12)
        self.reply = b'{"ok":false,"error_code":429,"parameters":{"retry_after":7}}'
        with self.assertRaises(SafeError) as error:
            telegram.call('getUpdates', {'timeout': 25})
        self.assertEqual(error.exception.retry_after, 7)


class BoundaryTest(unittest.TestCase):
    def test_images_structural_readability_and_dimensions(self):
        self.assertEqual(validate_image(png()), 'image/png')
        for data in [b'abc', png()[:-10], png(199), png(10000, 5000), b'\xff\xd8\xff\xd9']:
            with self.subTest(size=len(data)), self.assertRaises(SafeError):
                validate_image(data)
        corrupt = bytearray(png())
        corrupt[-20] ^= 1
        with self.assertRaises(SafeError):
            validate_image(bytes(corrupt))

    def test_config_no_network_and_required_allowlist(self):
        valid = {'TELEGRAM_BOT_TOKEN': '123:abc', 'TELEGRAM_ALLOWED_USER_IDS': '1,2'}
        self.assertEqual(Config.from_env(valid).allowed_users, {1, 2})
        for env in [{}, {**valid, 'TELEGRAM_ALLOWED_USER_IDS': ''}, {**valid, 'BOT_BACKEND_MODE': 'bad'},
                    {**valid, 'BOT_BACKEND_MODE': 'http'}, {**valid, 'TELEGRAM_ALLOWED_USER_IDS': '-1'}]:
            with self.assertRaises(SafeError):
                Config.from_env(env)

    def test_cli_help_and_check_config_offline(self):
        import os
        root = Path(__file__).resolve().parents[2]
        help_run = subprocess.run([sys.executable, '-m', 'bot', '--help'], cwd=root, capture_output=True, text=True)
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        self.assertIn('--check-config', help_run.stdout)
        env = {k: v for k, v in os.environ.items() if not k.startswith(('TELEGRAM_', 'BOT_', 'BACKEND_'))}
        check = subprocess.run([sys.executable, '-m', 'bot', '--check-config'], cwd=root, env=env, capture_output=True, text=True)
        self.assertEqual(check.returncode, 2)
        self.assertIn('TELEGRAM_BOT_TOKEN', check.stderr)

    def test_poll_retry_after_and_offsets(self):
        from bot.__main__ import poll
        telegram = FakeTelegram()
        replies = [SafeError('wait', retry_after=7), [{'update_id': 4, **message('/cancel')}], KeyboardInterrupt()]
        waits, handled, offsets = [], [], []
        def call(method, fields):
            offsets.append(fields['offset'])
            result = replies.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        telegram.call = call
        class Handler:
            def handle(self, update):
                handled.append(update)
        with self.assertRaises(KeyboardInterrupt):
            poll(telegram, Handler(), sleep=waits.append)
        self.assertEqual(waits, [7])
        self.assertEqual(offsets, [0, 0, 5])
        self.assertEqual(len(handled), 1)

    def test_downloader_urls_and_local_copy_manifest(self):
        from bot.download_demo import commons_query, output_path
        query = commons_query("Przewalski's Horse.jpg")
        self.assertTrue(query.startswith('https://commons.wikimedia.org/w/api.php?'))
        self.assertIn('iiurlwidth=1600', query)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(output_path(Path(tmp), 'demo/photos/a.jpg').is_relative_to(Path(tmp).resolve()))
            with self.assertRaises(SafeError):
                output_path(Path(tmp), '../outside.jpg')


if __name__ == '__main__':
    unittest.main()
