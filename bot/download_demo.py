"""Скачать разрешённые демо-фото Commons в bot/data/demo, без web/ и зависимостей."""

import argparse
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .backend import DemoBackend
from .config import ROOT
from .images import validate_image
from .transport import MAX_IMAGE, Network, SafeError, json_object

AGENT = 'Osob-CUshki-demo/1.0 (Wikimedia Commons licensed demo photo downloader)'


def commons_query(filename):
    return 'https://commons.wikimedia.org/w/api.php?' + urlencode({
        'action': 'query', 'format': 'json', 'prop': 'imageinfo', 'iiprop': 'url',
        'iiurlwidth': 1600, 'titles': 'File:' + filename})


def output_path(root, image):
    root = root.resolve()
    target = (root / image).resolve()
    if not image.startswith('demo/photos/') or not target.is_relative_to(root):
        raise SafeError('Недопустимый путь в манифесте.')
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assets', type=Path, default=ROOT / 'data', help='корень ассетов; внутри создаётся demo/photos/')
    args = parser.parse_args(argv)
    catalog = DemoBackend.load_manifest()
    photos = [*catalog['examples'], *(r for i in catalog['individuals'] for r in i['references'])]
    network = Network()
    failures = 0
    for photo in photos:
        target = output_path(args.assets, photo['image'])
        try:
            if target.exists():
                if target.stat().st_size > MAX_IMAGE:
                    raise SafeError('Локальный файл слишком большой; удалите его вручную для повторной загрузки.')
                validate_image(target.read_bytes())
                continue
            metadata = json_object(network.request(commons_query(photo['source']['file']), headers={'User-Agent': AGENT}))
            pages = metadata['query']['pages']
            info = next(iter(pages.values()))['imageinfo'][0]
            url = info.get('thumburl') or info['url']
            parsed = urlsplit(url)
            if parsed.scheme != 'https' or parsed.hostname != 'upload.wikimedia.org' or parsed.username or parsed.password:
                raise SafeError('Commons вернул неразрешённый источник.')
            data = network.request(url, headers={'User-Agent': AGENT}, limit=MAX_IMAGE)
            validate_image(data)
            target.parent.mkdir(parents=True, exist_ok=True)
            # Не перезаписываем уже существующее фото; файл появляется только после проверки целого ответа.
            with target.open('xb') as stream:
                stream.write(data)
            print(photo['id'] + ': загружено')
        except (SafeError, OSError, KeyError, TypeError, StopIteration, ValueError) as error:
            failures += 1
            print(photo['id'] + ': загрузка не завершена; проверьте доступ к Commons или локальный файл.', file=sys.stderr)
            if isinstance(error, SafeError) and error.retry_after:
                time.sleep(error.retry_after)
        time.sleep(1)
    print(f'Фото: {len(photos)}, ошибок: {failures}. Источники и лицензии: bot/demo/manifest.json, команда /credits.')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
