"""(1 Dec) Category names: icon-font characters, 'عمده' prefixes."""
from crawler.catmake import bad_name, clean_name


def test_icon_font_char_removed():
    assert clean_name(" رک شبکه") == "رک شبکه"
    assert bad_name(" رک شبکه")            # refused at import; ensure_wp strips it


def test_wholesale_prefix_not_a_category():
    assert bad_name("عمده دوربین مداربسته")
    assert bad_name("دوربین مداربسته") is None
