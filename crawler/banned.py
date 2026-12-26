"""(26 Dec, SEO) Words the shop never shows in a product's name or attributes: claims of being an agent or
official seller («مجاز» only as «نمایندگی/فروشنده مجاز»: «فشار مجاز» is a spec), superlatives, price, discount, warranty. «اورجینال» becomes «اصلی»; the others go away.
Attribute rows about price / warranty / guarantee / shipping are dropped whole."""
from __future__ import annotations

import re

REPLACE = {"اورجینال": "اصلی", "اوریجینال": "اصلی", "اورجینالی": "اصلی"}
DROP_WORDS = ["نماینده رسمی", "نمایندگی رسمی", "نمایندگی مجاز", "نمایندگی", "نماینده", "رسمی", "فروشنده مجاز", "فروش مجاز", "عامل مجاز", "بهترین", "ارزان‌ترین",
              "ارزانترین", "ارسال فوری", "ارسال رایگان", "تخفیف", "موجودی محدود", "تومان", "ریال"]
DROP_ROWS = re.compile(r"قیمت|گارانتی|ضمانت|تخفیف|ارسال|موجودی|تومان|ریال|warranty|guarantee|price", re.I)


def _w(word: str) -> re.Pattern:
    w = re.escape(word).replace(r"\ ", r"[\s\u200c]*")
    return re.compile(rf"(?<![\w\u0600-\u06FF]){w}(?![\w\u0600-\u06FF])", re.I)


_REP = [(_w(k), v) for k, v in REPLACE.items()]
_DROP = [_w(k) for k in sorted(DROP_WORDS, key=len, reverse=True)]


def clean(text: str) -> str:
    t = str(text or "")
    for rx, v in _REP:
        t = rx.sub(v, t)
    for rx in _DROP:
        t = rx.sub(" ", t)
    t = re.sub(r"\(\s*\)|\[\s*\]", " ", t)
    t = re.sub(r"\s+([،,.)])", r"\1", re.sub(r"[ \t]{2,}", " ", t)).strip(" -–،,")
    return t


def clean_payload(data: dict) -> dict:
    if data.get("name"):
        data["name"] = clean(data["name"]) or data["name"]
    attrs = []
    for a in data.get("attributes") or []:
        name = str(a.get("name") or "")
        opts = [str(o) for o in (a.get("options") or [])]
        if DROP_ROWS.search(name) or any(DROP_ROWS.search(o) for o in opts):
            continue
        opts = [clean(o) for o in opts]
        opts = [o for o in opts if o]
        if opts:
            attrs.append({**a, "name": clean(name) or name, "options": opts})
    if "attributes" in data:
        data["attributes"] = attrs
    return data
