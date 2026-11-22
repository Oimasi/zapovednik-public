"""Проверка контейнера и размеров из bot/images.py; JPEG/WebP не декодируются в пиксели."""

import struct
import zlib

from .errors import MAX_IMAGE, SafeError

MAX_PIXELS = 40_000_000


def dimensions(width, height):
    if min(width, height) < 200 or width * height > MAX_PIXELS or max(width, height) > 20000:
        raise ValueError('dimensions')


def png_size(data):
    pos, chunks, packed = 8, [], bytearray()
    width = height = channels = depth = interlace = 0
    while pos + 12 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], 'big')
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        if pos + length + 12 > len(data) or zlib.crc32(kind + body) != int.from_bytes(data[pos + 8 + length:pos + 12 + length], 'big'):
            raise ValueError('chunk')
        if not chunks and kind != b'IHDR':
            raise ValueError('header')
        chunks.append(kind)
        if kind == b'IHDR':
            if len(chunks) != 1 or length != 13:
                raise ValueError('header')
            width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', body)
            dimensions(width, height)
            channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color, 0)
            if not channels or compression or filtering or interlace not in (0, 1) or depth not in {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}[color]:
                raise ValueError('format')
        elif kind == b'IDAT':
            packed.extend(body)
        elif kind == b'acTL':
            raise ValueError('animated')
        pos += length + 12
        if kind == b'IEND':
            if length or pos != len(data) or not packed:
                raise ValueError('end')
            # Поток проверяется порциями: даже zip-bomb не создаёт огромный bytes.
            decoder, total = zlib.decompressobj(), 0
            pending = bytes(packed)
            limit = height * (1 + (width * channels * depth + 7) // 8) if not interlace else width * height * 8 + height * 8
            while pending:
                raw = decoder.decompress(pending, 65536)
                total += len(raw)
                if total > limit:
                    raise ValueError('expansion')
                pending = decoder.unconsumed_tail
            if not decoder.eof or decoder.unused_data or (not interlace and total != limit):
                raise ValueError('compressed stream')
            return width, height
    raise ValueError('truncated PNG')


def jpeg_size(data):
    # Фотоаппараты (Nikon D610, Coolpix) дописывают после основного снимка превью (MPF) или выравнивание:
    # проверяем основной снимок до его EOI, хвост после него допустим (размер ограничен MAX_IMAGE).
    pos, size, scan = 2, None, False
    while pos < len(data):
        if data[pos] != 255:
            raise ValueError('marker')
        while pos < len(data) and data[pos] == 255:
            pos += 1
        if pos >= len(data):
            break
        marker = data[pos]
        pos += 1
        if marker == 217:
            if size and scan:
                return size
            break
        if 208 <= marker <= 215 or marker == 1:
            continue
        length = int.from_bytes(data[pos:pos + 2], 'big')
        if length < 2 or pos + length > len(data):
            raise ValueError('segment')
        if marker in (192, 193, 194):
            body = data[pos + 2:pos + length]
            if len(body) < 9 or body[0] != 8 or body[5] not in (1, 3, 4) or len(body) != 6 + body[5] * 3:
                raise ValueError('frame')
            height, width = struct.unpack('>HH', body[1:5])
            dimensions(width, height)
            size = (width, height)
        pos += length
        if marker == 218:
            start = pos
            while pos + 1 < len(data):
                if data[pos] == 255 and data[pos + 1] != 0 and not 208 <= data[pos + 1] <= 215:
                    break
                pos += 2 if data[pos] == 255 else 1
            if pos <= start:
                raise ValueError('empty scan')
            scan = True
    raise ValueError('unreadable JPEG')


def webp_size(data):
    if len(data) < 30 or int.from_bytes(data[4:8], 'little') + 8 != len(data):
        raise ValueError('WebP length')
    pos, size, payload = 12, None, False
    while pos + 8 <= len(data):
        kind = data[pos:pos + 4]
        length = int.from_bytes(data[pos + 4:pos + 8], 'little')
        body = data[pos + 8:pos + 8 + length]
        if len(body) != length:
            raise ValueError('WebP chunk')
        if kind in (b'ANIM', b'ANMF'):
            raise ValueError('animation')
        if kind == b'VP8X' and length == 10:
            if body[0] & 2:
                raise ValueError('animation')
            size = (1 + int.from_bytes(body[4:7], 'little'), 1 + int.from_bytes(body[7:10], 'little'))
        elif kind == b'VP8 ':
            if length < 10 or body[0] & 1 or body[3:6] != b'\x9d\x01\x2a':
                raise ValueError('VP8')
            frame = (int.from_bytes(body[6:8], 'little') & 16383, int.from_bytes(body[8:10], 'little') & 16383)
            if size and size != frame:
                raise ValueError('canvas')
            size, payload = frame, True
        elif kind == b'VP8L':
            if length < 6 or body[0] != 47:
                raise ValueError('VP8L')
            bits = int.from_bytes(body[1:5], 'little')
            if bits >> 29:
                raise ValueError('version')
            frame = (1 + (bits & 16383), 1 + ((bits >> 14) & 16383))
            if size and size != frame:
                raise ValueError('canvas')
            size, payload = frame, True
        pos += 8 + length + (length % 2)
    if not payload or not size or pos != len(data):
        raise ValueError('WebP content')
    return size


def image_info(data):
    """MIME и (width, height) из заголовков контейнера."""
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE:
        raise SafeError('Пришлите JPEG, PNG или WebP не больше 20 МиБ.')
    try:
        if data.startswith(b'\x89PNG\r\n\x1a\n'):
            size, mime = png_size(data), 'image/png'
        elif data.startswith(b'\xff\xd8'):
            size, mime = jpeg_size(data), 'image/jpeg'
        elif data.startswith(b'RIFF') and data[8:12] == b'WEBP':
            size, mime = webp_size(data), 'image/webp'
        else:
            raise ValueError('signature')
        dimensions(*size)
        return mime, size
    except (ValueError, IndexError, struct.error, zlib.error):
        raise SafeError('Не удалось прочитать фото. Нужен целый JPEG, PNG или WebP: от 200 px по короткой стороне, до 40 мегапикселей, без анимации.') from None


def validate_image(data):
    return image_info(data)[0]
