"""(1 Dec) Category names: icon-font characters, 'عمده' prefixes."""
from crawler.catmake import bad_name, clean_name


def test_icon_font_char_removed():
    assert clean_name(" رک شبکه") == "رک شبکه"
    assert bad_name(" رک شبکه")            # refused at import; ensure_wp strips it


def test_wholesale_prefix_allowed():
    # (1 Dec, owner) categories with the same products are intended; «عمده X» gets its own text angle
    assert bad_name("عمده دوربین مداربسته") is None
