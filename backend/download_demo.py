"""Скачать 22 лицензированных demo-фото Commons; не веса и не ML-данные."""

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .errors import MAX_IMAGE, SafeError
from .images import validate_image
from .server import asset_path, load_manifest, photos

AGENT = 'Cushki-demo/1.0 (Wikimedia Commons licensed demo photo downloader)'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SafeError('Источник вернул redirect; нужна ручная проверка.')


def fetch(url, limit):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in ('commons.wikimedia.org', 'upload.wikimedia.org') or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise SafeError('Источник не разрешён.')
    with build_opener(NoRedirect()).open(Request(url, headers={'User-Agent': AGENT}), timeout=10) as response:
        if response.headers.get('Content-Encoding', 'identity') != 'identity':
            raise SafeError('Неожиданное сжатие ответа.')
        length = response.headers.get('Content-Length')
        if length is not None and int(length) > limit:
            raise SafeError('Ответ слишком большой.')
        deadline, result = time.monotonic() + 60, bytearray()
        while True:
            if time.monotonic() > deadline:
                raise SafeError('Время загрузки истекло.')
            chunk = response.read(min(65536, limit + 1 - len(result)))
            result.extend(chunk)
            if len(result) > limit:
                raise SafeError('Ответ слишком большой.')
            if not chunk:
                break
        if length is not None and len(result) != int(length):
            raise SafeError('Ответ не завершён.')
        return bytes(result)


def download_photo(root, photo):
    target = asset_path(root, photo)
    if target.exists():
        with target.open('rb') as stream:
            validate_image(stream.read(MAX_IMAGE + 1))
        return
    url = 'https://commons.wikimedia.org/w/api.php?' + urlencode({
        'action': 'query', 'format': 'json', 'prop': 'imageinfo', 'iiprop': 'url',
        'iiurlwidth': 1600, 'titles': 'File:' + photo['source']['file']})
    metadata = json.loads(fetch(url, 1024 * 1024))
    info = next(iter(metadata['query']['pages'].values()))['imageinfo'][0]
    image_url = info.get('thumburl') or info['url']
    parsed = urlsplit(image_url)
    if parsed.scheme != 'https' or parsed.hostname != 'upload.wikimedia.org' or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise SafeError('Commons вернул неразрешённый источник.')
    data = fetch(image_url, MAX_IMAGE)
    validate_image(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Публикуем целый проверенный файл атомарно, без перезаписи существующего.
        os.link(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assets', type=Path, default=Path(os.environ.get('BACKEND_ASSETS_PATH', '/var/lib/cushki/assets')),
                        help='корень assets, внутри demo/photos/')
    args = parser.parse_args(argv)
    failures = 0
    for photo in photos(load_manifest()):
        try:
            download_photo(args.assets, photo)
            print(photo['id'] + ': готово')
        except (SafeError, OSError, URLError, ValueError, KeyError, TypeError, StopIteration):
            failures += 1
            print(photo['id'] + ': ошибка; проверьте Commons и локальный файл.', file=sys.stderr)
        time.sleep(1)
    print(f'Фото: 22; ошибок: {failures}. Авторы и лицензии: backend/demo/manifest.json.')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
