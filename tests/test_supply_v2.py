"""(8 Dec) Supplier finder, new sources: market-area Maps, our own crawl pool, business directories."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from crawler import supply_sources as SS


class Fetch:
    def __init__(self, pages=None):
        self.pages = pages or {}

    def get(self, url):
        return {"text": self.pages.get(url, "")}


class SupplyV2(unittest.TestCase):
    def test_areas_by_trade(self):
        self.assertIn("حسن آباد", SS.areas_for({}, "دریل همزن"))
        self.assertIn("لاله زار", SS.areas_for({}, "کابل افشان"))
        self.assertEqual(SS.areas_for({}, "بذر هویج"), [])
        self.assertEqual(SS.areas_for({"supply": {"areas": {"بذر": ["بازار گل"]}}}, "بذر هویج"), ["بازار گل"])

    def test_maps_rows(self):
        places = {"places": [{"title": "ابزار رضوان", "category": "فروشگاه ابزار", "phoneNumber": "021 5555 1234", "cid": "9"},
                             {"title": "تعمیرگاه دریل", "category": "تعمیرات"}]}
        with mock.patch.object(SS, "_serper", return_value=places) as s:
            out = SS.maps({}, Fetch(), "دریل همزن")
        self.assertEqual(out["searches"], s.call_count)
        self.assertTrue(any("حسن آباد" in c.args[2] for c in s.call_args_list))
        names = {r["name"] for r in out["rows"]}
        self.assertIn("ابزار رضوان", names)
        self.assertNotIn("تعمیرگاه دریل", names)              # repair shops are not suppliers
        self.assertEqual(out["rows"][0]["phones"], ["02155551234"])

    def test_pool(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {"_data_dir": Path(d)}
            pd.DataFrame([
                {"name": "دریل همزن رونیکس 1100 وات", "source_domain": "abzarx.ir", "source_type": "iran", "seller_name": "ابزار ایکس",
                 "seller_phones": "02166001122", "price_toman": "1000000", "url": "https://abzarx.ir/p/1"},
                {"name": "دریل همزن توسن", "source_domain": "abzarx.ir", "source_type": "iran", "seller_name": "ابزار ایکس",
                 "seller_phones": "02166001122", "price_toman": "1200000", "url": "https://abzarx.ir/p/2"},
                {"name": "دریل همزن", "source_domain": "cheap.ir", "source_type": "iran", "seller_name": "",
                 "seller_phones": "", "price_toman": "500000", "url": "https://cheap.ir/p/1"},
                {"name": "دریل شارژی", "source_domain": "other.ir", "source_type": "iran", "seller_name": "x",
                 "seller_phones": "", "price_toman": "1", "url": "https://other.ir/p"},
                {"name": "دریل همزن چینی", "source_domain": "a.made-in-china.com", "source_type": "foreign", "seller_name": "",
                 "seller_phones": "", "price_toman": "1", "url": "https://a.made-in-china.com/p"},
            ]).to_csv(Path(d) / "crawl_pool.csv", index=False, encoding="utf-8-sig")
            out = SS.pool(cfg, Fetch(), "دریل همزن")
        by = {r["site"]: r for r in out["rows"]}
        self.assertEqual(set(by), {"abzarx.ir", "cheap.ir"})
        self.assertEqual(by["abzarx.ir"]["name"], "ابزار ایکس")
        self.assertEqual(by["abzarx.ir"]["phones"], ["02166001122"])
        self.assertIn("2 کالای", by["abzarx.ir"]["evidence"])
        self.assertEqual(out["searches"], 0)

    def test_directories_contact_blocks_and_name_only(self):
        page_it = ('<ul><li>ابزار آلات صادقی - فروش دریل همزن و فرز<br>تلفن: 021-66112233</li>'
                   '<li>ابزار نوین - فروش دریل همزن<br>تلفن: 021-66445566</li>'
                   '<li>فروش دستگاه وایرکات<br>تلفن: 0939-1112233</li></ul>')
        page_bt = '<script type="application/ld+json">{"@type": "LocalBusiness", "name": "فروشگاه ابزار وصال", "x": 1}</script>'
        def serper(f, kind, q, num=10):
            if kind == "search" and "iran-tejarat" in q:
                return {"organic": [{"link": "https://iran-tejarat.com/k-drill.html", "title": "فروش دریل همزن", "snippet": ""}]}
            if kind == "search" and "behtarino" in q:
                return {"organic": [{"link": "https://behtarino.com/r/drill", "title": "بهترین فروش دریل همزن", "snippet": ""}]}
            if kind == "places":
                return {"places": [{"title": "فروشگاه ابزار وصال", "category": "فروشگاه ابزار", "phoneNumber": "09121234567"}]}
            return {}
        f = Fetch({"https://iran-tejarat.com/k-drill.html": page_it, "https://behtarino.com/r/drill": page_bt})
        with mock.patch.object(SS, "_serper", side_effect=serper):
            out = SS.directories({}, f, "دریل همزن")
        phones = {p for r in out["rows"] for p in r["phones"]}
        self.assertTrue({"02166112233", "02166445566", "09121234567"} <= phones)
        self.assertTrue(all(r["source"] == "dirs" for r in out["rows"]))
        self.assertNotIn("09391112233", phones)                # another trade's ad on the same page

    def test_merge_joins_sources_by_phone(self):
        a = SS.row("ابزار رضوان", "maps", phones=["02155551234"], score=2)
        b = SS.row("Rezvan Tools", "pool", phones=["02155551234"], site="rezvan.ir", score=4)
        c = SS.row("دیگری", "dirs", phones=["02199998888"])
        m = SS.merge([a, b, c])
        self.assertEqual(len(m), 2)
        self.assertEqual(set(m[0]["sources"]), {"maps", "pool"})   # found twice -> first
        self.assertEqual(m[0]["site"], "rezvan.ir")


if __name__ == "__main__":
    unittest.main()
