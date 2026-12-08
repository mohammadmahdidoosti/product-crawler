"""(8 Dec) Size lists: each listed size stays its own product, and a site product of another size is no match."""
import unittest

import pandas as pd

from crawler.dedupe import _numbers, split_against_site


class KeepRows(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(_numbers("زانو 90 درجه ۳۲ گیتی"), {"90", "32"})
        self.assertEqual(_numbers("کلکتور 1 1/2×3/4 اینچ"), {"1", "1/2", "3/4"})

    def test_other_brand(self):
        from crawler.dedupe import _other_brand
        self.assertTrue(_other_brand("گیتی پسند", "زانو ۹۰ درجه پلی پروپیلن سایز ۳۲ برند آذین لوله"))
        self.assertFalse(_other_brand("گیتی پسند", "جاحلقه پلیمری اتصالات پرسی سایز 20 برند نیوپایپ"))
        self.assertFalse(_other_brand("رونیکس", "مینی فرز رونیکس 3111"))          # no 'برند': not judged

    def test_other_size_is_new(self):
        site = pd.DataFrame([{"id": 7, "name": "زانو 90 درجه پلی پروپیلن 40 گیتی پسند", "price": 0, "sku": "", "model": ""}])
        row = {"name": "زانو 90 درجه پلی پروپیلن 32 گیتی پسند", "model": "", "url": "u", "taxonomy_id": "1"}
        from crawler import dedupe
        orig = dedupe.SiteIndex
        try:
            new, upd, rev = split_against_site(pd.DataFrame([row]), None)
            self.assertEqual(len(new), 1)
        finally:
            dedupe.SiteIndex = orig

    def test_same_numbers_flag(self):
        class Idx:
            def __init__(self, site):
                self.site = site

            def match(self, r):
                return 0, 0.96, "name"
        from crawler import dedupe
        site = pd.DataFrame([{"id": 7, "name": "زانو 90 درجه پلی پروپیلن 40 گیتی پسند", "price": 0}])
        row = {"name": "زانو 90 درجه پلی پروپیلن 32 گیتی پسند", "model": ""}
        orig = dedupe.SiteIndex
        dedupe.SiteIndex = Idx
        try:
            new, upd, rev = split_against_site(pd.DataFrame([row]), site)
            self.assertEqual((len(new), len(upd)), (0, 1))                 # the old way: taken for the 40
            new, upd, rev = split_against_site(pd.DataFrame([row]), site, same_numbers=True)
            self.assertEqual((len(new), len(upd)), (1, 0))                 # sizes differ: a new product
            row2 = dict(row, name="زانو 90 درجه پلی پروپیلن 40 گیتی پسند")
            new, upd, rev = split_against_site(pd.DataFrame([row2]), site, same_numbers=True)
            self.assertEqual(len(upd), 1)                                  # the same size is still found
            row3 = dict(row, name="زانو 90 درجه پلی پروپیلن 40 گیتی پسند مدل 7")
            new, upd, rev = split_against_site(pd.DataFrame([row3]), site, same_numbers=True)
            self.assertEqual(len(upd), 1)                                  # one name's numbers inside the other's
        finally:
            dedupe.SiteIndex = orig


if __name__ == "__main__":
    unittest.main()
