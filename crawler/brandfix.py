"""Brand of every product.

(4 Dec, SEO review of wrong brands: «بالش بارداری … Die Ruhe» -> Die, «کتاب کار ریاضی کاوش» -> کاوش (KAVOSH),
«چشمی درکوب‌دار ایلین مدل دیانا» -> دیانا)
1. the brand the page gives, if it is a brand (not a country, not the product name, not 'OEM', not a general
   word like «استیل»). It is replaced only by a LATIN word of the name that is exactly the Latin name of one of
   our site's brands (a Persian word of the name never replaces it).
2. no brand on the page: a Latin word of the name that is exactly a site brand's Latin name, or the Persian
   word(s) right after «برند» / «مارک».
   A word right after «مدل»، «طرح»، «سری»، «کد» or «رنگ» is never a brand.
3. otherwise the Chinese factory's company name (Made-in-China: the maker); an Iranian shop's name or the
   website's domain is never a brand any more - the brand stays empty.
brand_source records which one was used (internal).
"""
from __future__ import annotations

import re
from functools import lru_cache

import pandas as pd

from .normalize import norm_text

COUNTRIES = {norm_text(x) for x in (
    "ایران", "چین", "آلمان", "المان", "ایتالیا", "انگلیس", "انگلستان", "فرانسه", "ژاپن", "کره", "کره جنوبی", "ترکیه",
    "تایوان", "آمریکا", "امریکا", "سوئیس", "سوییس", "سوئد", "دانمارک", "اسپانیا", "هند", "روسیه", "هلند", "اتریش",
    "بلژیک", "لهستان", "چک", "مالزی", "تایلند", "ویتنام", "امارات", "اروپا", "کانادا", "برزیل", "مکزیک",
    "china", "germany", "italy", "england", "uk", "usa", "france", "japan", "korea", "turkey", "taiwan", "iran",
)}
NOT_BRANDS = {norm_text(x) for x in ("oem", "odm", "no brand", "nobrand", "none", "n/a", "متفرقه", "سایر", "بدون برند",
                                     "نامشخص", "customized", "custom", "other", "others", "generic", "متفرقه ایرانی",
                                     # (4 Dec, SEO review) general words, never a new brand
                                     "استیل", "موتور", "اتوماتیک", "دیجیتال", "برند", "مارک", "پلاستیک", "آلومینیوم",
                                     "آلومینیم", "mdf", "steel", "digital", "automatic", "plastic", "aluminum", "motor")}
MODEL_WORDS = ("مدل", "طرح", "سری", "کد", "رنگ")
LATIN_STOP = {"ip", "ac", "dc", "led", "pvc", "upvc", "cpvc", "pe", "pp", "ppr", "abs", "lcd", "usb", "cnc", "plc",
              "hmi", "vfd", "rpm", "bar", "psi", "mm", "cm", "kw", "hp", "kg", "nm", "mpa", "dn", "pn", "iso", "ce",
              "din", "ansi", "api", "ss", "nbr", "epdm", "ptfe", "hvac", "rtu", "modbus", "wifi", "smart", "pro",
              "max", "mini", "series", "type", "model", "new", "set", "kit", "inch", "volt", "fast", "running"}
CO_SUFFIX = re.compile(r"[\s,.]*(co\.?,?\s*ltd\.?|company limited|co\.?|ltd\.?|limited|inc\.?|corp\.?|llc|"
                       r"group|industrial|industry|technology|trading|manufacturing|import\s*&\s*export)[\s,.]*$", re.I)


@lru_cache(maxsize=1)
def banned() -> frozenset:
    """(4 Dec, SEO specialist) brands_banned.txt: names that are never a brand, whole or as their Persian or
    Latin part ('Power', 'پاور (Power)', 'Taiwan', 'SN', ...)."""
    from .routing import ROOT
    p = ROOT / "brands_banned.txt"
    out = set()
    if p.exists():
        for l in p.read_text(encoding="utf-8").splitlines():
            if not l.strip() or l.startswith("#"):
                continue
            out.add(_bkey(l))
            m = re.match(r"^(.*?)\s*\((.*)\)\s*$", l.strip())
            if m:
                out.update(x for x in (_bkey(m.group(1)), _bkey(m.group(2))) if x)
    return frozenset(out - {""})


def _bkey(x: str) -> str:
    return re.sub(r"[\s\u200c\-_.]+", "", norm_text(str(x or "")).casefold())


def is_banned(brand: str) -> bool:
    b = str(brand or "").strip()
    if not b:
        return False
    ks = {_bkey(b)}
    m = re.match(r"^(.*?)\s*\((.*)\)\s*$", b)
    if m:
        ks |= {_bkey(m.group(1)), _bkey(m.group(2))}
    return bool(ks & banned())


def clean_brand(brand: str, name: str = "") -> str:
    if is_banned(brand):                                # (4 Dec, SEO specialist) never a brand
        return ""
    if str(brand or "").strip().endswith("-"):         # (4 Dec) 'IP-', 'AP-': a model prefix, not a brand
        return ""
    b = re.sub(r"\s+", " ", str(brand or "")).strip(" |،,-")
    if not b:
        return ""
    if " | " in b:                                     # 'LINAK | لیناک' -> keep both readable forms once
        b = b.split(" | ")[0].strip()
    if re.search(r"(^|\s)(www\.)?[\w\-]+\.(com|ir|net|org|co|shop|store|online|info|biz|io)(\.[a-z]{2})?($|[\s/])", b, re.I):
        return ""                                      # 'kalayefani.com': the shop's website, not a brand
    nb = norm_text(b)
    from .routing import LATIN_NOT_BRAND
    if nb.casefold() in LATIN_NOT_BRAND:                # 'IP', 'LED', 'PVC': technical words
        return ""
    if nb in COUNTRIES or nb in NOT_BRANDS or len(b) > 30 or len(b) < 2:
        return ""
    if name and (nb == norm_text(name) or len(nb.split()) >= 4):
        return ""                                      # the whole product name copied into 'brand'
    return b


