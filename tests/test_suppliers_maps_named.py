from crawler import suppliers as SUP


def test_maps_place_without_the_brand_is_dropped(monkeypatch, tmp_path):
    def fake(f, kind, q):
        if kind == "places":
            return {"places": [
                {"title": "تکنو ابزار", "website": "https://yaragh110.com", "category": "فروشگاه ابزار", "phoneNumber": "021 1"},
                {"title": "نمایندگی رونیکس حسن آباد", "website": "", "category": "فروشگاه ابزار", "phoneNumber": "021 2"}]}
        return {"organic": []}
    monkeypatch.setattr(SUP, "_serper", fake)
    monkeypatch.setattr(SUP, "from_pool", lambda cfg, b, n: [])
    monkeypatch.setattr(SUP, "notes_for", lambda cfg, b: {})
    monkeypatch.setattr(SUP, "out_path", lambda cfg, b, c="": tmp_path / "x.json")
    import crawler.pipeline as PL
    monkeypatch.setattr(PL, "_fetchers", lambda cfg: {"iran": None})
    out = SUP.find({}, "رونیکس", [], "")
    names = [c["name"] for c in out["suppliers"]]
    assert "نمایندگی رونیکس حسن آباد" in names and "تکنو ابزار" not in names
