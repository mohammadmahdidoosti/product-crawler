"""(5 Dec) POST /api/watermark/clean: its own key, no internal addresses, no paid ways, honest reasons."""
import base64
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

from crawler import wmapi


def _jpeg(mark: bool = False) -> bytes:
    im = Image.new("RGB", (600, 600), "white")
    d = ImageDraw.Draw(im)
    d.rectangle([150, 150, 450, 450], fill=(40, 60, 90))
    if mark:
        d.text((20, 20), "shop.ir 0912", fill=(200, 0, 0))
    b = io.BytesIO()
    im.save(b, "JPEG")
    return b.getvalue()


CLEAN = {"overlay_text": False, "shop_logo": False, "faint_watermark": False, "white_background": True,
         "product_whole": True, "matches_name": True, "_cost": 0.0002}
MARKED = dict(CLEAN, overlay_text=True)


class WmApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = {"_data_dir": Path(self.tmp.name), "images": {"size": 1000}}
        self.env = mock.patch.dict(os.environ, {"WM_TOKEN": "t0k3n", "OPENROUTER_API_KEY": "k"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_token(self):
        self.assertTrue(wmapi.token_ok("t0k3n"))
        self.assertFalse(wmapi.token_ok("wrong"))
        self.assertFalse(wmapi.token_ok(""))
        with mock.patch.dict(os.environ, {"WM_TOKEN": ""}):
            self.assertFalse(wmapi.token_ok(""))          # no key set: the API is off

    def test_internal_addresses_refused(self):
        for u in ("http://127.0.0.1/a.jpg", "http://localhost/a.jpg", "http://10.0.0.5/a.jpg",
                  "http://169.254.169.254/latest/meta-data", "file:///etc/passwd", "ftp://x.ir/a.jpg"):
            with mock.patch("crawler.wmapi.requests.get") as g:
                self.assertIsNone(wmapi.fetch(u), u)
                g.assert_not_called()

    def test_no_url(self):
        code, ans = wmapi.handle(self.cfg, {})
        self.assertEqual(code, 400)

    def test_fetch_failed(self):
        with mock.patch("crawler.wmapi.fetch", return_value=None):
            code, ans = wmapi.handle(self.cfg, {"url": "https://abzarline.com/a.jpg", "name": "x"})
        self.assertEqual((code, ans["ok"], ans["reason"]), (200, False, "fetch_failed"))

    def test_clean_photo_comes_back_as_is(self):
        with mock.patch("crawler.wmapi.fetch", return_value=_jpeg()), \
                mock.patch("crawler.vision.check", return_value=CLEAN), \
                mock.patch("crawler.images.overlay_text", return_value=False), \
                mock.patch("crawler.freefix.free_fix") as ff:
            code, ans = wmapi.handle(self.cfg, {"url": "https://abzarline.com/a.jpg", "name": "دریل"})
        ff.assert_not_called()
        self.assertTrue(ans["ok"])
        self.assertFalse(ans["cleaned"])
        im = Image.open(io.BytesIO(base64.b64decode(ans["webp"])))
        self.assertEqual((im.format, im.size), ("WEBP", (1000, 1000)))
        self.assertTrue((Path(self.tmp.name) / "wm_api_costs.csv").exists())

    def test_marked_photo_fixed_free(self):
        fixed = Image.new("RGB", (1000, 1000), "white")
        with mock.patch("crawler.wmapi.fetch", return_value=_jpeg(True)), \
                mock.patch("crawler.vision.check", return_value=MARKED), \
                mock.patch("crawler.images.overlay_text", return_value=False), \
                mock.patch("crawler.freefix.free_fix", return_value=(fixed, "white", 0.0004)):
            code, ans = wmapi.handle(self.cfg, {"url": "https://abzarline.com/a.jpg", "name": "دریل"})
        self.assertTrue(ans["ok"] and ans["cleaned"])
        self.assertAlmostEqual(ans["cost_usd"], 0.0006, places=6)

    def test_refused_with_reason_never_paid(self):
        cases = {"cut-out: background not white": "not_white", "white: part of the product lost": "damaged",
                 "lama: marks left": "watermark_left"}
        for how, reason in cases.items():
            with mock.patch("crawler.wmapi.fetch", return_value=_jpeg(True)), \
                    mock.patch("crawler.vision.check", return_value=MARKED), \
                    mock.patch("crawler.images.overlay_text", return_value=False), \
                    mock.patch("crawler.freefix.free_fix", return_value=(None, how, 0.0)), \
                    mock.patch("crawler.enhance.edit") as paid:
                code, ans = wmapi.handle(self.cfg, {"url": "https://abzarline.com/a.jpg", "name": "دریل"})
            paid.assert_not_called()
            self.assertEqual((ans["ok"], ans["reason"]), (False, reason), how)


if __name__ == "__main__":
    unittest.main()
