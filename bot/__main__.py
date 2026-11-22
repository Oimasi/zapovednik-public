import argparse
import signal
import sqlite3
import sys
import time
from threading import Event

from .app import Bot
from .backend import DemoBackend, HttpBackend
from .config import Config
from .health import Heartbeat
from .transport import SafeError, Telegram


def poll(telegram, bot, sleep=time.sleep, *, heartbeat=None, stop=None):
    stop = stop or Event()
    offset, failures = 0, 0
    while not stop.is_set():
        try:
            updates = telegram.call('getUpdates', {'offset': offset, 'timeout': 25, 'limit': 10,
                                                     'allowed_updates': ['message', 'callback_query']})
            if not isinstance(updates, list):
                raise SafeError('Telegram вернул непонятный список обновлений.')
            if any(not isinstance(update, dict) or type(update.get('update_id')) is not int for update in updates):
                raise SafeError('Telegram вернул непонятное обновление.')
            if stop.is_set():
                break
            if heartbeat:
                heartbeat.write()
            for update in updates:
                if stop.is_set():
                    break
                # Не повторяем автоматически внешние побочные эффекты при сбое отправки ответа.
                offset = max(offset, update['update_id'] + 1)
                bot.handle(update)
            failures = 0
        except SafeError as error:
            failures = min(failures + 1, 6)
            print('Polling или heartbeat не завершён; ожидание перед повтором. Секреты и данные не выводятся.', file=sys.stderr)
            sleep(error.retry_after or min(2 ** failures, 30))


def main(argv=None):
    parser = argparse.ArgumentParser(description='Особь · команда CUshki — Telegram long polling, Python 3.11+.')
    parser.add_argument('--check-config', action='store_true', help='проверить только переменные окружения, без сети и записи файлов')
    args = parser.parse_args(argv)
    backend = None
    handlers = {}
    stop = Event()
    try:
        config = Config.from_env()
        if args.check_config:
            print('Конфигурация корректна. Сеть, токены и разрешения сервисов не проверялись.')
            return 0
        # Сигнал не прерывает активную запись/перечитывание решения посреди транзакции.
        for sig in (signal.SIGTERM, signal.SIGINT):
            handlers[sig] = signal.signal(sig, lambda *_: stop.set())
        backend = DemoBackend(config.db, config.assets) if config.mode == 'demo' else HttpBackend(config.url, config.backend_token)
        telegram = Telegram(config.token)
        me = telegram.call('getMe', {})
        if not isinstance(me, dict) or type(me.get('id')) is not int or me['id'] <= 0:
            raise SafeError('Telegram не подтвердил ID бота.')
        info = telegram.call('getWebhookInfo', {})
        if not isinstance(info, dict) or info.get('url'):
            raise SafeError('Для long polling отключите существующий webhook вручную. Бот не удаляет его автоматически.')
        backend.catalog()
        heartbeat = Heartbeat(config.health_path, config.revision, me['id'], 'demo' if backend.demo else 'http') if config.health_path else None
        print('Особь запущена. ДЕМО, не модель.' if backend.demo else 'Особь запущена: общий HTTP backend; качество не подтверждено.')
        poll(telegram, Bot(telegram, backend, config.allowed_users), sleep=stop.wait, heartbeat=heartbeat, stop=stop)
        return 0
    except KeyboardInterrupt:
        print('Бот остановлен.')
        return 0
    except SafeError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError):
        print('Не удалось открыть конфигурацию, каталог или локальное хранилище. Проверьте пути и права; подробности не выводятся во избежание утечки данных.', file=sys.stderr)
        return 2
    finally:
        if backend:
            backend.close()
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


if __name__ == '__main__':
    sys.exit(main())
