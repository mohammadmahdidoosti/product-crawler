from crawler import divar_shops as DV
from crawler import supply_sources as SS
import pytest


@pytest.fixture(autouse=True)
def _cache(tmp_path, monkeypatch):
    monkeypatch.setattr(DV, "OWNER_CACHE", str(tmp_path / "owners.json"))


def test_cities_for():
    assert DV.cities_for("") == ["تهران"]
    assert DV.cities_for("تهران") == ["تهران"]
    out = DV.cities_for("شهرستان‌ها")
    assert "تهران" not in out and "اصفهان" in out and len(out) >= 10
    assert DV.cities_for("شیراز") == ["شیراز"]


def test_search_groups_by_owner(monkeypatch):
    calls = []
    monkeypatch.setattr(DV, "robots_ok", lambda: True)
    monkeypatch.setattr(DV, "_city_ids", {"تهران": "1"})

    def fake(method, url, body=None):
        calls.append(url)
        if url.endswith("/search"):
            assert body["city_ids"] == ["1"] and body["search_data"]["query"] == "رونیکس"
            return {"list_widgets": [
                {"data": {"token": "a1", "title": "دریل رونیکس 2107", "red_text": "فروشگاه"}},
                {"data": {"token": "a2", "title": "فرز رونیکس", "red_text": "فروشگاه"}},
                {"data": {"token": "b1", "title": "دریل بوش", "red_text": "فروشگاه"}},      # not the word
                {"data": {"token": "c1", "title": "دریل رونیکس", "red_text": ""}}]}          # not a shop
        if "/posts-v2/web/" in url:
            return {"hashed_post_owner_user_id": "0123456789abcdef", "s": "BUSINESS_SECTION"}
        if "business-data" in url:
            return {"brand_token": "abc", "title": "ابزار پارسه"}
        return {}
    monkeypatch.setattr(DV, "_req", fake)
    res = DV.search("رونیکس", "تهران")
    assert len(res["rows"]) == 1
    r = res["rows"][0]
    assert r["url"] == "https://divar.ir/pro/abc" and r["name"] == "ابزار پارسه" and r["n"] == 2 and r["city"] == "تهران"
    assert not any("b1" in c or "c1" in c for c in calls)


def test_divar_source_rows(monkeypatch):
    monkeypatch.setattr(DV, "search", lambda q, city, mentions=None: {"rows": [
        {"name": "ابزار پارسه", "city": "شیراز", "n": 3, "url": "https://divar.ir/pro/abc", "evidence": "3 آگهی"}]})
    out = SS.divar({}, None, "رونیکس", "شیراز")
    assert out["city"] == "شیراز" and out["rows"][0]["source"] == "divar" and out["rows"][0]["phones"] == []


def test_door_ads_are_not_tools(monkeypatch):
    monkeypatch.setattr(DV, "robots_ok", lambda: True)
    monkeypatch.setattr(DV, "_city_ids", {"تهران": "1"})
    seen = []

    def fake(method, url, body=None):
        seen.append(url)
        if url.endswith("/search"):
            assert body["search_data"]["form_data"]["data"]["category"]["str"]["value"] != "tools-materials-equipment"
            return {"list_widgets": [{"data": {"token": "d1", "title": "درب ضدسرقت رونیکس درب ضدسرقت امان",
                                               "red_text": "فروشگاه"}}]}
        return {}
    monkeypatch.setattr(DV, "_req", fake)
    assert DV.search("رونیکس", "تهران")["rows"] == []
    assert not any("/posts-v2/" in u for u in seen)


