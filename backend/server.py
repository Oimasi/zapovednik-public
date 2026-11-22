"""Loopback HTTP API: два server-side actor, signed web session, SQLite append-only."""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import socket
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.parser import BytesHeaderParser
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .errors import MAX_IMAGE, SafeError, parse_json
from .images import image_info
from .metrics import Metrics
from .model import ID, SIDES, ModelClient, check_model_url

ROOT = Path(__file__).parent
MAX_BODY = MAX_IMAGE + 16 * 1024
MIN_BOX_AREA = 0.004
# shortcut: фиксированные демо-проценты для своего фото без модели; не результат inference.
DEMO_CONFIDENCE = (0.6, 0.25, 0.1)
BODY_TIMEOUT = 15
SESSION_AGE = 30 * 24 * 3600
COOKIE = 'cushki_session'
NOTE_KEY = r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}'
NOTES_PATH = re.compile(rf'/v1/catalog/({ID.pattern})/notes(?:/({NOTE_KEY}))?')
NOTE_WRITES_PER_MINUTE = 60


def timestamp():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def note_owner_tag(owner, note_id):
    # Проверяем существующую сессию, но не сохраняем связываемый между заметками ID сессии.
    return hmac.new(owner.encode(), ('horse-note:' + note_id).encode(), 'sha256').hexdigest()


def check_box(box):
    if (not isinstance(box, dict) or set(box) != {'x', 'y', 'w', 'h'}
            or not all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1 for v in box.values())
            or box['w'] <= 0 or box['h'] <= 0 or box['x'] + box['w'] > 1.000001 or box['y'] + box['h'] > 1.000001):
        raise SafeError('Некорректная рамка животного.')
    if box['w'] * box['h'] < MIN_BOX_AREA:
        raise SafeError('Рамка слишком маленькая: обведите лошадь целиком.')
    return {k: float(v) for k, v in box.items()}


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    bot_token: str
    web_token: str
    session_secret: str
    db_path: Path
    assets_path: Path
    public_origin: str
    revision: str
    max_storage_bytes: int = 1073741824
    min_free_disk_bytes: int = 536870912
    model_url: str = ''
    model_token: str = ''
    model_catalog_path: Path | None = None

    def __post_init__(self):
        if self.host != '127.0.0.1' or not 0 <= self.port <= 65535:
            raise ValueError('BACKEND_HOST должен быть 127.0.0.1; проверьте BACKEND_PORT.')
        if self.max_storage_bytes <= 0 or self.min_free_disk_bytes < 256 * 1024 * 1024:
            raise ValueError('Квота БД должна быть положительной, резерв диска — не менее 256 МиБ.')
        values = (self.bot_token, self.web_token, self.session_secret)
        if any(len(s) < 32 or len(s) > 512 or not s.isascii() or any(ord(c) <= 32 or ord(c) >= 127 for c in s) for s in values) or len(set(values)) != 3:
            raise ValueError('Задайте три разных случайных секрета длиной от 32 символов.')
        origin = urlsplit(self.public_origin)
        if (origin.scheme != 'https' or not origin.hostname or origin.path or origin.query or origin.fragment
                or origin.username or origin.password or any(ord(c) < 33 for c in self.public_origin)):
            raise ValueError('PUBLIC_ORIGIN должен быть HTTPS origin без пути.')
        if self.model_url:
            check_model_url(self.model_url)
            token = self.model_token
            if (not 32 <= len(token) <= 512 or not token.isascii() or any(ord(c) <= 32 or ord(c) >= 127 for c in token)
                    or token in values):
                raise ValueError('MODEL_TOKEN: отдельный случайный секрет от 32 символов.')
        elif self.model_token or self.model_catalog_path:
            raise ValueError('MODEL_TOKEN и MODEL_CATALOG_PATH задаются только вместе с MODEL_URL.')

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(env.get('BACKEND_HOST', '127.0.0.1'), int(env.get('BACKEND_PORT', '18701')),
                   env.get('BACKEND_TOKEN', ''), env.get('WEB_PROXY_TOKEN', ''), env.get('WEB_SESSION_SECRET', ''),
                   Path(env.get('BACKEND_DB_PATH', '/var/lib/cushki/backend/demo.sqlite')),
                   Path(env.get('BACKEND_ASSETS_PATH', '/var/lib/cushki/assets')),
                   env.get('PUBLIC_ORIGIN', 'https://cushki.example'), env.get('RELEASE_SHA', 'unknown'),
                   int(env.get('BACKEND_MAX_STORAGE_BYTES', '1073741824')),
                   int(env.get('BACKEND_MIN_FREE_DISK_BYTES', '536870912')),
                   env.get('MODEL_URL', ''), env.get('MODEL_TOKEN', ''),
                   Path(env['MODEL_CATALOG_PATH']) if env.get('MODEL_CATALOG_PATH') else None)


def load_manifest():
    return json.loads((ROOT / 'demo/manifest.json').read_text(encoding='utf-8'))


def photos(manifest):
    return [r for i in manifest['individuals'] for r in i['references']] + manifest['examples']


def asset_path(root, photo):
    root = root.resolve()
    relative = photo['image']
    if (not isinstance(relative, str)
            or not re.fullmatch(r'(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)', relative)):
        raise SafeError('Недопустимый путь фото.')
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        raise SafeError('Недопустимый путь фото.')
    return target