def _after_model_word(text: str, start: int) -> bool:
    before = norm_text(text[:start]).split()
    return bool(before) and before[-1] in {norm_text(w) for w in MODEL_WORDS}


def site_latin(known: list | None) -> list[tuple[str, str]]:
    """(brand, its Latin name) of our site's brands, longest first; without the site's list, the curated ones."""
    out = [(b, w) for b, w in (known or []) if re.fullmatch(r"[a-z0-9][a-z0-9 .&+\-]*[a-z0-9]", w or "")]
    if not out:
        from .routing import LATIN
        out = [(lat.upper() if len(lat) <= 4 else lat.capitalize(), lat) for lat in set(LATIN.values())]
    return sorted(out, key=lambda x: -len(x[1]))


def latin_brand_in(name: str, known: list | None) -> str:
    """A Latin word of the name that is exactly a site brand's Latin name, not right after «مدل» etc."""
    for b, w in site_latin(known):
        if len(w) < 3 and not re.fullmatch(r"[a-z]{2}", w):
            continue
        for m in re.finditer(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9\-])", name or "", re.I):
            if not _after_model_word(name, m.start()):
                return b
    return ""


def approved_fa() -> list[str]:
    """(4 Dec, owner) Persian brand names approved to count without «برند»/«مارک» (brands_fa_approved.txt)."""
    from .routing import ROOT
    p = ROOT / "brands_fa_approved.txt"
    if not p.exists():
        return []
    ws = {norm_text(l).casefold() for l in p.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")}
    return sorted(ws, key=len, reverse=True)


def approved_brand_in(name: str) -> str:
    """An approved Persian brand as whole words in the name, not right after «مدل»، «طرح» ... ('دریل بوش مدل X')."""
    n = norm_text(name or "").casefold()
    for w in approved_fa():
        for m in re.finditer(rf"(?<![\u0600-\u06FF\u200c]){re.escape(w)}(?![\u0600-\u06FF\u200c])", n):
            if not _after_model_word(n, m.start()):
                return w
    return ""


def persian_brand_in(name: str, known: list | None) -> str:
    """The Persian word(s) right after «برند» / «مارک»: a site brand when one starts there, else the next word."""
    m = re.search(r"(?:^|\s)(?:برند|مارک)\s+([\u0600-\u06FF\u200c]+(?:\s+[\u0600-\u06FF\u200c]+){0,2})", norm_text(name or ""))
    if not m:
        return ""
    tail = m.group(1).casefold()
    for b, w in known or []:
        if re.search(r"[\u0600-\u06FF]", w) and (tail == w or tail.startswith(w + " ")):
            return b
    first = tail.split()[0]
    return "" if first in {norm_text(x) for x in MODEL_WORDS} or norm_text(first) in NOT_BRANDS else first


def brand_from_name(name: str, known: list | None = None) -> str:
    """No brand on the page: a site brand's Latin name in the name, or what follows «برند» / «مارک»."""
    return latin_brand_in(name, known) or persian_brand_in(name, known) or approved_brand_in(name)


def same_brand(a: str, b: str) -> bool:
    """'برند رابین ( Rabin )' and 'رابین' / 'Rabin' are one brand."""
    from .routing import find_brand
    def keys(x):
        x = norm_text(x).casefold()
        out = {w for w in re.split(r"[\s()|/,-]+", x) if len(w) >= 3 and w not in ("برند", "brand", "مارک")}
        fb = find_brand(x)
        if fb:
            out |= {norm_text(fb[0]).casefold()}
        return out
    ka, kb = keys(a), keys(b)
    return bool(ka & kb) or any(x in y or y in x for x in ka for y in kb)


def company_short(name: str) -> str:
    n = re.sub(r"\s+", " ", str(name or "")).strip()
    for _ in range(3):
        n = CO_SUFFIX.sub("", n).strip()
    return n or str(name or "").strip()


def name_brand(name: str, known: list | None) -> str:
    """(4 Dec) Only a Latin word of the name that is exactly a site brand's Latin name may replace the page's
    brand; a Persian word of the name (کاوش، دیانا) never does."""
    return latin_brand_in(name, known)


def fill_brands(df: pd.DataFrame, known: list | None = None) -> pd.DataFrame:
    if df.empty:
        return df
    df = df.copy()
    brands, how = [], []
    for r in df.fillna("").to_dict("records"):
        name = r.get("source_name") or r.get("name") or ""
        b = clean_brand(r.get("brand", ""), name)
        src = "page" if b else ""
        nb = name_brand(name, known) if b else ""
        if b and nb and not same_brand(b, nb) and \
                norm_text(b).casefold() not in {w for bb, w in (known or []) if bb == nb}:
            # (7 Nov) the page's brand field says Rabin, its name says Raxer: the shop tagged another maker's
            # product with the brand it represents; the name is the product's own word
            b, src = nb, "name"
        if not b:
            b = clean_brand(brand_from_name(name, known), name)
            src = "name" if b else ""
        if not b and r.get("source_type") == "foreign":   # a Made-in-China factory makes what it sells
            seller = (r.get("sellers") or r.get("seller_name") or "").split(" | ")[0]
            b = company_short(seller)
            src = "supplier" if b else ""
        # (4 Dec, SEO review) an Iranian shop's name or the site's domain is not the product's brand: left empty
        if is_banned(b):
            b, src = "", ""
        brands.append(b)
        how.append(src)
    df["brand"], df["brand_source"] = brands, how
    return df
