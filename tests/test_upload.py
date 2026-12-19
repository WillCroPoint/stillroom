import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from PIL import Image

import frame_api
import panels
import upload


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_upload_both_formats_unchanged(self):
        for screen, panel in panels.PANELS.items():
            with self.subTest(screen=screen):
                path = self.root / 'image.bin'
                data = b'\x11' * panel.bin_size
                path.write_bytes(data)
                response = MagicMock()
                response.__enter__.return_value = response
                response.status = 200
                response.read.return_value = b'{"status":"rendering"}'
                with patch('frame_api.urllib.request.urlopen', return_value=response) as send:
                    self.assertEqual(frame_api.upload_bin('frame.local', path),
                                     (200, '{"status":"rendering"}'))
                request = send.call_args.args[0]
                self.assertEqual(request.full_url, 'http://frame.local/api/image')
                self.assertEqual(request.get_method(), 'POST')
                self.assertEqual(request.get_header('Content-type'), 'application/octet-stream')
                self.assertEqual(request.data, data)

    def test_bad_size_and_wrong_screen_never_send(self):
        path = self.root / 'image.bin'
        with patch('frame_api.urllib.request.urlopen') as send:
            path.write_bytes(b'bad')
            with self.assertRaisesRegex(ValueError, 'got 3'):
                frame_api.upload_bin('frame.local', path)
            path.write_bytes(b'\x11' * panels.PANELS['315'].bin_size)
            with self.assertRaisesRegex(ValueError, 'BIN is for screen 315'):
                frame_api.upload_bin('frame.local', path, screen='133')
            send.assert_not_called()

    def test_ambiguous_bin_size_requires_explicit_screen(self):
        path = self.root / 'image.bin'
        path.write_bytes(b'\x11' * 16)
        fake_panels = {
            'a': panels.PanelSpec('a', 'Panel A', 'A', 4, 8, 16),
            'b': panels.PanelSpec('b', 'Panel B', 'B', 4, 8, 16),
        }
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = b'{}'
        with patch.dict(panels.PANELS, fake_panels, clear=True), \
             patch('frame_api.urllib.request.urlopen', return_value=response) as send:
            with self.assertRaisesRegex(ValueError, 'matches multiple panels'):
                frame_api.upload_bin('frame.local', path)
            send.assert_not_called()
            self.assertEqual(frame_api.upload_bin('frame.local', path, screen='b'), (200, '{}'))
            send.assert_called_once()

    def test_upload_error_detection(self):
        self.assertIsNone(frame_api.upload_error('{"status":"rendering"}'))
        self.assertIsNone(frame_api.upload_error('plain text ok'))
        self.assertIsNotNone(frame_api.upload_error('{"error":"bad image"}'))
        self.assertIsNotNone(frame_api.upload_error('{"success":false}'))
        self.assertIsNotNone(frame_api.upload_error('{"status":"failed"}'))

    def test_real_conversion_both_panels(self):
        source = self.root / 'photo.png'
        Image.new('RGB', (20, 10), 'red').save(source)
        for screen, panel in panels.PANELS.items():
            with self.subTest(screen=screen):
                path = Path(upload.convert_image_to_bin(
                    str(source), 'letterbox', 'fs', None,
                    screen=screen, output_dir=str(self.root)))
                self.assertEqual(path.name, f'photo{panel.suffix}')
                self.assertEqual(path.stat().st_size, panel.bin_size)

    def test_cli_short_options_and_cleanup_on_failure(self):
        source = self.root / 'photo.png'
        Image.new('RGB', (20, 10), 'red').save(source)
        generated = []

        def reject(host, path, screen):
            generated.append(Path(path))
            self.assertEqual(screen, '315')
            self.assertEqual(Path(path).stat().st_size, 2304000)
            raise urllib.error.HTTPError('http://frame/api/image', 400, 'Bad Request', {},
                                         io.BytesIO(b'unsupported panel'))

        with patch('sys.argv', ['upload.py', 'frame', str(source), '-s', '315',
                                '-f', 'crop', '-d', 'fs', '-r', '180', '-O', 'landscape']), \
             patch('upload.upload_bin', side_effect=reject), \
             contextlib.redirect_stdout(io.StringIO()), \
             self.assertRaisesRegex(SystemExit, 'HTTP 400 Bad Request: unsupported panel'):
            upload.main()
        self.assertEqual(len(generated), 1)
        self.assertFalse(generated[0].parent.exists())

    def test_missing_file_cli_error(self):
        with patch('sys.argv', ['upload.py', 'frame', str(self.root / 'missing.bin')]), \
             contextlib.redirect_stdout(io.StringIO()), \
             self.assertRaisesRegex(SystemExit, 'Error:'):
            upload.main()


if __name__ == '__main__':
    unittest.main()
