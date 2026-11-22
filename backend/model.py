"""Клиент внешнего сервиса модели и строгая проверка его ответов.

Сервис модели не доверенный: любой сбой, таймаут или ответ вне контракта
превращается в 503 model_unavailable, без фиктивного результата.
"""

import http.client
import json
import math
import re
import secrets
import socket
import threading
import time
from urllib.parse import urlsplit

from .errors import SafeError, parse_json

DETECT_TIMEOUT = 20
IDENTIFY_TIMEOUT = 30
REGISTER_TIMEOUT = 120
FEEDBACK_TIMEOUT = 10
HEALTH_TIMEOUT = 2
HEALTH_CACHE = 10
MAX_RESPONSE = 1024 * 1024
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
SIDES = ('left', 'right', 'unknown')
LOOPBACK = ('127.0.0.1', 'localhost', '::1')


class ModelFailure(Exception):
    """outcome — фиксированная метка метрик: timeout, unavailable, invalid."""

    def __init__(self, outcome):
        super().__init__(outcome)
        self.outcome = outcome


def unavailable():
    return SafeError('Сервис распознавания недоступен. Повторите позже.', 503, 'model_unavailable')


def check_model_url(url):
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = -1
    if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.path not in ('', '/')
            or parts.query or parts.fragment or parts.username or parts.password or port == -1
            or any(ord(c) < 33 for c in url)):
        raise ValueError('MODEL_URL должен быть origin вида http://127.0.0.1:18702 без пути.')
    # Фото без TLS допустимы только внутри хоста.
    if parts.scheme == 'http' and parts.hostname not in LOOPBACK:
        raise ValueError('MODEL_URL вне loopback должен использовать HTTPS.')
    return parts


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def unit(value):
    if not number(value) or not 0 <= value <= 1:
        raise ValueError('unit')
    return float(value)


def unit_box(value):
    # Те же границы, что isUnitBox сайта: без нижней границы площади (дальние лошади).
    if (not isinstance(value, dict) or set(value) != {'x', 'y', 'w', 'h'} or not all(number(v) for v in value.values())
            or value['x'] < 0 or value['y'] < 0 or value['w'] <= 0 or value['h'] <= 0
            or value['x'] + value['w'] > 1.0001 or value['y'] + value['h'] > 1.0001):
        raise ValueError('box')
    return {k: float(v) for k, v in value.items()}


def unit_polygon(value):
    if value is None:
        return None
    if not isinstance(value, list) or not 3 <= len(value) <= 1000:
        raise ValueError('polygon')
    result = []
    for point in value:
        if (not isinstance(point, list) or len(point) != 2
                or not all(number(v) and -0.0001 <= v <= 1.0001 for v in point)):
            raise ValueError('polygon')
        result.append([float(point[0]), float(point[1])])
    return result


def version(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError('model_version')
    return value


def check_detection(data, size):
    """Ответ /detect → (imageW, imageH, [{box, polygon, score, modelInstanceId}], model_version)."""
    try:
        if not isinstance(data, dict):
            raise ValueError('object')
        width, height = data['imageW'], data['imageH']
        # Модель может учесть EXIF-поворот, поэтому стороны допускаются в обоих порядках.
        if type(width) is not int or type(height) is not int or (width, height) not in (tuple(size), tuple(size)[::-1]):
            raise ValueError('size')
        raw = data['instances']
        if not isinstance(raw, list) or len(raw) > 100:
            raise ValueError('instances')
        instances, seen = [], set()
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError('instance')
            instance_id = item['instanceId']
            if not isinstance(instance_id, str) or not ID.fullmatch(instance_id) or instance_id in seen:
                raise ValueError('instanceId')
            seen.add(instance_id)
            instances.append({'box': unit_box(item['box']), 'polygon': unit_polygon(item['polygon']),
                              'score': unit(item['score']), 'modelInstanceId': instance_id})
        return width, height, instances, version(data['model_version'])
    except (ValueError, KeyError, TypeError):
        raise ModelFailure('invalid') from None


def check_identification(data, ids):
    """Ответ /identify → (публичная часть Recognition без requestId/createdAt, model_version)."""
    try:
        if not isinstance(data, dict) or data['side'] not in SIDES or type(data['isNewSuspected']) is not bool:
            raise ValueError('fields')
        raw = data['candidates']
        if not isinstance(raw, list) or len(raw) > 3:
            raise ValueError('candidates')
        candidates = []
        for item in raw:
            if not isinstance(item, dict) or set(item) != {'individualId', 'confidence'} or item['individualId'] not in ids:
                raise ValueError('candidate')
            candidates.append({'individualId': item['individualId'], 'confidence': unit(item['confidence'])})
        if len({c['individualId'] for c in candidates}) != len(candidates):
            raise ValueError('duplicate candidate')
        target = data['target']
        if not isinstance(target, dict) or set(target) != {'box', 'polygon'}:
            raise ValueError('target')
        # sorted стабилен: при равной confidence сохраняется порядок сервиса, как на сайте.
        answer = {'side': data['side'], 'candidates': sorted(candidates, key=lambda c: -c['confidence']),
                  'isNewSuspected': data['isNewSuspected'],
                  'target': {'box': unit_box(target['box']), 'polygon': unit_polygon(target['polygon'])}}
        return answer, version(data['model_version'])
    except (ValueError, KeyError, TypeError):
        raise ModelFailure('invalid') from None


def multipart(image, mime, fields):
    boundary = 'cushki-' + secrets.token_hex(16)
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n'
             f'Content-Type: application/json\r\n\r\n'.encode() + value.encode() + b'\r\n' for name, value in fields.items()]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="image"\r\n'
                 f'Content-Type: {mime}\r\n\r\n'.encode() + image + b'\r\n')
    return b''.join(parts) + f'--{boundary}--\r\n'.encode(), 'multipart/form-data; boundary=' + boundary


