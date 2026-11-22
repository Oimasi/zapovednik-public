"""Общий API; конфигурация через BACKEND_*, WEB_*, PUBLIC_ORIGIN и MODEL_* (без MODEL_URL — демо)."""

import argparse
import sqlite3
import sys

from .server import Config, create_server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        config = Config.from_env()
        server = create_server(config)
    except (ValueError, OSError, sqlite3.Error):
        print('Не удалось запустить backend: проверьте env, права к БД и loopback-порт.', file=sys.stderr)
        return 1
    mode = 'сервис модели' if config.model_url else 'демо, не ML'
    print(f'API: http://127.0.0.1:{config.port}/v1 ({mode})', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