def check_catalog(manifest, demo):
    """Каталог проверяется при старте: сайт строго валидирует те же поля и отвергнет весь ответ."""
    def text(value):
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError('Некорректный каталог: ожидалась строка.')
        return value

    def photo(value):
        if not isinstance(value, dict) or not isinstance(value.get('id'), str) or not ID.fullmatch(value['id']):
            raise ValueError('Некорректный каталог: ID фото.')
        try:
            asset_path(Path('.'), value)
        except SafeError:
            raise ValueError('Некорректный каталог: путь фото.') from None
        source = value.get('source')
        if not isinstance(source, dict):
            raise ValueError('Некорректный каталог: source.')
        text(source.get('license'))
        # У фото заповедника нет внешней страницы, автора и URL лицензии: null, а не выдуманные значения.
        for key in ('file', 'page', 'author', 'licenseUrl'):
            if source.get(key) is not None:
                text(source[key])
        return value['id']

    if not isinstance(manifest, dict) or not isinstance(manifest.get('individuals'), list) or not manifest['individuals']:
        raise ValueError('Некорректный каталог: нет особей.')
    text(manifest.get('note'))
    ids, photo_ids = [], []
    for individual in manifest['individuals']:
        if (not isinstance(individual, dict) or not isinstance(individual.get('id'), str) or not ID.fullmatch(individual['id'])
                or type(individual.get('born')) is not int or not 1900 <= individual['born'] <= 2200
                or not isinstance(individual.get('references'), list) or not 1 <= len(individual['references']) <= 100):
            raise ValueError('Некорректный каталог: особь.')
        for key in ('code', 'name', 'sex'):
            text(individual.get(key))
        if 'card' in individual and not isinstance(individual['card'], dict):
            raise ValueError('Некорректный каталог: card.')
        ids.append(individual['id'])
        for reference in individual['references']:
            photo_ids.append(photo(reference))
            text(reference.get('view'))
            if reference.get('side') not in SIDES:
                raise ValueError('Некорректный каталог: side эталона.')
    examples = manifest.get('examples')
    if not isinstance(examples, list) or len(examples) > 100:
        raise ValueError('Некорректный каталог: examples.')
    for example in examples:
        photo_ids.append(photo(example))
        text(example.get('title'))
        detections = example.get('detections')
        if not isinstance(detections, list) or not 1 <= len(detections) <= 100:
            raise ValueError('Некорректный каталог: detections.')
        try:
            for box in detections:
                check_box(box)
        except SafeError:
            raise ValueError('Некорректный каталог: рамка примера.') from None
        if type(example.get('target')) is not int or not 0 <= example['target'] < len(detections):
            raise ValueError('Некорректный каталог: target.')
        if demo:
            answer = example.get('answer')
            candidates = answer.get('candidates') if isinstance(answer, dict) else None
            if (not isinstance(candidates, list) or len(candidates) > 3 or answer.get('side') not in SIDES
                    or type(answer.get('isNewSuspected')) is not bool
                    or any(not isinstance(c, dict) or set(c) != {'individualId', 'confidence'} or c['individualId'] not in ids
                           or type(c['confidence']) not in (int, float) or not 0 <= c['confidence'] <= 1 for c in candidates)
                    or len({c['individualId'] for c in candidates}) != len(candidates)
                    or [c['confidence'] for c in candidates] != sorted((c['confidence'] for c in candidates), reverse=True)):
                raise ValueError('Некорректные кандидаты demo manifest.')
    if len(set(ids)) != len(ids) or len(set(photo_ids)) != len(photo_ids):
        raise ValueError('Некорректный каталог: повтор ID.')
    return ids


