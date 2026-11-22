"""Скачивает демо-фото сайта с Wikimedia Commons по web/public/demo/manifest.json.

Фото не хранятся в Git: в манифесте лежат имена файлов Commons, авторы и
лицензии, а этот скрипт получает уменьшенные копии (1600 px для просмотра,
480 px для превью). Только стандартная библиотека Python 3.9+.

    python3 scripts/fetch_demo_photos.py          # пропускает уже скачанные
    python3 scripts/fetch_demo_photos.py --force  # перекачать всё
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Пути в манифесте отсчитываются от web/public — корня статики Vite.
WEB = Path(__file__).resolve().parent.parent / "web" / "public"
MANIFEST = WEB / "demo" / "manifest.json"
API = "https://commons.wikimedia.org/w/api.php"
# Commons просит описательный User-Agent для автоматических клиентов.
USER_AGENT = "zapovednik-demo/0.1 (hackathon prototype; demo photo fetcher)"
SIZES = {"image": 1600, "thumb": 480}
MAX_BYTES = 8 * 1024 * 1024


def get(url: str, attempts: int = 6) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = response.read(MAX_BYTES + 1)
            break
        except urllib.error.HTTPError as error:
            # Commons ограничивает частоту запросов (429); ждём и повторяем.
            if error.code not in (429, 503) or attempt == attempts - 1:
                raise
            retry_after = error.headers.get("Retry-After", "")
            wait = int(retry_after) if retry_after.isdigit() else 2 ** (attempt + 1)
            print(f"  сервер просит подождать {wait} с…", file=sys.stderr)
            time.sleep(min(wait, 60))
    if len(data) > MAX_BYTES:
        raise ValueError(f"ответ больше {MAX_BYTES} байт: {url}")
    return data


def thumb_url(file_name: str, width: int) -> str:
    query = urllib.parse.urlencode({
        "action": "query", "format": "json", "prop": "imageinfo",
        "iiprop": "url", "iiurlwidth": width, "titles": f"File:{file_name}",
    })
    pages = json.loads(get(f"{API}?{query}"))["query"]["pages"]
    page = next(iter(pages.values()))
    if "imageinfo" not in page:
        raise LookupError(f"файл не найден на Commons: {file_name}")
    return page["imageinfo"][0]["thumburl"]


def photos(manifest: dict):
    for individual in manifest["individuals"]:
        yield from individual["references"]
    yield from manifest["examples"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="перекачать существующие файлы")
    args = parser.parse_args()

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    failures = 0
    for photo in photos(manifest):
        for field, width in SIZES.items():
            target = WEB / photo[field]
            if target.exists() and not args.force:
                continue
            try:
                data = get(thumb_url(photo["source"]["file"], width))
                if not data.startswith(b"\xff\xd8"):
                    raise ValueError("ответ не похож на JPEG")
            except Exception as error:  # продолжаем остальные файлы, итог — в коде выхода
                failures += 1
                print(f"ошибка {photo['id']} ({field}): {error}", file=sys.stderr)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            print(f"{target.relative_to(WEB)}  {len(data) // 1024} КБ")
            time.sleep(1.0)  # бережём API Commons
    if failures:
        print(f"не скачано файлов: {failures}", file=sys.stderr)
        return 1
    print("готово")
    return 0


if __name__ == "__main__":
    sys.exit(main())
