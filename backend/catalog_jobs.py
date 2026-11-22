"""Операции каталога в SQLite и доставка в отдельный worker модели."""

import json
import re
import sqlite3
import uuid
from contextlib import closing

from .errors import SafeError
from .model import ModelFailure, unit_box

SCHEMA = '''
    CREATE TABLE IF NOT EXISTS catalog_jobs (
        seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, owner TEXT NOT NULL,
        request_key TEXT NOT NULL, operation TEXT NOT NULL, individual_id TEXT NOT NULL,
        name TEXT NOT NULL, payload TEXT NOT NULL, publish_photos INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued', phase TEXT NOT NULL DEFAULT 'queued',
        completed INTEGER, total INTEGER, percent INTEGER, error TEXT, model_version TEXT,
        UNIQUE(owner, request_key));
    CREATE UNIQUE INDEX IF NOT EXISTS catalog_jobs_one_pending ON catalog_jobs((1))
        WHERE state NOT IN ('completed', 'failed');
    CREATE TABLE IF NOT EXISTS catalog_job_photos (
        job_id TEXT NOT NULL REFERENCES catalog_jobs(id), position INTEGER NOT NULL,
        request_id TEXT NOT NULL REFERENCES requests(id), digest TEXT NOT NULL,
        PRIMARY KEY (job_id, position));
    CREATE INDEX IF NOT EXISTS catalog_job_photos_digest ON catalog_job_photos(digest);
'''
MAX_BATCH = 100 * 1024 * 1024
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}')
FAILURE = 'Не удалось применить обновление. Распознавание продолжает работать на прежней версии.'
ERROR = {
    'bad_photo': 'Не удалось обработать выбранные фото. Проверьте снимки и рамки. ',
    'duplicate_photo': 'Такой снимок уже использован. ',
    'individual_exists': 'Выбранная лошадь уже есть в модели. ',
    'too_few_classes': 'Слишком мало особей для обновления модели. ',
    'quality_gate_failed': 'Проверка качества новой версии не прошла. ',
    'invalid_input': 'Модель не приняла данные задания. Проверьте снимки и выбранные цели. ',
    'incompatible_artifact': 'Версия обновления несовместима с рабочей моделью. ',
    'worker_incompatible': 'Обновление каталога не настроено на сервере. ',
}


def reference(photo_id):
    path = f'/v1/media/{photo_id}.jpg'
    return {'id': photo_id, 'image': path, 'thumb': path, 'view': 'Добавлено сотрудником', 'side': 'unknown',
            'source': {'file': None, 'page': None, 'author': None, 'licenseUrl': None,
                       'license': 'Опубликовано сотрудником с разрешения правообладателя'}}