class Store:
    def __init__(self, config, metrics):
        self.config = config
        self.model = ModelClient(config.model_url, config.model_token, metrics) if config.model_url else None
        self.mode = 'model' if self.model else 'demo'
        demo_catalog = config.model_catalog_path is None
        # Фото реального каталога лежат рядом с ним (refs/...); выход за его папку запрещает asset_path.
        self.media_root = config.assets_path if demo_catalog else config.model_catalog_path.parent
        if demo_catalog:
            self.manifest = load_manifest()
        else:
            try:
                self.manifest = parse_json(config.model_catalog_path.read_text(encoding='utf-8'))
            except SafeError:
                raise ValueError('MODEL_CATALOG_PATH: некорректный JSON.') from None
        self.ids = check_catalog(self.manifest, demo=self.model is None)
        self.media = {p['id']: p for p in photos(self.manifest)}
        self.examples = {p['id']: p for p in self.manifest['examples']}
        self.catalog = json.loads(encode(self.manifest))
        if self.model is None:
            self.catalog.update(mode='demo', demo=True, note='Демо')
        else:
            # Модельный режим с демо-каталогом остаётся явно помеченным как демо-данные.
            self.catalog.update(mode='model', demo=demo_catalog,
                                note='Демо-каталог' if demo_catalog else self.catalog['note'])
        for photo in photos(self.catalog):
            # answer и truthIdentity — правильные ответы для проверки; клиентам их не отдаём.
            photo.pop('answer', None)
            photo.pop('truthIdentity', None)
            photo['image'] = photo['thumb'] = '/v1/media/' + photo['id'] + '.jpg'
        config.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS requests (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, recognition TEXT NOT NULL,
                    original BLOB NOT NULL, box TEXT NOT NULL, metadata TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS decisions (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE NOT NULL,
                    request_id TEXT NOT NULL REFERENCES requests(id), payload TEXT NOT NULL,
                    result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS detections (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, sha256 TEXT NOT NULL,
                    result TEXT NOT NULL, metadata TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS individuals (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, entry TEXT NOT NULL, photos TEXT NOT NULL,
                    metadata TEXT NOT NULL);
                CREATE TRIGGER IF NOT EXISTS individuals_no_update BEFORE UPDATE ON individuals
                    BEGIN SELECT RAISE(ABORT, 'append-only'); END;
                CREATE TABLE IF NOT EXISTS horse_notes (
                    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, horse_id TEXT NOT NULL,
                    text TEXT NOT NULL, created_at TEXT NOT NULL, owner_tag TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS horse_notes_recent ON horse_notes(horse_id, seq DESC);
                CREATE TRIGGER IF NOT EXISTS requests_no_update BEFORE UPDATE ON requests
                    BEGIN SELECT RAISE(ABORT, 'append-only'); END;
                CREATE TRIGGER IF NOT EXISTS requests_no_delete BEFORE DELETE ON requests
                    BEGIN SELECT RAISE(ABORT, 'append-only'); END;
                CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON decisions
                    BEGIN SELECT RAISE(ABORT, 'append-only'); END;
                CREATE TRIGGER IF NOT EXISTS decisions_no_delete BEFORE DELETE ON decisions
                    BEGIN SELECT RAISE(ABORT, 'append-only'); END;
                CREATE TRIGGER IF NOT EXISTS detections_no_update BEFORE UPDATE ON detections
                    BEGIN SELECT RAISE(ABORT, 'append-only'); END;
                CREATE TRIGGER IF NOT EXISTS detections_no_delete BEFORE DELETE ON detections
                    BEGIN SELECT RAISE(ABORT, 'append-only'); END;
            ''')

        # Зарегистрированные людьми особи (новая особь без переобучения модели) — поверх каталога.
        self.registered_media = {}  # photo id -> (request_id, owner)
        with closing(self.connect()) as db:
            for entry, photos_json in db.execute('SELECT entry, photos FROM individuals ORDER BY rowid'):
                self.add_individual(json.loads(entry), json.loads(photos_json))

    def add_individual(self, entry, photo_refs):
        for photo_id, request_id in photo_refs.items():
            self.registered_media[photo_id] = request_id
        self.catalog['individuals'].append(entry)
        self.ids.append(entry['id'])

    def registered_image(self, photo_id):
        with closing(self.connect()) as db:
            row = db.execute('SELECT original FROM requests WHERE id=?', (self.registered_media[photo_id],)).fetchone()
        if row is None:
            raise SafeError('Фото пока недоступно.', 503, 'assets_unavailable')
        mime, _ = image_info(row[0])
        return row[0], mime

    def register(self, owner, channel, payload):
        """Новая особь из 3–10 уже распознанных фото этого владельца (оригиналы и рамки — из requests)."""
        if self.model is None:
            raise SafeError('Добавление особи доступно только с моделью.', 503, 'model_unavailable')
        if (not isinstance(payload, dict) or set(payload) != {'name', 'requestIds', 'channel'}
                or not isinstance(payload['name'], str) or not 1 <= len(payload['name'].strip()) <= 60
                or not isinstance(payload['requestIds'], list) or not 3 <= len(payload['requestIds']) <= 10
                or len(set(map(str, payload['requestIds']))) != len(payload['requestIds'])):
            raise SafeError('Нужны кличка и от 3 до 10 разных фото.')
        name = payload['name'].strip()
        if any(i.get('name', '').strip().lower() == name.lower() for i in self.catalog['individuals']):
            raise SafeError('Особь с такой кличкой уже есть.', 409, 'conflict')
        images, boxes, request_ids = [], [], []
        with closing(self.connect()) as db:
            for request_id in payload['requestIds']:
                row = db.execute('SELECT original, box FROM requests WHERE id=? AND owner=?',
                                 (str(request_id), owner)).fetchone()
                if row is None:
                    raise SafeError('Одно из фото недоступно. Распознайте его заново.', 404, 'not_found')
                mime, _ = image_info(row[0])
                images.append((row[0], mime))
                boxes.append(json.loads(row[1]))
                request_ids.append(str(request_id))
        individual_id = 'new-' + secrets.token_hex(4)
        try:
            status, answer = self.model.register(name, individual_id, images, boxes)
        except Exception:  # noqa: BLE001 — сеть/модель: понятная ошибка человеку
            raise SafeError('Сервис модели недоступен. Повторите позже.', 503, 'model_unavailable') from None
        if status != 200 or not isinstance(answer, dict) or answer.get('individualId') != individual_id:
            code = (answer.get('error') or {}).get('code') if isinstance(answer, dict) else None
            raise SafeError({'too_few_images': 'Модель не нашла лошадь минимум на 3 фото.'}.get(code, 'Модель не приняла фото.'),
                            400, code or 'model_rejected')
        warnings = [w for w in answer.get('warnings', []) if isinstance(w, str)][:20]
        refs = {f'{individual_id}-{n + 1}': rid for n, rid in enumerate(request_ids)}
        entry = {'id': individual_id, 'code': '—', 'name': name, 'sex': None, 'born': None, 'card': None,
                 'registered': True,
                 'references': [{'id': pid, 'image': '/v1/media/' + pid + '.jpg', 'thumb': '/v1/media/' + pid + '.jpg',
                                 'source': {'file': None, 'page': None, 'author': None,
                                            'license': 'Фото добавлено сотрудником при регистрации особи',
                                            'licenseUrl': None},
                                 'view': 'регистрация', 'side': 'unknown'} for pid in refs]}
        metadata = {'channel': channel, 'createdAt': timestamp(), 'model': answer.get('model_version'),
                    'warnings': warnings}
        self.insert('INSERT INTO individuals VALUES (?, ?, ?, ?, ?)',
                    (individual_id, owner, encode(entry), encode(refs), encode(metadata)))
        self.add_individual(entry, refs)
        return {'individual': entry, 'nUsed': answer.get('n_used'), 'warnings': warnings}

    def send_feedback(self, request_id, kind, individual):
        """Выбор человека → модели в фоне: подтверждённое фото становится эталоном (без переобучения)."""
        if self.model is None:
            return
        with closing(self.connect()) as db:
            row = db.execute('SELECT metadata FROM requests WHERE id=?', (request_id,)).fetchone()
        feature = row and json.loads(row[0]).get('featureId')
        if not feature:
            return

        def run():
            try:
                self.model.feedback(feature, individual if kind != 'unknown' else '')
            except Exception:  # noqa: BLE001 — решение уже сохранено; обратная связь необязательна
                pass
        threading.Thread(target=run, daemon=True).start()

    def connect(self):
        db = sqlite3.connect(self.config.db_path, timeout=5)
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA busy_timeout=5000')
        db.execute('PRAGMA synchronous=FULL')
        return db

    def image(self, photo):
        try:
            path = asset_path(self.media_root, photo)
            with path.open('rb') as stream:
                data = stream.read(MAX_IMAGE + 1)
        except OSError:
            raise SafeError('Фото пока недоступно.', 503, 'assets_unavailable') from None
        mime, size = image_info(data)
        return data, mime, size

    def check_storage(self, payload_bytes):
        # Вызывается под BEGIN IMMEDIATE: другой writer не пройдёт проверку до нашего commit/rollback.
        try:
            sizes = {}
            for suffix in ('', '-wal', '-shm', '-journal'):
                try:
                    sizes[suffix] = Path(str(self.config.db_path) + suffix).stat().st_size
                except FileNotFoundError:
                    sizes[suffix] = 0
            # Резерв на DB + WAL, страницы/индексы и перенос существующего WAL в DB при checkpoint.
            growth = 4 * payload_bytes + 512 * 1024 + sizes['-wal']
            free = shutil.disk_usage(self.config.db_path.parent).free
        except OSError:
            raise SafeError('Не удалось проверить доступное место. Повторите позже.', 503, 'storage_unavailable') from None
        if (sum(sizes.values()) + growth > self.config.max_storage_bytes
                or free - growth < self.config.min_free_disk_bytes):
            raise SafeError('Недостаточно места для безопасного сохранения. Обратитесь к организатору.', 507, 'storage_full')

    def photo(self, fields, upload):
        """Ровно один снимок: байты файла или готовый пример. → (bytes, mime, (w, h), exampleId|None)."""
        example_id = fields.get('exampleId')
        if (upload is None) == (example_id is None):
            raise SafeError('Нужно одно фото или один готовый пример.')
        if example_id is not None:
            example = self.examples.get(example_id)
            if example is None:
                raise SafeError('Этот пример или цель недоступны.')
            original, mime, size = self.image(example)
        else:
            original, declared_mime = upload
            mime, size = image_info(original)
            if declared_mime not in (mime, 'application/octet-stream'):
                raise SafeError('Тип файла не соответствует содержимому.')
        return original, mime, size, example_id

    def insert(self, sql, values):
        """Одна новая append-only запись с проверкой квоты под тем же write lock."""
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self.check_storage(sum(len(v) if isinstance(v, bytes) else len(v.encode()) for v in values))
            db.execute(sql, values)

    def notes(self, horse_id, owner):
        with closing(self.connect()) as db:
            rows = db.execute('SELECT id, text, created_at, owner_tag FROM horse_notes '
                              'WHERE horse_id = ? ORDER BY seq DESC LIMIT 30', (horse_id,))
            return [{'id': note_id, 'text': text, 'createdAt': created,
                     'canDelete': hmac.compare_digest(tag, note_owner_tag(owner, note_id))}
                    for note_id, text, created, tag in rows]

    def publish_note(self, horse_id, owner, payload, key):
        if not re.fullmatch(NOTE_KEY, key):
            raise SafeError('Требуется UUID публикации.')
        if not isinstance(payload, dict) or set(payload) != {'text'} or not isinstance(payload['text'], str):
            raise SafeError('Нужен только текст заметки.')
        text = payload['text'].replace('\r\n', '\n').replace('\r', '\n').strip(' \n\t\u00a0')
        if (not text.strip() or len(text) > 600
                or re.search(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]', text)):
            raise SafeError('Введите от 1 до 600 символов обычного текста.')
        tag = note_owner_tag(owner, key)
        created = timestamp()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT horse_id, text, created_at, owner_tag FROM horse_notes WHERE id = ?', (key,)).fetchone()
            if previous is not None:
                if previous[:2] != (horse_id, text) or not hmac.compare_digest(previous[3], tag):
                    raise SafeError('Публикация не совпадает с предыдущей попыткой.', 409, 'conflict')
                created = previous[2]
            else:
                values = (key, horse_id, text, created, tag)
                self.check_storage(sum(len(v.encode()) for v in values))
                db.execute('INSERT INTO horse_notes(id, horse_id, text, created_at, owner_tag) VALUES (?, ?, ?, ?, ?)', values)
        return {'id': key, 'text': text, 'createdAt': created, 'canDelete': True}

    def delete_note(self, horse_id, owner, note_id):
        with closing(self.connect()) as db, db:
            deleted = db.execute('DELETE FROM horse_notes WHERE horse_id = ? AND id = ? AND owner_tag = ?',
                                 (horse_id, note_id, note_owner_tag(owner, note_id)))
            if not deleted.rowcount:
                raise SafeError('Заметка не найдена.', 404, 'not_found')

    def detect(self, owner, channel, fields, upload):
        original, mime, size, example_id = self.photo(fields, upload)
        digest = hashlib.sha256(original).hexdigest()
        metadata = {'mode': self.mode, 'channel': channel, 'exampleId': example_id, 'mime': mime,
                    'revision': self.config.revision, 'createdAt': timestamp()}
        if self.model:
            (width, height, found, version), raw, latency = self.model.detect(original, mime, size)
            metadata.update(method='model', model={'version': version, 'latencyMs': round(latency * 1000),
                                                   'response': raw})
        else:
            # shortcut: без модели рамки есть только у готовых примеров; своё фото — рамка вручную.
            width, height = size
            boxes = self.examples[example_id]['detections'] if example_id else []
            found = [{'box': check_box(box), 'polygon': None, 'score': 1.0} for box in boxes]
            metadata['method'] = 'demo-catalog' if example_id else 'demo-none'
        detection_id = uuid.uuid4().hex
        # instanceId выдаёт backend: ID модели не уникальны между снимками, а наш привязан к записи detect.
        instances = [{'instanceId': f'{detection_id}-{n}', 'box': item['box'], 'polygon': item['polygon'],
                      'score': item['score']} for n, item in enumerate(found)]
        metadata['modelInstanceIds'] = [item.get('modelInstanceId') for item in found]
        result = {'imageW': width, 'imageH': height, 'instances': instances}
        self.insert('INSERT INTO detections VALUES (?, ?, ?, ?, ?)',
                    (detection_id, owner, digest, encode(result), encode(metadata)))
        return result

    def instance(self, owner, digest, instance_id):
        """Лошадь из detect того же снимка (те же байты) того же владельца."""
        match = re.fullmatch(r'([a-f0-9]{32})-([0-9]{1,3})', instance_id)
        row = None
        if match:
            with closing(self.connect()) as db:
                row = db.execute('SELECT result FROM detections WHERE id=? AND owner=? AND sha256=?',
                                 (match[1], owner, digest)).fetchone()
        found = row and next((i for i in json.loads(row[0])['instances'] if i['instanceId'] == instance_id), None)
        if not found:
            raise SafeError('Лошадь не найдена на этом снимке. Найдите лошадей заново.')
        return found

    def identify(self, owner, channel, fields, upload):
        if len({'box', 'instanceId'} & set(fields)) != 1 or 'channel' not in fields:
            raise SafeError('Нужна одна цель: instanceId из поиска или рамка box.')
        original, mime, size, example_id = self.photo(fields, upload)
        digest = hashlib.sha256(original).hexdigest()
        instance_id = fields.get('instanceId')
        if instance_id is None:
            box, polygon = check_box(parse_json(fields['box'])), None
        else:
            found = self.instance(owner, digest, instance_id)
            box, polygon = found['box'], found['polygon']
        metadata = {'mode': self.mode, 'demo': self.model is None, 'channel': channel, 'exampleId': example_id,
                    'instanceId': instance_id, 'sha256': digest, 'mime': mime, 'revision': self.config.revision}
        if self.model:
            (answer, version), raw, latency = self.model.identify(original, mime, box, polygon, set(self.ids))
            metadata.update(method='model', model={'version': version, 'latencyMs': round(latency * 1000),
                                                   'response': raw})
            try:
                feature = json.loads(raw).get('featureId')
                if isinstance(feature, str) and re.fullmatch(r'[0-9a-f]{32}', feature):
                    metadata['featureId'] = feature
            except ValueError:
                pass
        elif example_id is not None:
            example = self.examples[example_id]
            if box != check_box(example['detections'][example['target']]):
                raise SafeError('Этот пример или цель недоступны.')
            # shortcut: demo-answer не распознаёт животных; заменяется моделью при MODEL_URL.
            answer = {**json.loads(encode(example['answer'])), 'target': {'box': box, 'polygon': polygon}}
            metadata['method'] = 'demo-answer'
        else:
            # shortcut: SHA256 не оценивает сходство животных; только детерминированный демо-ответ.
            seed = hashlib.sha256(original + encode(box).encode()).digest()
            offset = int.from_bytes(seed[:4], 'big') % len(self.ids)
            candidates = [{'individualId': i, 'confidence': c}
                          for i, c in zip((self.ids + self.ids)[offset:offset + 3], DEMO_CONFIDENCE)]
            answer = {'side': 'unknown', 'candidates': candidates, 'isNewSuspected': False,
                      'target': {'box': box, 'polygon': polygon}}
            metadata['method'] = 'sha256'
        result = {'requestId': str(uuid.uuid4()), 'createdAt': timestamp(), **answer}
        self.insert('INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?)',
                    (result['requestId'], owner, encode(result), original, encode(box), encode(metadata)))
        return result

    @staticmethod
    def recognition(db, request_id, owner):
        row = db.execute('SELECT recognition FROM requests WHERE id=? AND owner=?', (request_id, owner)).fetchone()
        if row is None:
            raise SafeError('Запрос недоступен.', 404, 'not_found')
        return json.loads(row[0])

    def get_request(self, request_id, owner):
        with closing(self.connect()) as db:
            recognition = self.recognition(db, request_id, owner)
            rows = db.execute('SELECT result FROM decisions WHERE request_id=? ORDER BY seq', (request_id,)).fetchall()
        return {'recognition': recognition, 'decisions': [json.loads(row[0]) for row in rows]}

    def save(self, request_id, owner, channel, payload, key):
        try:
            if len(key) != 36 or str(uuid.UUID(key)) != key.lower():
                raise ValueError
        except (ValueError, AttributeError):
            raise SafeError('Idempotency-Key должен быть UUID.') from None
        if not isinstance(payload, dict) or set(payload) != {'type', 'individualId', 'channel'}:
            raise SafeError('Некорректное решение.')
        canonical = encode({'requestId': request_id, 'owner': owner, **payload})
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            recognition = self.recognition(db, request_id, owner)
            existing = db.execute('SELECT payload, result FROM decisions WHERE key=?', (key.lower(),)).fetchone()
            if existing:
                if existing[0] != canonical:
                    raise SafeError('Ключ уже использован для другого решения.', 409, 'idempotency_conflict')
                return {**json.loads(existing[1]), 'persistent': True}
            kind, individual = payload['type'], payload['individualId']
            first = recognition['candidates'][0] if recognition['candidates'] else None
            # Записи v1 хранят кандидатов строками, v2 — объектами; старые записи не переписываются.
            first = first['individualId'] if isinstance(first, dict) else first
            if (kind not in ('confirm', 'correct', 'unknown')
                    or (kind == 'unknown' and individual is not None)
                    or (kind != 'unknown' and (not isinstance(individual, str) or individual not in self.ids))
                    or (kind == 'confirm' and (first is None or individual != first))
                    or (kind == 'correct' and individual == first)):
                raise SafeError('Решение не соответствует каталогу или первому кандидату.')
            result = {'decisionId': str(uuid.uuid4()), 'requestId': request_id, 'type': kind, 'individualId': individual,
                      'channel': channel, 'savedAt': timestamp()}
            result_json = encode(result)
            self.check_storage(sum(len(s.encode()) for s in (key, request_id, canonical, result_json)))
            db.execute('INSERT INTO decisions(key, request_id, payload, result) VALUES (?, ?, ?, ?)',
                       (key.lower(), request_id, canonical, result_json))
        self.send_feedback(request_id, kind, individual)
        return {**result, 'persistent': True}


def header_message(data):
    if len(data) > 4096 or any(c < 32 and c not in (9, 10, 13) for c in data):
        raise SafeError('Некорректные MIME-заголовки.')
    message = BytesHeaderParser(policy=policy.default).parsebytes(data + b'\r\n\r\n')
    if message.defects or any(getattr(v, 'defects', ()) for v in message.values()):
        raise SafeError('Некорректные MIME-заголовки.')
    if len(message.keys()) != len(set(k.lower() for k in message.keys())):
        raise SafeError('Повтор MIME-заголовка.')
    return message


DETECT_FIELDS = ({'file', 'exampleId', 'channel'}, (1, 2))
IDENTIFY_FIELDS = ({'file', 'exampleId', 'instanceId', 'box', 'channel'}, (3,))


def parse_multipart(content_type, body, allowed):
    names, counts = allowed
    message = header_message(b'Content-Type: ' + content_type.encode('ascii'))
    boundary = message.get_boundary()
    if (message.get_content_type() != 'multipart/form-data' or not boundary
            or not re.fullmatch(r"[A-Za-z0-9'()+_,./:=?-]{1,70}", boundary)):
        raise SafeError('Нужен multipart/form-data с корректной границей.')
    delimiter = b'--' + boundary.encode()
    if not body.startswith(delimiter + b'\r\n') or not body.endswith(b'\r\n' + delimiter + b'--\r\n'):
        raise SafeError('Незавершённый multipart.')
    parts = body[len(delimiter) + 2:-(len(delimiter) + 6)].split(b'\r\n' + delimiter + b'\r\n', max(counts))
    if len(parts) not in counts:
        raise SafeError('Неверное число multipart-полей.')
    fields, upload, seen = {}, None, set()
    for part in parts:
        headers, separator, data = part.partition(b'\r\n\r\n')
        if not separator:
            raise SafeError('Некорректное multipart-поле.')
        headers = header_message(headers)
        name = headers.get_param('name', header='content-disposition')
        if (headers.get_content_disposition() != 'form-data' or name not in names
                or name in seen or headers.get('Content-Transfer-Encoding') is not None):
            raise SafeError('Неизвестное или повторное multipart-поле.')
        seen.add(name)
        filename = headers.get_filename()
        if name == 'file':
            if (not filename or len(filename) > 200 or filename in ('.', '..')
                    or any(c in filename for c in '/\\') or any(ord(c) < 32 for c in filename)):
                raise SafeError('Недопустимое имя файла.')
            if len(data) > MAX_IMAGE:
                raise SafeError('Фото больше 20 МиБ.', 413, 'payload_too_large')
            upload = (data, headers.get_content_type())
        else:
            if filename is not None or len(data) > 2048:
                raise SafeError('Слишком большое текстовое поле.')
            try:
                fields[name] = data.decode('utf-8')
            except UnicodeError:
                raise SafeError('Текстовые поля должны быть UTF-8.') from None
    return fields, upload


class Handler(BaseHTTPRequestHandler):
    server_version = 'CushkiDemo'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(BODY_TIMEOUT)
        self.cookie_header = None

    def log_message(self, format, *args):
        # Не логируем URL, request/session IDs, заголовки, тела и приватные пути.
        return

    def send_error(self, code, message=None, explain=None):
        self.reply(code, {'error': {'code': 'http_error', 'message': 'Некорректный HTTP-запрос.'}})

    def reply(self, status, data, mime='application/json; charset=utf-8'):
        raw = encode(data).encode() if mime.startswith('application/json') else data
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Connection', 'close')
        if getattr(self, 'cookie_header', None):
            self.send_header('Set-Cookie', self.cookie_header)
        self.end_headers()
        self.wfile.write(raw)
        self.close_connection = True

    def actor(self):
        values = self.headers.get_all('Authorization', [])
        if len(values) == 1 and values[0].isascii():
            token = values[0]
            if hmac.compare_digest(token, 'Bearer ' + self.server.config.bot_token):
                return 'telegram', 'bot'
            if hmac.compare_digest(token, 'Bearer ' + self.server.config.web_token):
                return 'web', self.web_owner()
        raise SafeError('Требуется авторизация.', 401, 'unauthorized')

    def web_owner(self):
        nonce = None
        secret = self.server.config.session_secret.encode()
        try:
            cookie = SimpleCookie(self.headers.get('Cookie', ''))
            value = cookie[COOKIE].value
            raw, signature = value.rsplit('.', 1)
            candidate, expires = raw.split('.')
            if (re.fullmatch('[a-f0-9]{64}', candidate) and re.fullmatch('[a-f0-9]{64}', signature)
                    and time.time() < int(expires) <= time.time() + SESSION_AGE + 60
                    and hmac.compare_digest(signature, hmac.new(secret, raw.encode(), 'sha256').hexdigest())):
                nonce = candidate
        except (CookieError, KeyError, ValueError):
            pass  # Недействительная cookie не даёт доступ к старой сессии.
        nonce = nonce or secrets.token_hex(32)
        raw = nonce + '.' + str(int(time.time()) + SESSION_AGE)
        value = raw + '.' + hmac.new(secret, raw.encode(), 'sha256').hexdigest()
        self.cookie_header = f'{COOKIE}={value}; Path=/api; Max-Age={SESSION_AGE}; HttpOnly; Secure; SameSite=Lax'
        return 'web:' + hashlib.sha256(nonce.encode()).hexdigest()

    def body(self, limit):
        lengths = self.headers.get_all('Content-Length', [])
        if self.headers.get('Transfer-Encoding') or len(lengths) != 1 or not re.fullmatch('[0-9]{1,12}', lengths[0]):
            raise SafeError('Требуется один корректный Content-Length.')
        length = int(lengths[0])
        if length > limit:
            raise SafeError('Запрос слишком большой.', 413, 'payload_too_large')
        result = bytearray()
        deadline = time.monotonic() + BODY_TIMEOUT
        while len(result) < length:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SafeError('Время загрузки истекло.', 408, 'request_timeout')
            self.connection.settimeout(remaining)
            chunk = self.rfile.read1(min(65536, length - len(result)))
            if not chunk:
                raise SafeError('Тело запроса не завершено.')
            result.extend(chunk)
        return bytes(result)

    def dispatch(self):
        ticket = None
        self.operation_succeeded = False
        try:
            if self.command == 'GET' and self.path == '/health':
                store = self.server.store
                with closing(store.connect()) as db:
                    db.execute('SELECT id FROM requests LIMIT 1').fetchone()
                health = {'status': 'ok', 'mode': store.mode, 'revision': self.server.config.revision}
                if store.model:
                    # Backend жив и без модели: деплой не должен откатываться из-за GPU-сервиса.
                    health.update(model='ok' if store.model.available() else 'unavailable',
                                  catalog='demo' if store.catalog['demo'] else 'model')
                self.reply(200, health)
                return
            if self.command == 'GET' and self.path == '/metrics':
                auth = self.headers.get_all('Authorization', [])
                if (len(auth) != 1 or not auth[0].isascii()
                        or not hmac.compare_digest(auth[0], 'Bearer ' + self.server.config.bot_token)):
                    raise SafeError('Требуется авторизация бота.', 401, 'unauthorized')
                self.reply(200, self.server.metrics.render(self.server.store), 'text/plain; version=0.0.4; charset=utf-8')
                return
            channel, owner = self.actor()
            request = re.fullmatch(r'/v1/requests/([a-f0-9-]{36})(/decisions)?', self.path)
            if self.command == 'POST':
                operation = {'/v1/detect': 'detect', '/v1/identify': 'identify'}.get(self.path)
                operation = operation or ('save' if request and request[2] else None)
                if operation:
                    ticket = self.server.metrics.start(channel, operation)
            if channel == 'web' and self.command == 'POST':
                origins = self.headers.get_all('Origin', [])
                if origins and origins != [self.server.config.public_origin]:
                    raise SafeError('Origin запроса не разрешён.', 403, 'forbidden')
            store = self.server.store
            if self.command == 'GET' and self.path == '/v1/catalog':
                self.reply(200, store.catalog)
                return
            media = re.fullmatch(r'/v1/media/([A-Za-z0-9][A-Za-z0-9_-]{0,127})\.jpg', self.path)
            if self.command == 'GET' and media and media[1] in store.registered_media:
                data, mime = store.registered_image(media[1])
                self.reply(200, data, mime)
                return
            if self.command == 'GET' and media and media[1] in store.media:
                data, mime, _ = store.image(store.media[media[1]])
                self.reply(200, data, mime)
                return
            if self.command == 'GET' and request and request[2] is None:
                self.reply(200, store.get_request(request[1], owner))
                return
            if self.command == 'POST' and self.path in ('/v1/detect', '/v1/identify'):
                identify = self.path == '/v1/identify'
                content_type = self.headers.get('Content-Type', '')
                if not content_type.lower().startswith('multipart/form-data;'):
                    # Лимит проверяется до чтения и разбора MIME.
                    if int(self.headers.get('Content-Length', '0')) > MAX_BODY:
                        raise SafeError('Запрос слишком большой.', 413, 'payload_too_large')
                    raise SafeError('Нужен multipart/form-data.', 415, 'unsupported_media_type')
                fields, upload = parse_multipart(content_type, self.body(MAX_BODY),
                                                 IDENTIFY_FIELDS if identify else DETECT_FIELDS)
                # Сайт не шлёт channel в detect; если поле есть, оно обязано совпасть с токеном.
                if (identify or 'channel' in fields) and fields.get('channel') != channel:
                    raise SafeError('Канал не соответствует авторизации.', 403, 'forbidden')
                result = (store.identify if identify else store.detect)(owner, channel, fields, upload)
                self.operation_succeeded = True
                self.reply(200, result)
                return
            if self.command == 'POST' and self.path == '/v1/individuals':
                # Регистрация публикует снимки в общем каталоге — только сотрудник с кодом (OPERATOR_CODE в env).
                expected = os.environ.get('OPERATOR_CODE', '')
                given = self.headers.get_all('X-Operator-Code', [])
                if len(expected) < 8:
                    raise SafeError('Добавление особи не включено на сервере.', 503, 'registration_disabled')
                if len(given) != 1 or not given[0].isascii() or not hmac.compare_digest(given[0], expected):
                    raise SafeError('Неверный код сотрудника.', 403, 'forbidden')
                if self.headers.get_content_type() != 'application/json':
                    raise SafeError('Нужен application/json.', 415, 'unsupported_media_type')
                payload = parse_json(self.body(8192))
                if isinstance(payload, dict) and payload.get('channel') != channel:
                    raise SafeError('Канал не соответствует авторизации.', 403, 'forbidden')
                result = store.register(owner, channel, payload)
                self.operation_succeeded = True
                self.reply(200, result)
                return
            if self.command == 'POST' and request and request[2]:
                if self.headers.get_content_type() != 'application/json':
                    raise SafeError('Нужен application/json.', 415, 'unsupported_media_type')
                payload = parse_json(self.body(4096))
                if isinstance(payload, dict) and payload.get('channel') != channel:
                    raise SafeError('Канал не соответствует авторизации.', 403, 'forbidden')
                keys = self.headers.get_all('Idempotency-Key', [])
                key = keys[0] if len(keys) == 1 else ''
                result = store.save(request[1], owner, channel, payload, key)
                self.operation_succeeded = True
                self.reply(200, result)
                return
            notes = NOTES_PATH.fullmatch(self.path)
            if notes and notes[1] in store.ids:
                horse_id, note_id = notes.groups()
                if channel != 'web':
                    raise SafeError('Заметки доступны на сайте.', 403, 'forbidden')
                if self.command == 'GET' and note_id is None:
                    self.reply(200, {'notes': store.notes(horse_id, owner)})
                    return
                if (self.command == 'POST' and note_id is None) or (self.command == 'DELETE' and note_id is not None):
                    if self.headers.get_all('Origin') != [self.server.config.public_origin]:
                        raise SafeError('Origin запроса не разрешён.', 403, 'forbidden')
                    self.server.limit_note_write()
                    if self.command == 'DELETE':
                        store.delete_note(horse_id, owner, note_id)
                        self.reply(200, {'deleted': True})
                    else:
                        if self.headers.get_content_type() != 'application/json':
                            raise SafeError('Нужен application/json.', 415, 'unsupported_media_type')
                        payload = parse_json(self.body(4096).decode('utf-8'))
                        keys = self.headers.get_all('Idempotency-Key', [])
                        self.reply(201, store.publish_note(horse_id, owner, payload, keys[0] if len(keys) == 1 else ''))
                    return
            raise SafeError('Ресурс не найден.', 404, 'not_found')
        except SafeError as error:
            self.reply(error.status, {'error': {'code': error.code, 'message': str(error)}})
        except (socket.timeout, TimeoutError):
            self.reply(408, {'error': {'code': 'request_timeout', 'message': 'Время загрузки истекло.'}})
        except sqlite3.Error:
            self.reply(503, {'error': {'code': 'storage_unavailable', 'message': 'Хранилище недоступно. Повторите запрос.'}})
        except (UnicodeError, ValueError, OverflowError):
            self.reply(400, {'error': {'code': 'invalid_input', 'message': 'Некорректный запрос.'}})
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            if ticket:
                self.server.metrics.finish(ticket, self.operation_succeeded)

    do_GET = dispatch
    do_POST = dispatch
    do_DELETE = dispatch


class DemoServer(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 16

    def __init__(self, config):
        self.config = config
        self.metrics = Metrics()
        self.store = Store(config, self.metrics)
        self.slots = threading.BoundedSemaphore(8)
        self.note_writes = deque()
        self.note_lock = threading.Lock()
        super().__init__((config.host, config.port), Handler)

    def limit_note_write(self):
        # Общий бюджет дополняет лимиты reverse proxy и не требует сохранять IP или сессии.
        with self.note_lock:
            now = time.monotonic()
            while self.note_writes and self.note_writes[0] <= now - 60:
                self.note_writes.popleft()
            if len(self.note_writes) >= NOTE_WRITES_PER_MINUTE:
                raise SafeError('Слишком много запросов. Повторите позже.', 429, 'rate_limited')
            self.note_writes.append(now)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(1)
                # Дождаться начала запроса: ранний close до send клиента даёт TCP reset вместо 503.
                request.recv(65536)
                body = b'{"error":{"code":"busy","message":"Server busy"}}'
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: '
                                + str(len(body)).encode() + b'\r\nConnection: close\r\n\r\n' + body)
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        print('backend: обработка запроса прервана', flush=True)


def create_server(config):
    return DemoServer(config)
