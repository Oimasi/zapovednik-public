"""Последовательный диалог: detect → выбор лошади → identify → эталоны → отдельное решение."""

import secrets
import time
import uuid
from dataclasses import dataclass, field
from html import escape

from .backend import WHOLE, check_decision, check_recognition, iou
from .images import upload_file, validate_image
from .transport import MAX_IMAGE, SafeError

TTL = 30 * 60
MAX_SESSIONS = 32
MAX_UPLOAD_MEMORY = 64 * 1024 * 1024
MAX_CHOICES = 10
SIDE_TEXT = {'left': 'левый бок', 'right': 'правый бок'}


@dataclass
class Session:
    touched: float = field(default_factory=time.monotonic)
    stage: str = 'start'
    actions: dict = field(default_factory=dict)
    upload: bytes | None = None
    instances: list = field(default_factory=list)
    pending: tuple | None = None
    result_message: int | None = None
    result_media: bool = False
    target: str = ''
    candidates: dict = field(default_factory=dict)


def percent(confidence):
    return f'{int(confidence * 100 + 0.5)} %'


def side_text(side):
    return 'Ракурс: ' + SIDE_TEXT[side] if side in SIDE_TEXT else 'Ракурс не определён'


def place(box):
    center = box['x'] + box['w'] / 2
    return 'слева' if center < 1 / 3 else 'справа' if center > 2 / 3 else 'в центре'


def left_to_right(instances):
    return sorted(instances, key=lambda i: i['box']['x'] + i['box']['w'] / 2)


def instance_description(instances, chosen):
    if len(instances) == 1:
        return 'Цель: единственная лошадь на фото.'
    return f'Цель: лошадь № {instances.index(chosen) + 1} из {len(instances)} слева направо ({place(chosen["box"])}).'


def card_line(individual):
    """Одна строка о первом кандидате из карточки заповедника: только известные поля."""
    card = individual.get('card') or {}
    parts = [card['sex']] if card.get('sex') else []
    year = (card.get('birthDate') or '')[:4]
    if year.isdigit() and len(year) == 4:
        parts.append(year + ' г. р.')
    parents = [card.get('sire'), card.get('dam')]
    if any(parents):
        parts.append('отец × мать: ' + ' × '.join(p or '?' for p in parents))
    return escape(individual['name'] + ': ' + ', '.join(parts)) if parts else ''


def matching_reference(references, side):
    # Сверяем с эталоном того же бока, затем с эталоном без определённого бока, иначе с любым.
    for wanted in ((side, 'unknown') if side in SIDE_TEXT else ('unknown',)):
        for index, ref in enumerate(references):
            if ref['side'] == wanted:
                return index
    return 0


def target_description(example):
    box = example['detections'][example['target']]
    # Пространственное описание опирается только на заданную рамку, не на «детекцию».
    others = sorted(example['detections'], key=lambda b: b['x'] + b['w'] / 2)
    ordinal = others.index(box) + 1
    if len(others) == 1:
        return 'Цель: единственная лошадь на фото.'
    return f'Цель: лошадь № {ordinal} слева направо, по центру заданной области.'


