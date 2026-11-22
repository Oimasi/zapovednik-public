"""Ограниченный HTTP transport. Исключения никогда не содержат URL/токены."""

import json
import http.client
import re
import time
import uuid
import urllib.error
import urllib.request

MAX_IMAGE = 20 * 1024 * 1024
MAX_JSON = 2 * 1024 * 1024
MODEL_UNAVAILABLE = 'Распознавание временно недоступно, попробуйте позже.'


class SafeError(Exception):
    def __init__(self, message, retry_after=0, status=0):
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Даже same-origin redirect может сменить путь авторизованного запроса.
        return None


def json_object(data):
    try:
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise SafeError('Сервис вернул непонятный ответ. Попробуйте позже.') from None


def multipart(fields, file=None):
    boundary = 'osob-' + uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            raise ValueError('invalid multipart field')
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + value.encode() + b'\r\n')
    if file:
        field, filename, mime, data = file
        if not re.fullmatch(r'[a-z]+', field) or not re.fullmatch(r'[a-z]+\.[a-z]+', filename):
            raise ValueError('unsafe filename')
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
                      f'Content-Type: {mime}\r\n\r\n').encode() + data + b'\r\n')
    parts.append(f'--{boundary}--\r\n'.encode())
    return b''.join(parts), f'multipart/form-data; boundary={boundary}'


class Network:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, url, *, method='GET', headers=None, data=None, limit=MAX_JSON, timeout=35):
        try:
            request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
            with self.opener.open(request, timeout=timeout) as response:
                size = response.headers.get('Content-Length')
                if size is not None and (not size.isdigit() or int(size) > limit):
                    raise SafeError('Файл или ответ сервиса слишком большой.')
                result = response.read(limit + 1)
                if len(result) > limit:
                    raise SafeError('Файл или ответ сервиса слишком большой.')
                return result
        except urllib.error.HTTPError as error:
            wait, code = 0, ''
            if error.code == 503:
                # Текст сервера не показываем: важен только машинный код ошибки.
                try:
                    code = json_object(error.read(65536)).get('error', {}).get('code', '')
                except (SafeError, OSError, AttributeError, http.client.HTTPException):
                    pass
            if error.code == 429:
                try:
                    body = json_object(error.read(65536))
                    wait = body.get('parameters', {}).get('retry_after', 0)
                    if type(wait) is not int or not 0 < wait <= 86400:
                        wait = 5
                except (SafeError, OSError, AttributeError, http.client.HTTPException):
                    wait = 5
            error.close()
            messages = {
                400: 'Сервис отклонил данные. Проверьте фото и выбранную цель.',
                401: 'Нет доступа к сервису. Попросите организатора проверить настройки.',
                403: 'Нет доступа к этому действию. Попросите организатора проверить настройки.',
                413: 'Фото слишком большое для сервиса. Пришлите меньший файл.',
            }
            message = MODEL_UNAVAILABLE if code == 'model_unavailable' else messages.get(
                error.code, 'Сервис временно недоступен. Повторите действие позже.')
            raise SafeError(message, wait, error.code) from None
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            raise SafeError('Не удалось связаться с сервисом. Повторите действие позже.') from None


class Telegram:
    def __init__(self, token, network=None, sleep=time.sleep):
        self._base = 'https://api.telegram.org/bot' + token + '/'
        self._files = 'https://api.telegram.org/file/bot' + token + '/'
        self.network = network or Network()
        self.sleep = sleep
        self.last_send = 0.0

    def call(self, method, fields, file=None):
        if method.startswith('send'):
            # Один последовательный worker: ограничение не требует map чатов.
            self.sleep(max(0, 1.1 - (time.monotonic() - self.last_send)))
            self.last_send = time.monotonic()
        headers = {}
        if file:
            data, headers['Content-Type'] = multipart(fields, file)
        else:
            data = json.dumps(fields).encode()
            headers['Content-Type'] = 'application/json'
        reply = json_object(self.network.request(self._base + method, method='POST', headers=headers, data=data, timeout=35))
        if reply.get('ok') is not True:
            wait = reply.get('parameters', {}).get('retry_after', 0)
            wait = wait if type(wait) is int and 0 < wait <= 86400 else 0
            raise SafeError('Telegram не принял действие. Попробуйте позже.', wait, reply.get('error_code', 0))
        return reply.get('result')

    def download(self, file_id, size):
        if type(size) is not int or not 0 < size <= MAX_IMAGE:
            raise SafeError('Пришлите JPEG, PNG или WebP не больше 20 МиБ.')
        info = self.call('getFile', {'file_id': file_id})
        if not isinstance(info, dict) or type(info.get('file_size')) is not int or not 0 < info['file_size'] <= MAX_IMAGE:
            raise SafeError('Не удалось проверить размер файла. Пришлите его ещё раз.')
        path = info.get('file_path', '')
        if not isinstance(path, str) or not re.fullmatch(r'[A-Za-z0-9_/-]+\.[A-Za-z0-9]+', path) or any(p in ('', '.', '..') for p in path.split('/')):
            raise SafeError('Telegram вернул неподдерживаемый файл.')
        return self.network.request(self._files + path, limit=MAX_IMAGE)
