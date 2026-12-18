import base64
import io
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch

import qrcode
from qrcode.image.svg import SvgPathImage

module = runpy.run_path(str(Path(__file__).resolve().parents[1]/'deploy/safew-login'))


class TerminalLogin(unittest.TestCase):
    def create_code(self, size):
        code = qrcode.QRCode()
        code.add_data("safew://login?token=" + "sample" * size)
        stream = io.BytesIO()
        code.make_image(image_factory=SvgPathImage).save(stream)
        return code.get_matrix(), base64.b64encode(stream.getvalue()).decode()

    def test_qr_roundtrip(self):
        for size in (1, 5, 8, 11, 18, 32):
            original, svg = self.create_code(size)
            rendered = module['draw'](svg)
            recovered = []
            for row in rendered.splitlines():
                cols = [' ▀▄█'.index(ch) for ch in row.removeprefix('\x1b[0;30;107m').removesuffix('\x1b[0m')]
                recovered.extend([[bool(c&mask) for c in cols] for mask in (1,2)])
            self.assertEqual(original, recovered[:len(original)])

    def test_reject_session_and_strip_extras(self):
        config = dict(api_id=123, api_hash="a"*32)
        for k in ('auth_key_hex','auth_key','server_salt_hex','session','password'):
            with self.assertRaises(module['LoginError']):
                module['config'](json.dumps(dict(config, **{k:'not-a-registration'})).encode())
        self.assertEqual(config,module['config'](json.dumps(dict(config, extra='ignore')).encode()))

    def test_only_login_and_no_secret_output(self):
        conf = dict(api_id=123, api_hash='b'*32)
        _, svg = self.create_code(10)
        initial = dict(phase="idle", configured=False, connected=False, session=False, qr=0)
        def status(**changes):
            return {"engine":{"armed":False},"source":dict(initial,**changes)}
        answers = iter([status(),{},status(phase="scan",qr=1),dict(svg=svg),
                        status(phase="checking",session=True),status(phase="capturing",session=True,connected=True)])
        requests = []
        def mock_console(path, payload=None):
            requests.append((path, payload))
            return next(answers)
        out = io.StringIO()
        with patch.dict(module["main"].__globals__,console=mock_console), patch("time.sleep"), \
                patch("sys.stdin") as inp, patch("sys.stdout",out):
            inp.isatty.return_value = False
            inp.buffer.read.return_value = json.dumps(conf).encode()
            module['main']()
        self.assertEqual([p for p in requests if p[1] is not None],[('/login',dict(config=conf))])
        self.assertIn("已连接指定群",out.getvalue())
        self.assertNotIn(conf['api_hash'],out.getvalue())
        self.assertNotIn(svg,out.getvalue())
