from crawler import divar_shops as DV
from crawler import supply_sources as SS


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