def test_all_pages_and_cache(monkeypatch):
    """(11 Dec) every list page is read, not 2; a second search asks only the list, not the ad pages again."""
    monkeypatch.setattr(DV, "robots_ok", lambda: True)
    monkeypatch.setattr(DV, "_city_ids", {"تهران": "1"})
    monkeypatch.setattr(DV, "CATS", ["toolbox"])
    calls = []

    def fake(method, url, body=None):
        calls.append(url)
        if url.endswith("/search"):
            pag = (body.get("pagination_data") or {}).get("p", 0)
            nxt = {"pagination": {"data": {"p": pag + 1}}} if pag < 4 else {}
            return {"list_widgets": [{"data": {"token": f"t{pag}", "title": "دریل رونیکس", "red_text": "فروشگاه"}}], **nxt}
        if "/posts-v2/web/" in url:
            tok = url.rsplit("/", 1)[1]
            return {"hashed_post_owner_user_id": ("aaaaaaaaaaaaaaaa" if tok in ("t0", "t1") else "bbbbbbbbbbbbbbbb"),
                    "s": "BUSINESS_SECTION"}
        if "business-data" in url:
            return {"brand_token": url.split("/")[-2], "title": "ابزار"}
        return {}
    monkeypatch.setattr(DV, "_req", fake)
    res = DV.search("رونیکس", "تهران")
    assert sum(1 for c in calls if c.endswith("/search")) == 5
    assert sorted(r["n"] for r in res["rows"]) == [2, 3] and res["ads"] == 5
    calls.clear()
    res2 = DV.search("رونیکس", "تهران")
    assert not any("/posts-v2/" in c or "business-data" in c for c in calls)
    assert [r["url"] for r in res2["rows"]] == [r["url"] for r in res["rows"]]


def test_place_from_ad_page():
    """(12 Dec) the shop's map pin, area and «آدرس فروشگاه: …» line come from the ad page already fetched."""
    d = {"sections": [
        {"section_name": "TITLE", "widgets": [{"data": {"title": "منگنه کوب بادی ویوارکس"}},
                                               {"data": {"title": "ماه پیش در تهران، شوش، خ اسماعیل زاده"}}]},
        {"section_name": "DESCRIPTION", "widgets": [{"data": {"text": "توضیحات"}}, {"data": {"text":
            "منگنه\n✅️۱۲ماه‌گارانتی\nآدرس فروشگاه: خیابان هفده شهریور جنوبی خیابان تاجیک پلاک 41\nآدرس انبار: بن بست قاسم"}}]},
        {"section_name": "MAP", "widgets": [{"data": {"location": {"exact_data": {"point": {
            "latitude": 35.656070534389, "longitude": 51.439525555303}}}}}]}]}
    p = DV._place(d)
    assert p["lat"] == 35.656071 and p["lng"] == 51.439526 and p["exact"] is True
    assert p["area"] == "تهران، شوش، خ اسماعیل زاده"
    assert p["address"] == "خیابان هفده شهریور جنوبی خیابان تاجیک پلاک 41"
    assert DV._place({"sections": []}) == {}


def test_address_with_equals_sign():
    d = {"sections": [{"section_name": "DESCRIPTION", "widgets": [{"data": {"text":
        "نردبان\nآدرس فروشگاه= حسن آباد جنب بیمارستان کوچه نعمتی مجتمع تجاری صادق طبقه منفی یک پلاک ۲۵\nارسال"}}]}]}
    assert DV._place(d)["address"].startswith("حسن آباد جنب بیمارستان")


def test_find_shows_only_ticked_sources(tmp_path, monkeypatch):
    """(12 Dec) with only Divar ticked, the earlier Google rows stay in the file but are not shown or merged."""
    import json
    out = tmp_path / "s.json"
    out.write_text(json.dumps({"sections": {"google": {"rows": [SS.row("فروشگاه گوگل", "google")]}}}), encoding="utf-8")
    monkeypatch.setattr(SS, "out_path", lambda cfg, q: out)
    monkeypatch.setattr(SS, "divar", lambda cfg, f, q, city: {"rows": [SS.row("ابزار دیوار", "divar")]})
    monkeypatch.setattr(SS, "imports_of", lambda cfg, q: [])
    monkeypatch.setattr(SS, "notes_for", lambda cfg, q: {})
    import crawler.pipeline as P
    monkeypatch.setattr(P, "_fetchers", lambda cfg: {"iran": None})
    r = SS.find({}, "", ["divar"], brand="رونیکس", place=False)
    assert set(r["sections"]) == {"divar", "imports"}
    assert [m["name"] for m in r["merged"]] == ["ابزار دیوار"]
    assert "google" in json.loads(out.read_text(encoding="utf-8"))["sections"]
