import pandas as pd


def test_only_a_latin_site_brand_in_the_name_replaces_the_page_brand():
    """(4 Dec, SEO review) A Persian word of the name never replaces the page's brand («کاوش»، «دیانا»);
    a Latin word that is exactly a site brand's Latin name does."""
    from crawler.brandfix import fill_brands
    known = [("رابین", "رابین"), ("راکسر", "راکسر"), ("رابین", "rabin"), ("راکسر", "raxer")]
    df = pd.DataFrame([{"name": "دستگاه پولیش روتاری راکسر 1400 وات مدل 7200", "brand": "برند رابین ( Rabin )"},
                       {"name": "دستگاه پولیش روتاری Raxer 1400 وات", "brand": "برند رابین ( Rabin )"},
                       {"name": "دریل رابین 1050 وات مدل R1007", "brand": "برند رابین ( Rabin )"}])
    out = fill_brands(df, known)
    assert list(out["brand"]) == ["برند رابین ( Rabin )", "راکسر", "برند رابین ( Rabin )"]


def test_seo_review_cases():
    from crawler.brandfix import fill_brands
    from crawler.brands_fa import match_site
    known = sorted([("دیه", "deye"), ("دیه", "دیه"), ("کاوش", "kavosh"), ("کاوش", "کاوش"), ("دیانا", "دیانا"),
                    ("ایلین", "ایلین"), ("ای‌ام‌سی", "amc"), ("ای پی", "ep")], key=lambda x: -len(x[1]))
    rows = [("Die Herren Von Winterfell کتاب رمان", ""), ("هارد EMC Unity XT مدل D4-12", "EMC"),
            ("کتاب کار ریاضی کاوش دوم دبستان", "نشر گاج"), ("چشمی درکوب‌دار ایلین مدل دیانا", "ایلین"),
            ("پرس هیدرولیک ۵۰ تن مدل IP-500", "IP-"), ("اینورتر هیبریدی DEYE مدل SUN-8K", "DEYE"),
            ("بالش بارداری Die Ruhe", ""), ("سیم استیل", "استیل"), ("دریل برند بوش", "")]
    df = pd.DataFrame([{"name": n, "brand": b, "source_type": "iran", "sellers": "فروشگاه", "source_domain": "x.ir"}
                       for n, b in rows])
    assert list(fill_brands(df, known)["brand"]) == ["", "EMC", "نشر گاج", "ایلین", "", "DEYE", "", "", "بوش"]
    T = [{"id": 1, "name": "دیه (DEYE)"}, {"id": 2, "name": "ای‌ام‌سی (AMC)"}, {"id": 3, "name": "ای پی (EP)"},
         {"id": 4, "name": "ال جی (LG)"}, {"id": 5, "name": "ایلین"}]
    m = lambda fa, en, src: (match_site(T, fa, en, "", src) or {}).get("id")  # noqa: E731
    assert m("دیه", "Die", "Die") is None          # a Persian spelling of a Latin name is never used
    assert m("ای ام سی", "EMC", "EMC") is None
    assert m("آی پی", "IP-", "IP-") is None
    assert m("دیه", "DEYE", "DEYE") == 1
    assert m("ال جی", "LG", "LG") == 4
    assert m("ایلین", "Ilin", "ایلین") == 5