class Bot:
    def __init__(self, telegram, backend, allowed_users):
        self.telegram = telegram
        self.backend = backend
        self.allowed_users = frozenset(allowed_users)
        if not self.allowed_users:
            raise SafeError('Нужен непустой allowlist.')
        self.sessions = {}

    def cleanup(self):
        now = time.monotonic()
        for uid in list(self.sessions):
            if now - self.sessions[uid].touched > TTL:
                del self.sessions[uid]

    def new_session(self, uid):
        self.sessions.pop(uid, None)
        if len(self.sessions) >= MAX_SESSIONS:
            del self.sessions[min(self.sessions, key=lambda u: self.sessions[u].touched)]
        self.sessions[uid] = Session()
        return self.sessions[uid]

    def button(self, session, label, action, *args):
        value = (action, *args)
        existing = next((token for token, stored in session.actions.items() if stored == value), None)
        token = existing or secrets.token_urlsafe(18)
        if len(session.actions) >= 256 and existing is None:
            raise SafeError('Слишком много действий. Начните заново: /start.')
        session.actions[token] = value
        return [{'text': label, 'callback_data': token}]

    def say(self, uid, text, rows=None):
        fields = {'chat_id': uid, 'text': text, 'parse_mode': 'HTML', 'link_preview_options': {'is_disabled': True}}
        if rows:
            fields['reply_markup'] = {'inline_keyboard': rows}
        return self.telegram.call('sendMessage', fields)

    def photo(self, uid, data, caption, rows=None, message_id=None):
        # Telegram sendPhoto ограничен 10 MB и геометрией; оригинал всегда можно показать документом.
        mime = validate_image(data)
        from .images import jpeg_size, png_size, webp_size
        size = {'image/jpeg': jpeg_size, 'image/png': png_size, 'image/webp': webp_size}[mime](data)
        is_photo = mime != 'image/webp' and len(data) < 10 * 1024 * 1024 and sum(size) <= 10000 and max(size) / min(size) <= 20
        method, field_name = ('sendPhoto', 'photo') if is_photo else ('sendDocument', 'document')
        fields = {'chat_id': uid, 'caption': caption, 'parse_mode': 'HTML'}
        if rows:
            fields['reply_markup'] = {'inline_keyboard': rows}
        if message_id is not None:
            method = 'editMessageMedia'
            fields.pop('caption')
            fields.pop('parse_mode')
            fields.update(message_id=message_id, media={'type': field_name, 'media': 'attach://' + field_name,
                                                       'caption': caption, 'parse_mode': 'HTML'})
        return self.telegram.call(method, fields, upload_file(data, field_name))

    def result_text(self, uid, session, text, rows):
        if session.result_message is None:
            session.result_message = self.say(uid, text, rows)['message_id']
            return
        field_name = 'caption' if session.result_media else 'text'
        method = 'editMessageCaption' if session.result_media else 'editMessageText'
        self.telegram.call(method, {'chat_id': uid, 'message_id': session.result_message, field_name: text,
                                   'parse_mode': 'HTML', 'reply_markup': {'inline_keyboard': rows}})

    def authorized(self, sender, chat, message):
        return (isinstance(sender, dict) and type(sender.get('id')) is int and sender['id'] in self.allowed_users
                and sender.get('is_bot') is False and isinstance(chat, dict) and chat.get('type') == 'private'
                and type(chat.get('id')) is int and chat['id'] == sender['id']
                and not message.get('sender_chat') and not message.get('business_connection_id'))

    def handle(self, update):
        self.cleanup()
        query = update.get('callback_query')
        if query:
            message = query.get('message', {})
            sender = query.get('from', {})
        else:
            message = update.get('message', {})
            sender = message.get('from', {})
        if not self.authorized(sender, message.get('chat', {}), message):
            return
        uid = sender['id']
        session = self.sessions.get(uid)
        if session:
            session.touched = time.monotonic()
        previous_actions = dict(session.actions) if session else {}
        previous_stage = session.stage if session else None
        try:
            if query:
                data = query.get('data')
                action = session.actions.get(data) if session and isinstance(data, str) and len(data.encode()) <= 64 else None
                self.telegram.call('answerCallbackQuery', {'callback_query_id': query['id'],
                                                          'text': '' if action else 'Кнопка устарела. Начните с /start.'})
                if action:
                    self.action(uid, session, *action)
                return
            command = message.get('text', '').split(maxsplit=1)[0] if message.get('text') else ''
            if command in ('/start', '/cancel', '/отмена'):
                self.start(uid)
            elif command == '/credits':
                self.credits(uid)
            elif 'photo' in message or 'document' in message:
                self.receive(uid, message)
            else:
                self.say(uid, 'Пришлите фото лошади. /start — выбрать пример или начать заново.')
        except SafeError as error:
            session = self.sessions.get(uid)
            rows = None
            if session and session.pending:
                rows = [self.button(session, 'Повторить сохранение', 'save_retry')]
            elif session and session.stage == 'results' and session.result_message is not None:
                # Не заменяем неудачное редактирование новым фото; прежние кнопки остаются рабочими.
                session.actions = previous_actions
                if previous_stage == 'saved':
                    session.stage = previous_stage
            elif session and session.stage == 'results':
                rows = [self.button(session, 'Показать результат', 'results')]
            elif session and session.stage == 'saved':
                rows = [self.button(session, 'Другое фото', 'next'), self.button(session, 'Изменить решение', 'edit')]
            elif session and session.stage == 'target':
                rows = [self.button(session, 'Одна лошадь / кадр обрезан — Найти похожих', 'identify_upload')]
            self.say(uid, escape(str(error)), rows)

    def start(self, uid):
        session = self.new_session(uid)
        catalog = self.backend.catalog()
        mode = 'Демо' if self.backend.demo else 'Режим не подтверждён'
        rows = [self.button(session, example['title'], 'example', example) for example in catalog['examples'][:4]]
        self.say(uid, '<b>Особь</b> · команда CUshki\n' + mode + '\n\n'
                 'Выберите пример или пришлите фото лошади. Если их несколько — бот предложит выбрать нужную.\n'
                 'JPEG, PNG или WebP до 20 МиБ; оригинал можно отправить файлом. '
                 'Только фото, разрешённые для передачи в Telegram.', rows)

    def receive(self, uid, message):
        old = self.sessions.get(uid)
        if old and old.pending:
            raise SafeError('Сохранение пока не подтверждено. Повторите сохранение или /cancel, чтобы начать заново.')
        document = message.get('document')
        sizes = message.get('photo', [])
        item = document or (sizes[-1] if isinstance(sizes, list) and sizes else {})
        size = item.get('file_size')
        if type(size) is not int or not 0 < size <= MAX_IMAGE or not isinstance(item.get('file_id'), str):
            raise SafeError('Пришлите JPEG, PNG или WebP не больше 20 МиБ. Не удалось принять этот файл.')
        data = self.telegram.download(item['file_id'], size)
        validate_image(data)
        session = self.new_session(uid)
        while sum(len(s.upload or b'') for s in self.sessions.values()) + len(data) > MAX_UPLOAD_MEMORY:
            oldest = min((u for u in self.sessions if u != uid and self.sessions[u].upload), key=lambda u: self.sessions[u].touched)
            del self.sessions[oldest]
        session.upload, session.stage = data, 'target'
        instances = self.backend.detect(file=data)['instances']
        if len(instances) == 1:
            self.identify_instance(uid, session, instances[0], instances)
        elif instances:
            # Рисовать рамки без декодера изображений нельзя: выбор — кнопками по положению в кадре.
            shown = left_to_right(sorted(instances, key=lambda i: -i['score'])[:MAX_CHOICES])
            session.instances, session.stage = shown, 'choose'
            rows = [self.button(session, f'Лошадь {n + 1} — {place(i["box"])}', 'instance', n) for n, i in enumerate(shown)]
            self.say(uid, f'<b>Лошадей на фото: {len(instances)}</b>\nВыберите нужную — номера слева направо. '
                     'Или пришлите обрезку нужной лошади.', rows)
        else:
            rows = [self.button(session, 'Одна лошадь / кадр обрезан — Найти похожих', 'identify_upload')]
            self.say(uid, '<b>Лошадь не найдена автоматически</b>\nПришлите обрезку нужной лошади. '
                        'Если лошадь одна или кадр уже обрезан, подтвердите ниже. Будет использован весь этот кадр.', rows)

    def action(self, uid, session, action, *args):
        if action == 'next':
            self.start(uid)
        elif action == 'example' and session.stage == 'start':
            self.identify_example(uid, session, args[0])
        elif action == 'instance' and session.stage == 'choose' and session.upload:
            self.identify_instance(uid, session, session.instances[args[0]], session.instances)
        elif action == 'identify_upload' and session.stage == 'target' and session.upload:
            self.recognized(uid, session, self.backend.identify(uid, file=session.upload, box=WHOLE),
                            'Цель: весь ваш кадр — одна лошадь или обрезка.')
        elif action == 'save_retry' and session.pending:
            self.persist(uid, session)
        elif action == 'edit' and session.stage == 'saved':
            session.pending = None
            self.results(uid, session)
        elif session.stage == 'results' and not session.pending:
            if action == 'catalog':
                self.catalog_page(uid, session, args[0])
            elif action == 'reference':
                self.detail(uid, session, args[0], args[1])
            elif action == 'results':
                self.results(uid, session)
            elif action == 'decision':
                kind, individual_id = args
                known = {'individuals': [*self.backend.catalog()['individuals'], *session.candidates.values()]}
                check_decision(kind, individual_id, session.recognition, known)
                session.pending = (kind, individual_id, str(uuid.uuid4()))
                session.actions.clear()
                self.persist(uid, session)

    def identify_example(self, uid, session, example):
        # Пример проходит тот же detect/identify; лошадь выбирается по совпадению с целью каталога (IoU ≥ 0.5).
        goal = example['detections'][example['target']]
        instances = left_to_right(self.backend.detect(example_id=example['id'])['instances'])
        best = max(instances, key=lambda i: iou(i['box'], goal), default=None)
        if best and iou(best['box'], goal) >= 0.5:
            result = self.backend.identify(uid, example_id=example['id'], instance_id=best['instanceId'])
            target = instance_description(instances, best)
        else:
            result = self.backend.identify(uid, example_id=example['id'], box=goal)
            target = target_description(example)
        self.recognized(uid, session, result, target, example)

    def identify_instance(self, uid, session, instance, instances):
        result = self.backend.identify(uid, file=session.upload, instance_id=instance['instanceId'])
        self.recognized(uid, session, result, instance_description(instances, instance))

    def recognized(self, uid, session, result, target, example=None):
        session.target = target
        catalog = self.backend.catalog()
        recognition = check_recognition(result, catalog)
        ids = {c['individualId'] for c in recognition['candidates']}
        session.candidates = {i['id']: {**i, 'references': []} for i in catalog['individuals'] if i['id'] in ids}
        if example:
            self.photo(uid, self.backend.image(example['image']),
                       f'<b>{escape(example["title"])}</b>\n{session.target}' + ('\nДемо' if self.backend.demo else ''))
        session.recognition = recognition
        session.upload, session.instances = None, []
        session.stage = 'results'
        session.actions.clear()
        self.results(uid, session)

    def individual(self, session, individual_id):
        individual = next((i for i in self.backend.catalog()['individuals'] if i['id'] == individual_id),
                          session.candidates.get(individual_id))
        if individual is None:
            raise SafeError('Этой особи больше нет в каталоге. Выберите другой ID.')
        return individual

    def candidate_ids(self, session):
        return [c['individualId'] for c in session.recognition['candidates']]

    def summary(self, session):
        recognition = session.recognition
        lines = [session.target, side_text(recognition['side'])]
        lines += [f'{n + 1}. {escape(session.candidates[c["individualId"]]["name"])} — {percent(c["confidence"])}'
                  for n, c in enumerate(recognition['candidates'])]
        if recognition['candidates']:
            line = card_line(session.candidates[recognition['candidates'][0]['individualId']])
            if line:
                lines.append(line)
        if recognition['isNewSuspected']:
            lines.append('Возможно, особи нет в каталоге.')
        return '\n'.join(lines) + ('\nДемо' if self.backend.demo else '')

    def decision_button(self, session, individual):
        ids = self.candidate_ids(session)
        kind = 'confirm' if ids and individual['id'] == ids[0] else 'correct'
        label = ('Подтвердить ' if kind == 'confirm' else 'Исправить на ') + individual['name']
        return self.button(session, label, 'decision', kind, individual['id'])

    def card(self, uid, session, individual_id, angle=None):
        individual = self.individual(session, individual_id)
        references = individual['references']
        if angle is None or angle >= len(references):
            angle = matching_reference(references, session.recognition['side'])
        ref = references[angle] if references else None
        data = None
        if ref:
            try:
                data = self.backend.image(ref['image'])
            except SafeError as error:
                if error.status != 404:
                    raise
                # Фото исчезло из публичного каталога после построения карточки.
                self.backend.catalog(refresh=True)
                self.individual(session, individual_id)
        rows = [self.decision_button(session, individual)]
        ids = self.candidate_ids(session)
        if individual_id in ids:
            index = ids.index(individual_id)
            navigation = []
            if index:
                navigation += self.button(session, '←', 'reference', ids[index - 1], None)
            if index + 1 < len(ids):
                navigation += self.button(session, '→', 'reference', ids[index + 1], None)
            if navigation:
                rows.append(navigation)
        elif ids:
            rows.append(self.button(session, 'К похожим', 'results'))
        if data is not None and len(references) > 1:
            rows.append(self.button(session, 'Другой ракурс', 'reference', individual_id, (angle + 1) % len(references)))
        view = 'Нет публичного эталона.'
        if data is not None:
            view = 'Эталон · ' + escape(ref['view']) + (', ' + SIDE_TEXT[ref['side']] if ref['side'] in SIDE_TEXT else '')
        caption = (f'<b>{escape(individual["name"])}</b> · ID {escape(individual["code"])}\n'
                   f'{view}\n{self.summary(session)}')
        rows += self.result_buttons(session)
        if data is not None:
            result = self.photo(uid, data, caption, rows, session.result_message)
            session.result_message, session.result_media = result['message_id'], True
        elif session.result_media:
            # Telegram не умеет превращать медиа в текст. Старые callbacks уже отозваны.
            old = session.result_message
            session.result_message = self.say(uid, caption, rows)['message_id']
            session.result_media = False
            try:
                self.telegram.call('deleteMessage', {'chat_id': uid, 'message_id': old})
            except SafeError:
                pass  # Новая карточка уже показана, старая не принимает решения.
        else:
            self.result_text(uid, session, caption, rows)

    def result_buttons(self, session):
        return [self.button(session, 'Другой ID', 'catalog', 0),
                self.button(session, 'Неизвестная особь', 'decision', 'unknown', None),
                self.button(session, 'Другое фото', 'next')]

    def results(self, uid, session):
        session.stage = 'results'
        session.actions.clear()
        ids = self.candidate_ids(session)
        if ids:
            self.card(uid, session, ids[0])
        else:
            self.result_text(uid, session, 'Не нашлось похожих. Выберите другой ID или «неизвестно».\n'
                             + self.summary(session), self.result_buttons(session))

    def detail(self, uid, session, individual_id, angle):
        session.actions.clear()
        self.card(uid, session, individual_id, angle)

    def catalog_page(self, uid, session, page):
        session.actions.clear()
        individuals = self.backend.catalog(refresh=True)['individuals']
        page = min(page, max(0, (len(individuals) - 1) // 8))
        start = page * 8
        rows = [self.button(session, f'{i["name"]} · ID {i["code"]}', 'reference', i['id'], None) for i in individuals[start:start + 8]]
        if page:
            rows.append(self.button(session, 'Назад', 'catalog', page - 1))
        if start + 8 < len(individuals):
            rows.append(self.button(session, 'Дальше', 'catalog', page + 1))
        rows += [self.button(session, 'К похожим', 'results'), self.button(session, 'Неизвестная особь', 'decision', 'unknown', None),
                 self.button(session, 'Другое фото', 'next')]
        self.telegram.call('editMessageReplyMarkup', {'chat_id': uid, 'message_id': session.result_message,
                                                     'reply_markup': {'inline_keyboard': rows}})

    def persist(self, uid, session):
        kind, individual_id, key = session.pending
        request_id = session.recognition['requestId']
        try:
            result = self.backend.save(request_id, uid, kind, individual_id, key)
            record = self.backend.get_request(request_id, uid)
            fields = ('decisionId', 'requestId', 'type', 'individualId', 'channel', 'savedAt')
            if (result.get('persistent') is not True or record['recognition'] != session.recognition
                    or not any(all(field in d and d[field] == result[field] for field in fields) for d in record['decisions'])):
                raise SafeError('Сохранение пока не подтверждено. Повторите сохранение — дубль не появится.')
        except SafeError:
            session.actions.clear()
            self.button(session, 'Повторить сохранение', 'save_retry')
            raise
        session.stage, session.pending = 'saved', None
        session.actions.clear()
        historical = next((i for i in record.get('historicalIndividuals', []) if i['id'] == individual_id), None)
        chosen = 'Неизвестная особь' if kind == 'unknown' else (historical or self.individual(session, individual_id))['name']
        text = '<b>Сохранено</b> · ' + escape(chosen) + ('\nДемо' if self.backend.demo else '')
        rows = [self.button(session, 'Другое фото', 'next'), self.button(session, 'Изменить решение', 'edit')]
        try:
            self.result_text(uid, session, text, rows)
        except SafeError:
            # Запись уже перечитана: сбой Telegram не повод повторять бизнес-действие.
            self.say(uid, text, rows)

    def credits(self, uid):
        self.say(uid, '<a href="https://github.com/Oimasi/zapovednik-public/blob/bot/bot/ATTRIBUTION.md">'
                 'Авторы и лицензии демонстрационных фотографий</a>')
