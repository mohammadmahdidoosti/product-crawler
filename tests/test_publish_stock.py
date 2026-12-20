from crawler.publish import payload


def _row(**kw):
    r = {"Name": "x", "SKU": "CRV-1", "Regular price": "1"}
    r.update(kw)
    return r


def test_out_of_stock_source_is_out_of_stock():
    d, _ = payload({}, {"in_stock": "no", "taxonomy_id": ""}, _row(), {})
    assert d["stock_status"] == "outofstock"


def test_in_stock_or_unknown_left_to_default():
    for v in ("yes", "", None):
        d, _ = payload({}, {"in_stock": v, "taxonomy_id": ""}, _row(), {})
        assert "stock_status" not in d
