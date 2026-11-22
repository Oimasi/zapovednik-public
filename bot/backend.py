"""Один контракт v2 (detect → identify → decisions) для честного SQLite-демо и общего HTTP backend."""

import hashlib
import json
import math
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

from .config import ROOT, backend_url
from .images import upload_file, validate_image
from .transport import MAX_IMAGE, Network, SafeError, json_object, multipart

WHOLE = {'x': 0, 'y': 0, 'w': 1, 'h': 1}
SIDES = ('left', 'right', 'unknown')
MAX_INSTANCES = 100


def timestamp():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def text(value, limit=128):
    return isinstance(value, str) and 0 < len(value) <= limit and not any(ord(c) < 32 for c in value)


def check_box(box):
    if not isinstance(box, dict) or set(box) != {'x', 'y', 'w', 'h'}:
        raise SafeError('Не удалось выбрать цель на фото.')
    if not all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1 for v in box.values()):
        raise SafeError('Некорректная рамка животного.')
    if box['w'] <= 0 or box['h'] <= 0 or box['x'] + box['w'] > 1.000001 or box['y'] + box['h'] > 1.000001:
        raise SafeError('Некорректная рамка животного.')
    return box


def unit(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def check_polygon(polygon):
    if polygon is None:
        return None
    if (not isinstance(polygon, list) or not 3 <= len(polygon) <= 1000
            or not all(isinstance(p, list) and len(p) == 2 and unit(p[0]) and unit(p[1]) for p in polygon)):
        raise ValueError
    return polygon


def iou(a, b):
    w = min(a['x'] + a['w'], b['x'] + b['w']) - max(a['x'], b['x'])
    h = min(a['y'] + a['h'], b['y'] + b['h']) - max(a['y'], b['y'])
    inter = max(0, w) * max(0, h)
    return inter / (a['w'] * a['h'] + b['w'] * b['h'] - inter)


def check_detection(result):
    try:
        instances = result['instances']
        if (type(result['imageW']) is not int or type(result['imageH']) is not int or result['imageW'] <= 0
                or result['imageH'] <= 0 or not isinstance(instances, list) or len(instances) > MAX_INSTANCES):
            raise ValueError
        checked = [{'instanceId': i['instanceId'], 'box': check_box(i['box']), 'polygon': check_polygon(i['polygon']),
                    'score': i['score']} for i in instances]
        if (not all(text(i['instanceId']) and unit(i['score']) for i in checked)
                or len({i['instanceId'] for i in checked}) != len(checked)):
            raise ValueError
        return {'imageW': result['imageW'], 'imageH': result['imageH'], 'instances': checked}
    except (KeyError, TypeError, ValueError, SafeError):
        raise SafeError('Не удалось найти лошадей на фото. Попробуйте другое фото.') from None


def validate_catalog(catalog):
    try:
        individuals, examples = catalog['individuals'], catalog['examples']
        if not isinstance(individuals, list) or len(individuals) > 1000 or not isinstance(examples, list) or len(examples) > 20:
            raise ValueError
        ids, example_ids = set(), set()
        for individual in individuals:
            if not text(individual['id']) or individual['id'] in ids or not text(individual['name'], 64) or not text(individual['code']):
                raise ValueError
            ids.add(individual['id'])
            check_card(individual.get('card'))
            refs = individual['references']
            if not isinstance(refs, list) or len(refs) > 100:
                raise ValueError
            for ref in refs:
                if not text(ref['image'], 2048) or not text(ref['view'], 64) or ref['side'] not in SIDES:
                    raise ValueError
                check_source(ref['source'])
        for example in examples:
            if not text(example['id']) or example['id'] in example_ids or not text(example['title']) or not text(example['image'], 2048):
                raise ValueError
            example_ids.add(example['id'])
            boxes, target = example['detections'], example['target']
            if not isinstance(boxes, list) or not 1 <= len(boxes) <= 100 or type(target) is not int or not 0 <= target < len(boxes):
                raise ValueError
            for box in boxes:
                check_box(box)
            check_source(example['source'])
        return catalog
    except (KeyError, TypeError, ValueError, SafeError):
        raise SafeError('Каталог сейчас недоступен: его данные не прошли проверку.') from None


def check_source(source):
    # Фото заповедника приходят без страницы/лицензионной ссылки/имени файла: null или отсутствие допустимы.
    if not isinstance(source, dict):
        raise ValueError
    if not text(source['license'], 2048):
        raise ValueError
    for key in ('author', 'file', 'page', 'licenseUrl'):
        value = source.get(key)
        if value is not None and not text(value, 2048):
            raise ValueError
    for key in ('page', 'licenseUrl'):
        if source.get(key) is not None:
            url = urlsplit(source[key])
            if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
                raise ValueError


CARD_FIELDS = ('sex', 'birthDate', 'sire', 'dam', 'origin', 'keeping')


def check_card(card):
    if card is None:
        return
    if not isinstance(card, dict):
        raise ValueError
    for key in CARD_FIELDS:
        if card.get(key) is not None and not text(card[key], 256):
            raise ValueError
    sources = card.get('sources')
    if sources is not None and (not isinstance(sources, list) or len(sources) > 50 or not all(text(s, 2048) for s in sources)):
        raise ValueError


def check_recognition(result, catalog):
    try:
        candidates, target = result['candidates'], result['target']
        ids = {i['id'] for i in catalog['individuals']}
        if (not text(result['requestId']) or not text(result['createdAt']) or result['side'] not in SIDES
                or type(result['isNewSuspected']) is not bool or not isinstance(candidates, list) or len(candidates) > 3):
            raise ValueError
        candidates = [{'individualId': c['individualId'], 'confidence': c['confidence']} for c in candidates]
        found = [c['individualId'] for c in candidates]
        confidences = [c['confidence'] for c in candidates]
        if (len(set(found)) != len(found) or any(i not in ids for i in found) or not all(map(unit, confidences))
                or confidences != sorted(confidences, reverse=True)):
            raise ValueError
        return {'requestId': result['requestId'], 'createdAt': result['createdAt'], 'side': result['side'],
                'candidates': candidates, 'isNewSuspected': result['isNewSuspected'],
                'target': {'box': check_box(target['box']), 'polygon': check_polygon(target['polygon'])}}
    except (KeyError, TypeError, ValueError, SafeError):
        raise SafeError('Не удалось прочитать результат поиска. Попробуйте другое фото.') from None


def check_decision(kind, individual_id, recognition, catalog):
    first = recognition['candidates'][0]['individualId'] if recognition['candidates'] else None
    if (kind not in ('confirm', 'correct', 'unknown')
            or (kind == 'unknown' and individual_id is not None)
            or (kind != 'unknown' and individual_id not in {i['id'] for i in catalog['individuals']})
            or (kind == 'confirm' and (first is None or individual_id != first))
            or (kind == 'correct' and individual_id == first)):
        raise SafeError('Решение не соответствует каталогу или результату поиска.')


class DemoBackend:
    demo = True

    def __init__(self, db_path, assets):
        self.assets = Path(assets).resolve()
        self._catalog = validate_catalog(self.load_manifest())
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, owner INTEGER NOT NULL, recognition TEXT NOT NULL,
                input TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS decisions (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE NOT NULL,
                request_id TEXT NOT NULL REFERENCES requests(id), payload TEXT NOT NULL,
                result TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS immutable_requests_update BEFORE UPDATE ON requests
                BEGIN SELECT RAISE(ABORT, 'append-only'); END;
            CREATE TRIGGER IF NOT EXISTS immutable_requests_delete BEFORE DELETE ON requests
                BEGIN SELECT RAISE(ABORT, 'append-only'); END;
            CREATE TRIGGER IF NOT EXISTS immutable_decisions_update BEFORE UPDATE ON decisions
                BEGIN SELECT RAISE(ABORT, 'append-only'); END;
            CREATE TRIGGER IF NOT EXISTS immutable_decisions_delete BEFORE DELETE ON decisions
                BEGIN SELECT RAISE(ABORT, 'append-only'); END;
        ''')

    @staticmethod
    def load_manifest():
        return json.loads((ROOT / 'demo' / 'manifest.json').read_text(encoding='utf-8'))

    def catalog(self, *, refresh=False):
        return self._catalog

    def photos(self):
        return [r for i in self._catalog['individuals'] for r in i['references']] + self._catalog['examples']

    def image(self, name):
        path = (self.assets / name).resolve()
        if not path.is_relative_to(self.assets) or not name.startswith('demo/'):
            raise SafeError('Недоступное демо-фото.')
        try:
            if path.stat().st_size > MAX_IMAGE:
                raise SafeError('Демо-фото слишком большое.')
            with path.open('rb') as stream:
                data = stream.read(MAX_IMAGE + 1)
        except OSError:
            raise SafeError('Не удалось открыть фото. Попробуйте другое или сообщите организатору.') from None
        validate_image(data)
        return data

    def example(self, example_id):
        example = next((e for e in self._catalog['examples'] if e['id'] == example_id), None)
        if not example:
            raise SafeError('Этот пример недоступен.')
        return example

    def detect(self, *, file=None, example_id=None):
        if (file is None) == (example_id is None):
            raise SafeError('Нужно одно фото или один готовый пример.')
        if file is not None:
            # Демо не ищет лошадей на своём фото: пустой список ведёт к обрезке или «весь кадр».
            validate_image(file)
            return {'imageW': 1, 'imageH': 1, 'instances': []}
        example = self.example(example_id)
        # Размеченные рамки манифеста, а не детекция; контура у демо нет.
        return check_detection({'imageW': 1, 'imageH': 1, 'instances': [
            {'instanceId': f'{example_id}-{n + 1}', 'box': box, 'polygon': None, 'score': 1}
            for n, box in enumerate(example['detections'])]})

    def demo_answer(self, seed):
        # Детерминированная имитация: доли условные, не калиброванная вероятность модели.
        ids = [i['id'] for i in self._catalog['individuals']]
        value = int.from_bytes(hashlib.sha256(seed).digest()[:4], 'big')
        offset = value % len(ids)
        top = 0.32 + 0.6 * (value % 1000) / 1000
        second = min(top * 0.85, (1 - top) * 0.55)
        shares = [top, second, min(second * 0.8, (1 - top - second) * 0.5)]
        return {'side': SIDES[(value >> 10) % 3], 'isNewSuspected': top < 0.5,
                'candidates': [{'individualId': i, 'confidence': round(c, 3)}
                               for i, c in zip((ids + ids)[offset:offset + 3], shares)]}

    def identify(self, owner, *, file=None, example_id=None, box=None, instance_id=None):
        if (file is None) == (example_id is None):
            raise SafeError('Нужно одно фото или один готовый пример.')
        if (box is None) == (instance_id is None):
            raise SafeError('Выберите одну лошадь на фото.')
        if box is not None:
            check_box(box)
        else:
            instances = self.detect(file=file, example_id=example_id)['instances']
            instance = next((i for i in instances if i['instanceId'] == instance_id), None)
            if not instance:
                raise SafeError('Лошадь на фото не найдена. Выберите её заново.')
            box = instance['box']
        if example_id is not None:
            example = self.example(example_id)
            # Другая лошадь группового примера получает другой ответ, а не сохранённый для цели.
            answer = (example['answer'] if box == example['detections'][example['target']]
                      else self.demo_answer(json.dumps([example_id, box], sort_keys=True).encode()))
            input_data = {'exampleId': example_id, 'box': box, 'channel': 'telegram', 'demo': True}
        else:
            validate_image(file)
            answer = self.demo_answer(file + json.dumps(box, sort_keys=True).encode())
            input_data = {'sha256': hashlib.sha256(file).hexdigest(), 'box': box, 'channel': 'telegram', 'demo': True}
        result = check_recognition({'requestId': str(uuid.uuid4()), 'createdAt': timestamp(), **answer,
                                    'target': {'box': box, 'polygon': None}}, self._catalog)
        try:
            with self.db:
                self.db.execute('INSERT INTO requests VALUES (?, ?, ?, ?)',
                                (result['requestId'], owner, json.dumps(result), json.dumps(input_data)))
        except sqlite3.Error:
            raise SafeError('Не удалось записать запрос. Проверьте свободное место и попробуйте ещё раз.') from None
        return result

    def get_request(self, request_id, owner):
        try:
            row = self.db.execute('SELECT recognition FROM requests WHERE id=? AND owner=?', (request_id, owner)).fetchone()
            if not row:
                raise SafeError('Этот запрос недоступен. Начните с /start.')
            decisions = self.db.execute('SELECT result FROM decisions WHERE request_id=? ORDER BY seq', (request_id,)).fetchall()
            return {'recognition': json.loads(row[0]), 'decisions': [json.loads(d[0]) for d in decisions]}
        except sqlite3.Error:
            raise SafeError('Не удалось перечитать запись. Повторите сохранение.') from None

    def save(self, request_id, owner, kind, individual_id, key):
        recognition = self.get_request(request_id, owner)['recognition']
        check_decision(kind, individual_id, recognition, self._catalog)
        payload = json.dumps({'requestId': request_id, 'owner': owner, 'type': kind, 'individualId': individual_id}, sort_keys=True)
        try:
            with self.db:
                existing = self.db.execute('SELECT payload, result FROM decisions WHERE key=?', (key,)).fetchone()
                if existing:
                    if existing[0] != payload:
                        raise SafeError('Это действие уже использовано для другого решения.')
                    return json.loads(existing[1])
                result = {'decisionId': str(uuid.uuid4()), 'requestId': request_id, 'type': kind, 'individualId': individual_id,
                          'channel': 'telegram', 'savedAt': timestamp(), 'persistent': True}
                self.db.execute('INSERT INTO decisions(key, request_id, payload, result) VALUES (?, ?, ?, ?)',
                                (key, request_id, payload, json.dumps(result)))
            return result
        except sqlite3.Error:
            raise SafeError('Не удалось сохранить решение. Повторите сохранение.') from None

    def close(self):
        self.db.close()


class HttpBackend:
    demo = False

    def __init__(self, url, token, network=None):
        self.url = backend_url(url)
        self.token = token
        self.network = network or Network()
        self._catalog = None

    def request(self, path, *, data=None, content_type='application/json', key=None):
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json'}
        if data is not None:
            headers['Content-Type'] = content_type
        if key:
            headers['Idempotency-Key'] = key
        return json_object(self.network.request(self.url + path, method='POST' if data is not None else 'GET', headers=headers, data=data))

    def image_url(self, value):
        try:
            if not text(value, 2048) or '\\' in value or value.startswith('//'):
                raise ValueError
            url = urljoin(self.url + '/', value) if value.startswith('/') else value
            parsed, origin = urlsplit(url), urlsplit(self.url)
            port = parsed.port if parsed.port is not None else (443 if parsed.scheme == 'https' else 80)
            origin_port = origin.port if origin.port is not None else (443 if origin.scheme == 'https' else 80)
            if (parsed.scheme, parsed.hostname, port) != (origin.scheme, origin.hostname, origin_port):
                raise ValueError
            if (parsed.username or parsed.password or parsed.query or parsed.fragment
                    or not re.fullmatch(r'/(?:api/)?v1/media/[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.(?:jpg|png)', parsed.path)):
                raise ValueError
            return url
        except ValueError:
            raise SafeError('Адрес фото не разрешён. Попросите организатора проверить каталог.') from None

    def image(self, value):
        data = self.network.request(self.image_url(value), headers={'Authorization': 'Bearer ' + self.token}, limit=MAX_IMAGE)
        validate_image(data)
        return data

    def catalog(self, *, refresh=False):
        if refresh or self._catalog is None:
            catalog = validate_catalog(self.request('/catalog'))
            for p in [*catalog['examples'], *(r for i in catalog['individuals'] for r in i['references'])]:
                self.image_url(p['image'])
            self.demo = catalog.get('mode') == 'demo' or catalog.get('demo') is True
            self._catalog = catalog
        return self._catalog

    def photo_fields(self, file, example_id):
        if (file is None) == (example_id is None):
            raise SafeError('Нужно одно фото или один готовый пример.')
        fields = {'channel': 'telegram'}
        if example_id is not None:
            if example_id not in {e['id'] for e in self.catalog()['examples']}:
                raise SafeError('Готовый пример недоступен.')
            fields['exampleId'] = example_id
        return fields

    def detect(self, *, file=None, example_id=None):
        fields = self.photo_fields(file, example_id)
        data, content_type = multipart(fields, upload_file(file) if file is not None else None)
        return check_detection(self.request('/detect', data=data, content_type=content_type))

    def identify(self, owner, *, file=None, example_id=None, box=None, instance_id=None):
        fields = self.photo_fields(file, example_id)
        if (box is None) == (instance_id is None):
            raise SafeError('Выберите одну лошадь на фото.')
        if box is not None:
            fields['box'] = check_box(box)
        elif text(instance_id):
            fields['instanceId'] = instance_id
        else:
            raise SafeError('Лошадь на фото не найдена. Выберите её заново.')
        data, content_type = multipart(fields, upload_file(file) if file is not None else None)
        return check_recognition(self.request('/identify', data=data, content_type=content_type), self.catalog(refresh=True))

    def save(self, request_id, owner, kind, individual_id, key):
        if kind == 'unknown':
            if individual_id is not None:
                raise SafeError('Для неизвестной особи ID должен отсутствовать.')
        elif kind not in ('confirm', 'correct') or not text(individual_id):
            raise SafeError('Выберите особь из каталога.')
        data = json.dumps({'type': kind, 'individualId': individual_id, 'channel': 'telegram'}).encode()
        result = self.request('/requests/' + quote(request_id, safe='') + '/decisions', data=data, key=key)
        if (result.get('persistent') is not True or not text(result.get('decisionId')) or result.get('requestId') != request_id
                or result.get('type') != kind or result.get('individualId') != individual_id or result.get('channel') != 'telegram'
                or not text(result.get('savedAt'))):
            raise SafeError('Сервис не подтвердил сохранение. Повторите сохранение.')
        return result

    def get_request(self, request_id, owner):
        result = self.request('/requests/' + quote(request_id, safe=''))
        try:
            historical = result.get('historicalIndividuals', [])
            if (not isinstance(historical, list) or len(historical) > 1000
                    or not all(text(i['id']) and text(i['name'], 64) and text(i['code'], 128) for i in historical)
                    or len({i['id'] for i in historical}) != len(historical)):
                raise ValueError
            known = {'individuals': [*self.catalog()['individuals'], *historical]}
            recognition = check_recognition(result['recognition'], known)
            if recognition['requestId'] != request_id or not isinstance(result['decisions'], list) or len(result['decisions']) > 10000:
                raise ValueError
            for decision in result['decisions']:
                check_decision(decision['type'], decision['individualId'], recognition, known)
                if (decision.get('requestId') != request_id
                        or decision.get('channel') not in ('web', 'telegram') or not text(decision.get('decisionId'))
                        or not text(decision.get('savedAt'))):
                    raise ValueError
            if historical:
                ids = {c['individualId'] for c in recognition['candidates']} | {d['individualId'] for d in result['decisions']}
                if any(i['id'] not in ids for i in historical):
                    raise ValueError
            return {**({'historicalIndividuals': historical} if historical else {}),
                    'recognition': recognition, 'decisions': result['decisions']}
        except (KeyError, TypeError, ValueError):
            raise SafeError('Не удалось перечитать сохранённое решение. Повторите сохранение.') from None

    def close(self):
        pass