class CatalogJobs:
    def __init__(self, store):
        self.store = store
        self.connect = store.connect

    def view(self, db, *, pending=False):
        """Единый SQLite snapshot для каталога, media и прав на старые ID."""
        all_individuals = {i['id']: i for i in self.store.catalog['individuals']}
        media = self.store.registered_media.copy()
        excluded, staged = set(), set()
        for job_id, operation, iid, name, state, publish in db.execute('''
                SELECT id, operation, individual_id, name, state, publish_photos FROM catalog_jobs
                WHERE operation='exclude' OR (operation IN ('create','append','restore') AND state='completed')
                    OR (operation='create' AND state!='failed' AND ?) ORDER BY seq''', (pending,)):
            if operation == 'exclude':
                excluded.add(iid)
                continue
            if operation == 'restore':
                excluded.discard(iid)
                continue
            if state != 'completed':
                staged.add(iid)
                continue
            if operation == 'create':
                all_individuals[iid] = {'id': iid, 'code': iid, 'name': name, 'sex': None, 'born': None, 'references': []}
            if publish:
                refs = list(all_individuals[iid]['references'])
                for position, rid in db.execute('SELECT position, request_id FROM catalog_job_photos WHERE job_id=? ORDER BY position',
                                                (job_id,)):
                    pid = f'upload-{job_id}-{position + 1}'
                    media[pid] = rid
                    refs.append(reference(pid))
                all_individuals[iid] = {**all_individuals[iid], 'references': refs}
        return all_individuals, excluded, media, staged

    def status(self):
        with closing(self.connect()) as db:
            row = db.execute('SELECT state, phase, completed, total, percent, error, seq FROM catalog_jobs ORDER BY seq DESC LIMIT 1').fetchone()
        return dict(zip(('state', 'phase', 'completed', 'total', 'percent', 'error', 'revision'),
                        row or ('idle', None, None, None, None, None, 0)))

    def enqueue(self, operation, iid, owner, payload, key):
        if not self.store.model:
            raise SafeError('Изменение каталога доступно только с моделью.', 503, 'model_unavailable')
        if not UUID.fullmatch(key.lower()):
            raise SafeError('Idempotency-Key должен быть UUID.')
        if iid and len(iid) > 64:
            raise SafeError('ID этой особи несовместим с настройками модели.', 409, 'invalid_individual')
        keys = {'channel'}
        if operation in ('create', 'append'):
            keys |= {'requestIds', 'publishPhotos'}
        if operation in ('create', 'exclude', 'restore'):
            keys.add('name')
        if not isinstance(payload, dict) or set(payload) != keys:
            raise SafeError('Проверьте данные операции и выбор публикации фото.')
        canonical = json.dumps([operation, iid, payload], ensure_ascii=False, sort_keys=True)
        name = payload.get('name', '')
        if not isinstance(name, str) or (operation in ('create', 'exclude', 'restore') and
                (not 1 <= len(name.strip()) <= (60 if operation == 'create' else 4096) or any(ord(c) < 32 for c in name))):
            raise SafeError('Укажите кличку лошади.')
        name = name.strip()
        publish = payload.get('publishPhotos', False)
        ids = payload.get('requestIds', [])
        if operation in ('create', 'append'):
            minimum = 3 if operation == 'create' else 1
            if (type(publish) is not bool or not isinstance(ids, list) or not minimum <= len(ids) <= 10
                    or any(not isinstance(rid, str) or not UUID.fullmatch(rid) for rid in ids) or len(set(ids)) != len(ids)):
                raise SafeError(f'Нужно от {minimum} до 10 разных фото с выбранной целью.')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT id, payload FROM catalog_jobs WHERE owner=? AND request_key=?', (owner, key.lower())).fetchone()
            if previous:
                if previous[1] != canonical:
                    raise SafeError('Ключ уже использован для другой операции.', 409, 'conflict')
                return {'jobId': previous[0]}
            last = db.execute('SELECT id, owner, operation, individual_id, name, publish_photos, state FROM catalog_jobs ORDER BY seq DESC LIMIT 1').fetchone()
            if last and last[-1] not in ('completed', 'failed'):
                raise SafeError('Уже выполняется обновление. Дождитесь результата.', 409, 'catalog_busy')
            known, excluded, _, _ = self.view(db)
            old_exclude = False
            if operation == 'retry':
                if not last or last[1] != owner or last[-1] != 'failed':
                    raise SafeError('Для этой сессии нет операции для повтора.', 404, 'not_found')
                old_id, _, operation, iid, name, publish, _ = last
                samples = list(db.execute('SELECT request_id, digest FROM catalog_job_photos WHERE job_id=? ORDER BY position', (old_id,)))
                old_exclude = operation == 'exclude'
            else:
                samples = self.samples(db, owner, ids)
            if operation == 'create':
                if any(entry['name'].strip().casefold() == name.casefold() for entry in known.values()):
                    raise SafeError('Такая кличка уже есть в каталоге, в том числе в архиве.', 409, 'name_conflict')
                iid = iid or 'new-' + uuid.uuid4().hex
            elif operation != 'retrain':
                entry = known.get(iid)
                if not entry or ((operation == 'restore') != (iid in excluded) and not old_exclude):
                    raise SafeError('Особи нет в выбранном разделе каталога.', 404, 'not_found')
                if operation in ('exclude', 'restore') and name != entry['name']:
                    raise SafeError('Введите точную кличку лошади.', 409, 'name_mismatch')
                name = entry['name']
                if operation == 'append' and publish and len(entry['references']) + len(samples) > 100:
                    raise SafeError('В каталоге не может быть больше 100 публичных фото особи.', 409, 'reference_limit')
            job_id = uuid.uuid4().hex
            self.store.check_storage(len(canonical.encode()) + 4096)
            db.execute('''INSERT INTO catalog_jobs(id,owner,request_key,operation,individual_id,name,payload,publish_photos)
                          VALUES (?,?,?,?,?,?,?,?)''', (job_id, owner, key.lower(), operation, iid, name, canonical, publish))
            db.executemany('INSERT INTO catalog_job_photos VALUES (?,?,?,?)',
                           [(job_id, n, rid, digest) for n, (rid, digest) in enumerate(samples)])
        return {'jobId': job_id}

    def samples(self, db, owner, ids):
        samples, seen, size = [], set(), 0
        for rid in ids:
            row = db.execute('SELECT box, metadata, length(original) FROM requests WHERE id=? AND owner=?', (rid, owner)).fetchone()
            if row is None:
                raise SafeError('Фото недоступно в этой сессии.', 404, 'not_found')
            box, metadata, length = row
            meta = json.loads(metadata)
            if meta.get('exampleId') is not None or meta.get('method') != 'model' or not meta.get('sha256'):
                raise SafeError('Нужны свои снимки с выбранной целью, не проверочные примеры.')
            unit_box(json.loads(box))
            digest = meta['sha256']
            if digest in seen or db.execute('''SELECT 1 FROM catalog_job_photos p JOIN catalog_jobs j ON p.job_id=j.id
                                      WHERE p.digest=? AND j.state!='failed' LIMIT 1''', (digest,)).fetchone():
                raise SafeError('Этот снимок уже добавляли. Выберите другое фото.', 409, 'duplicate_photo')
            seen.add(digest)
            size += length
            if size > MAX_BATCH:
                raise SafeError('Суммарный размер фото больше 100 МиБ.', 413, 'payload_too_large')
            samples.append((rid, digest))
        return samples

    def tick(self):
        with closing(self.connect()) as db:
            row = db.execute('''SELECT id, operation, individual_id, name FROM catalog_jobs
                             WHERE state NOT IN ('completed','failed')''').fetchone()
        if not row:
            return
        job, operation, iid, name = row
        model = self.store.model
        try:
            status = model.catalog_job(job)
            if status is None:
                with closing(self.connect()) as db:
                    photos = db.execute('''SELECT original, box, metadata FROM catalog_job_photos p JOIN requests r
                                         ON p.request_id=r.id WHERE p.job_id=? ORDER BY p.position''', (job,)).fetchall()
                status = model.submit_catalog_job(job, operation, iid, name, photos)
            self.record(job, status)
            if status['phase'] == 'ready':
                self.record(job, model.activate_catalog_job(job))
        except ModelFailure:
            # Ответ мог потеряться после активации: опрашиваем тот же ID, а не запускаем новый fit.
            with closing(self.connect()) as db, db:
                db.execute("UPDATE catalog_jobs SET phase='unreachable' WHERE id=? AND state NOT IN ('completed','failed')", (job,))
            return

    def record(self, job, status):
        error = ERROR.get(status.get('errorCode'), '') + FAILURE if status['state'] == 'failed' else None
        with closing(self.connect()) as db, db:
            db.execute('''UPDATE catalog_jobs SET state=?, phase=?, completed=?, total=?, percent=?, error=?, model_version=?
                          WHERE id=? AND state NOT IN ('completed','failed')''',
                       (status['state'], status['phase'], status['completed'], status['total'], status['percent'],
                        error, status.get('modelVersion'), job))

    def run(self, stop):
        while not stop.is_set():
            try:
                self.tick()
            except sqlite3.Error:
                # Durable intent не потерян: повтор после восстановления файловой системы/БД.
                print('backend: не удалось обновить статус операции каталога', flush=True)
            stop.wait(1)
