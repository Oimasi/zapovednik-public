import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_api import png


class DownloadTests(unittest.TestCase):
    def test_download_is_licensed_bounded_idempotent_and_rejects_redirect_sources(self):
        from backend.download_demo import download_photo
        from backend.errors import SafeError
        from backend.server import load_manifest
        photo = load_manifest()['examples'][0]
        metadata = json.dumps({'query': {'pages': {'1': {'imageinfo': [{'thumburl': 'https://upload.wikimedia.org/test.jpg'}]}}}}).encode()
        with tempfile.TemporaryDirectory() as root:
            with patch('backend.download_demo.fetch', side_effect=[metadata, png()]) as fetch:
                download_photo(Path(root), photo)
                self.assertEqual(fetch.call_count, 2)
                download_photo(Path(root), photo)
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual((Path(root) / photo['image']).read_bytes(), png())
        for url in ('http://upload.wikimedia.org/test.jpg', 'https://evil.test/x', 'https://upload.wikimedia.org@evil.test/x'):
            metadata = json.dumps({'query': {'pages': {'1': {'imageinfo': [{'url': url}]}}}}).encode()
            with tempfile.TemporaryDirectory() as root, patch('backend.download_demo.fetch', return_value=metadata):
                with self.assertRaises(SafeError):
                    download_photo(Path(root), photo)

    def test_image_pixel_and_container_resource_limits(self):
        from backend.errors import MAX_IMAGE, SafeError
        from backend.images import validate_image
        for data in (b'X' * (MAX_IMAGE + 1), png(1, 1), png(20001, 200),
                     b'RIFF\x10\x00\x00\x00WEBPbad', png() + b'extra'):
            with self.assertRaises(SafeError):
                validate_image(data)


if __name__ == '__main__':
    unittest.main()