class ModelClient:
    def __init__(self, url, token, metrics):
        parts = check_model_url(url)
        self.https = parts.scheme == 'https'
        self.host = parts.hostname
        self.port = parts.port or (443 if self.https else 80)
        self.token = token
        self.metrics = metrics
        self.lock = threading.Lock()
        self.health_checked = -math.inf
        self.healthy = False

    def request(self, method, path, timeout, body=None, content_type=None):
        """Один HTTP-запрос с общим дедлайном; redirect не выполняется. Возвращает (status, content_type, bytes)."""
        deadline = time.monotonic() + timeout
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        connection = cls(self.host, self.port, timeout=timeout)
        try:
            connection.connect()
            sock = connection.sock

            def remaining():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                sock.settimeout(left)

            headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json', 'Connection': 'close'}
            if body is not None:
                headers['Content-Type'] = content_type
            remaining()
            connection.request(method, path, body=body, headers=headers)
            remaining()
            response = connection.getresponse()
            length = response.getheader('Content-Length')
            if length is not None and (not length.isdigit() or int(length) > MAX_RESPONSE):
                raise ModelFailure('invalid')
            data = bytearray()
            # После последнего байта http.client сам закрывает сокет: таймаут ставится только на открытый.
            while not response.isclosed():
                remaining()
                chunk = response.read1(65536)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise ModelFailure('invalid')
            return response.status, response.getheader('Content-Type', ''), bytes(data)
        except (socket.timeout, TimeoutError):
            raise ModelFailure('timeout') from None
        except (OSError, http.client.HTTPException):
            raise ModelFailure('unavailable') from None
        finally:
            connection.close()

    def run(self, operation, timeout, image, mime, fields, check):
        """POST /detect|/identify → (проверенный результат, исходный текст ответа, latency в секундах)."""
        started = time.monotonic()
        try:
            body, content_type = multipart(image, mime, fields)
            status, response_type, raw = self.request('POST', '/' + operation, timeout, body, content_type)
            if status != 200:
                raise ModelFailure('unavailable')
            if response_type.split(';')[0].strip().lower() != 'application/json':
                raise ModelFailure('invalid')
            try:
                text = raw.decode('utf-8')
                data = parse_json(text)
            except (UnicodeError, SafeError):
                raise ModelFailure('invalid') from None
            result = check(data)
        except ModelFailure as failure:
            self.metrics.model(operation, failure.outcome, time.monotonic() - started)
            raise unavailable() from None
        latency = time.monotonic() - started
        self.metrics.model(operation, 'success', latency)
        return result, text, latency

    def detect(self, image, mime, size):
        return self.run('detect', DETECT_TIMEOUT, image, mime, {}, lambda data: check_detection(data, size))

    def identify(self, image, mime, box, polygon, ids):
        fields = {'box': json.dumps(box), 'polygon': json.dumps(polygon)}
        return self.run('identify', IDENTIFY_TIMEOUT, image, mime, fields, lambda data: check_identification(data, ids))

    def post(self, operation, timeout, body, content_type):
        """POST произвольного multipart → dict ответа (для /register и /feedback); ошибки модели → ModelFailure."""
        status, response_type, raw = self.request('POST', '/' + operation, timeout, body, content_type)
        if response_type.split(';')[0].strip().lower() != 'application/json':
            raise ModelFailure('invalid')
        try:
            data = parse_json(raw.decode('utf-8'))
        except (UnicodeError, SafeError):
            raise ModelFailure('invalid') from None
        return status, data

    def register(self, name, individual_id, images, boxes):
        """Новая особь по 3–10 фото: images = [(bytes, mime)], boxes = [box]. → (status, ответ модели)."""
        boundary = 'cushki-' + secrets.token_hex(16)
        parts = []
        for key, value in (('name', name), ('individualId', individual_id), ('boxes', json.dumps(boxes))):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
                         + value.encode() + b'\r\n')
        for n, (image, mime) in enumerate(images):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="image_{n}"; filename="image_{n}"\r\n'
                         f'Content-Type: {mime}\r\n\r\n'.encode() + image + b'\r\n')
        body = b''.join(parts) + f'--{boundary}--\r\n'.encode()
        return self.post('register', REGISTER_TIMEOUT, body, 'multipart/form-data; boundary=' + boundary)

    def feedback(self, feature_id, individual_id):
        """Выбор человека → модель (учитывается сразу, без переобучения); пустой individual_id = отмена."""
        boundary = 'cushki-' + secrets.token_hex(16)
        body = b''.join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
                        + v.encode() + b'\r\n' for k, v in (('featureId', feature_id), ('individualId', individual_id or '')))
        body += f'--{boundary}--\r\n'.encode()
        return self.post('feedback', FEEDBACK_TIMEOUT, body, 'multipart/form-data; boundary=' + boundary)

    def available(self):
        """Короткий GET /health с кэшем 10 с; сетевой запрос не держит lock."""
        with self.lock:
            if time.monotonic() - self.health_checked < HEALTH_CACHE:
                return self.healthy
        try:
            healthy = self.request('GET', '/health', HEALTH_TIMEOUT)[0] == 200
        except ModelFailure:
            healthy = False
        with self.lock:
            self.healthy, self.health_checked = healthy, time.monotonic()
        return healthy
