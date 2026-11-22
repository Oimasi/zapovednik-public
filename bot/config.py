import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .transport import SafeError

ROOT = Path(__file__).resolve().parent


def backend_url(url):
    try:
        parsed = urlsplit(url)
        if (parsed.username or parsed.password or parsed.query or parsed.fragment or '\\' in url
                or any(ord(c) < 33 for c in url) or not parsed.hostname or not parsed.port and parsed.netloc.endswith(':')):
            raise ValueError
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1')):
            raise ValueError
        if not parsed.path.rstrip('/').endswith('/v1'):
            raise ValueError
        return url.rstrip('/')
    except ValueError:
        raise SafeError('BACKEND_URL: нужен HTTPS URL с /v1 (HTTP допустим только для loopback).') from None


@dataclass
class Config:
    token: str
    allowed_users: set
    mode: str
    url: str
    backend_token: str
    db: Path
    assets: Path
    health_path: Path | None = None
    revision: str = ''

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        token = env.get('TELEGRAM_BOT_TOKEN', '')
        if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
            raise SafeError('Задайте TELEGRAM_BOT_TOKEN в окружении; значение не выводится.')
        users = env.get('TELEGRAM_ALLOWED_USER_IDS', '')
        if not re.fullmatch(r'[1-9][0-9]*(\s*,\s*[1-9][0-9]*)*', users):
            raise SafeError('TELEGRAM_ALLOWED_USER_IDS: обязателен непустой список положительных ID через запятую.')
        allowed = {int(uid.strip()) for uid in users.split(',')}
        if len(allowed) > 1000:
            raise SafeError('Allowlist ограничен 1000 пользователями.')
        mode = env.get('BOT_BACKEND_MODE', 'demo')
        if mode not in ('demo', 'http'):
            raise SafeError('BOT_BACKEND_MODE должен быть demo или http.')
        url, secret = env.get('BACKEND_URL', ''), env.get('BACKEND_TOKEN', '')
        if mode == 'http':
            url = backend_url(url)
            if not secret or any(ord(c) < 33 or ord(c) > 126 for c in secret):
                raise SafeError('В HTTP-режиме обязателен BACKEND_TOKEN без пробелов.')
        return cls(token, allowed, mode, url, secret,
                   Path(env.get('BOT_DB_PATH', str(ROOT / 'data' / 'demo.sqlite'))),
                   Path(env.get('BOT_ASSETS_PATH', str(ROOT / 'data'))),
                   Path(env['BOT_HEALTH_PATH']) if env.get('BOT_HEALTH_PATH') else None,
                   env.get('RELEASE_SHA', ''))
