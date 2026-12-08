"""Step 4b/5: merge duplicates inside the crawl, then compare with the site.

Inside the crawl: one model found on five sites becomes ONE product with
five price observations; its price is the median.
Against the site: a crawled product that already exists on Caravan is NOT
dropped — it goes to the "updates" file (fresh price + date for the existing
page). Unsure matches go to a review file for a person to decide.
"""
from __future__ import annotations

import re

import difflib
import json
from collections import Counter, defaultdict

import pandas as pd

from .normalize import extract_models, median, model_key, norm_text

try:  # faster and better if installed; difflib otherwise
    from rapidfuzz import fuzz

    def similarity(a: str, b: str) -> float:
        return fuzz.token_set_ratio(a, b) / 100
except ImportError:  # pragma: no cover
    def similarity(a: str, b: str) -> float:
        ta, tb = set(a.split()), set(b.split())
        if not ta or not tb:
            return 0.0
        inter = " ".join(sorted(ta & tb))
        sa, sb = " ".join(sorted(ta)), " ".join(sorted(tb))
        r = max(difflib.SequenceMatcher(None, inter, sa).ratio() if inter else 0,
                difflib.SequenceMatcher(None, inter, sb).ratio() if inter else 0,
                difflib.SequenceMatcher(None, sa, sb).ratio())
        return r

BAD_PRICE_FLAGS = ("too_low", "too_high", "no_price")


_VARIANT = ("بدون باتری", "بدون باطری", "تک باتری", "دو باتری", "بدنه", "کیت", "مجموعه", "طرح", "کپی")


def _flags(name: str) -> str:
    """Kit / bare tool / copy: the same code in two of these is two products."""
    return "".join(str(i) for i, w in enumerate(_VARIANT) if w in name)


def _model(row: dict, name: str) -> str:
    mk = model_key(row.get("model"))
    if len(mk) < 4:
        from .pipeline import _codes
        import re as _re
        unit = _re.compile(r"^\d+(kw|w|v|hp|mm|cm|l|lit|bar|a|ah|kg|rpm|nm)$")   # '61kw' is a power, not a model
        codes = sorted((c for c in _codes(name) if len(c) >= 4 and any(ch.isdigit() for ch in c)
                        and not unit.match(c)), key=len, reverse=True)
        mk = codes[0] if codes else ""
    return mk if len(mk) >= 4 else ""


def _cluster_key(row: dict) -> str:
    """Inside one category: the model code ('درایو YD101…' and 'اینورتر yd101…' are one product)."""
    mk = model_key(row.get("model"))
    if len(mk) >= 4:
        # brand left out on purpose: sites spell it differently (پولیکو / Pulico)
        return f"m:{mk}"
    return ""


def _cross_key(row: dict) -> str:
    """Across categories: the kind of thing (first word) + the model code + kit/bare/copy. Two shops'
    'سشوار صنعتی کرون مدل CT19017' became two products on the site when they sat in two categories."""
    name = norm_text(row.get("name"))
    head = (name.split() or [""])[0]
    mk = _model(row, name)
    if mk.isdigit():                 # a bare number ('1500' rpm, '4111'): only with the same brand
        brand = norm_text(row.get("brand"))
        if not brand:
            return ""
        mk = f"{mk}|{brand}"
    return f"{head}|{mk}|{_flags(name)}" if mk and head else ""


TRUSTED: set = set()                                  # shops whose prices are kept current (set by merge_crawl's caller)


def merge_crawl(df: pd.DataFrame, name_threshold: float = 0.9, trusted: list | None = None) -> pd.DataFrame:
    """Group rows that are the same product; one output row per group. Inside a category: the model
    code, else a similar name. Then groups with the same kind + model code (worded differently:
    'سشوار صنعتی GHG 23-66 بوش اصلی' / 'سشوار صنعتی بوش مدل GHG 23-66'), in one category or several,
    become one product, listed in all those categories."""
    TRUSTED.clear()
    TRUSTED.update(str(t).lower().removeprefix("www.") for t in (trusted or []))
    groups: list[list[dict]] = []
    for _, part in df.groupby("taxonomy_id", sort=False):
        by_key: dict[str, list[dict]] = defaultdict(list)
        loose: list[list[dict]] = []
        for r in part.to_dict("records"):
            k = _cluster_key(r)
            if k:
                by_key[k].append(r)
                continue
            n = norm_text(r.get("name"))
            for g in loose:
                if similarity(n, norm_text(g[0].get("name"))) >= name_threshold:
                    g.append(r)
                    break
            else:
                loose.append([r])
        groups += list(by_key.values()) + loose
    joined: dict[str, list[dict]] = {}
    out: list[list[dict]] = []
    for g in groups:
        k = _cross_key(g[0])
        if k and k in joined:                 # same kind + code: one product (same category or not)
            joined[k] += g
            continue
        if k and k not in joined:
            joined[k] = g
        out.append(g)
    return pd.DataFrame([_aggregate(g) for g in _join_same_code(out)])


def _urls(raw) -> list[str]:
    """(26 Nov) A page's image_urls as plain strings: batches 303-304 had a nested list in it (a srcset read as a
    list), and the merge stopped on it ('unhashable type: list')."""
    try:
        v = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    out, todo = [], [v]
    while todo:
        x = todo.pop(0)
        if isinstance(x, str):
            if x.strip():
                out.append(x.strip())
        elif isinstance(x, list):
            todo = list(x) + todo
        elif isinstance(x, dict) and isinstance(x.get("url") or x.get("src"), str):
            out.append(x.get("url") or x.get("src"))
    return out


def _join_same_code(groups: list[list[dict]]) -> list[list[dict]]:
    """The same maker code worded from another end: 'تفنگ میخ کوب رونیکس RH-0450', 'RH-0450 تفنگ
    میخکوب رونیکس', 'میخ کوب رونیکس RH-0450' (batch 5: three products). A group joins another when
    its first word is in a name there and a first word there is in its name (a first word that is the
    code itself fits anything). 'نازل سشوار … CT19017' does not join the heat gun ('نازل' is not in
    its name), and a name starting with an accessory or part word ('چاشنی …') never joins."""
    out: list[list[dict]] = []
    seen: dict[str, list[int]] = {}
    info: dict[int, list[tuple[str, str]]] = {}          # index in out -> (head, flat name) of its members
    for g in groups:
        k = _cross_key(g[0])
        parts = k.split("|") if k else []
        mk = parts[1] if len(parts) >= 3 else ""
        code = "|".join(parts[1:]) if mk else ""
        name = norm_text(g[0].get("name"))
        head = (name.split() or [""])[0]
        flat = name.replace(" ", "")
        strong = bool(mk and re.search(r"[a-z]", mk) and re.search(r"\d", mk) and len(mk) >= 5
                      and not _accessory(name))
        if strong:
            latin = bool(re.match(r"[a-z0-9]", head))
            def fits(i):
                mine = latin or any(head in f for _, f in info[i])
                theirs = latin or any(re.match(r"[a-z0-9]", h) or h in flat for h, _ in info[i])
                return mine and theirs
            hit = next((i for i in seen.get(code, []) if fits(i)), None)
            if hit is not None:
                out[hit] += g
                info[hit].append((head, flat))
                continue
            seen.setdefault(code, []).append(len(out))
            info[len(out)] = [(head, flat)]
        out.append(g)
    return out


ACCESSORY = ("چاشنی", "میخ", "یدکی", "قطعه", "شارژر", "کیف", "جعبه", "سری", "کارتریج", "فیلتر", "پد", "تسمه",
             "نازل", "سوزن")


def _accessory(name: str) -> bool:
    """'چاشنی تفنگ میخ کوب رونیکس RH-0450' or 'میخ تفنگ …' is for the tool, not the tool itself;
    'میخ کوب …' is the tool."""
    from .pipeline import PRICE_PART_LEADS
    from .rules import LEAD_PARTS
    w = name.split()
    if not w:
        return False
    if w[0] == norm_text("میخ") and (w[1:2] or [""])[0] in (norm_text("کوب"), norm_text("کوبی")):
        return False
    lead = {norm_text(x) for x in ACCESSORY + PRICE_PART_LEADS} | set(LEAD_PARTS)
    return any(name == x or name.startswith(x + " ") for x in lead)


def _num(x) -> float | None:
    try:
        return float(x) if str(x).strip() not in ("", "nan") else None
    except ValueError:
        return None


_UNITS = [  # every spelling of a unit -> one name, so '125 میلی متری' and '125 میلیمتر' are one feature
    ("میلی‌متر", r"میلی ?‌?متری?|میلیمتری?|mm"), ("سانتی‌متر", r"سانتی ?‌?متری?|سانتیمتری?|سانتی|سانت|cm"),
    ("اینچ", r"اینچی?"), ("وات", r"وات|w"), ("کیلووات", r"کیلو ?وات|kw"), ("ولت", r"ولتی?|v"),
    ("دور", r"دور"), ("آمپر", r"آمپر"), ("اسب", r"اسب"), ("کیلوگرم", r"کیلویی|کیلوگرمی?|کیلو|kg"),
    ("لیتر", r"لیتری?"), ("بار", r"بار"), ("ژول", r"ژول"), ("نفره", r"نفره"), ("تیغ", r"تیغه?")]
_NUM = r"(?<![\w.])(\d+(?:[.,/]\d+)?)\s*"   # not inside a model code (VR2016V)
# words that describe a feature; words that name the kind of tool (کشویی، رومیزی، مینی، چکشی) are left
# out: one shop calling a fixed mitre saw 'کشویی' must not rename ours
_WORDS = (r"مشتی|گیربکسی|دیمردار|دیمر دار|براشلس|براش لس|اتوماتیک|سه حالته|دو حالته|دوکاره|دو کاره|"
          r"دو سرعته|دور متغیر|لیزری|چراغ دار")
_DIM = {"میلی‌متر": "length", "سانتی‌متر": "length", "اینچ": "length", "وات": "power", "کیلووات": "power",
        "اسب": "power"}
_SAME = {"دیمر دار": "دیمردار", "براش لس": "براشلس", "دو کاره": "دوکاره"}


def features(name: str) -> dict[str, str]:
    """{key: text} of the buyer-facing features in a title: a number with its unit (one key per
    unit, whatever the spelling) and the descriptive words ('مشتی', 'گیربکسی')."""
    import re as _re
    from .normalize import fa_digits_to_en
    raw = " ".join(fa_digits_to_en(str(name or "")).replace("\u200c", " ").lower().split())
    t = fa_digits_to_en(norm_text(name))
    out: dict[str, str] = {}
    for unit, pat in _UNITS:                  # on the raw title: norm_text splits 'VR1610V' into 'vr 1610 v'
        pat = pat.replace("‌", "")
        for m in _re.finditer(_NUM + rf"(?:{pat})(?![\w])", raw):
            n = m.group(1).replace(",", ".")
            if unit == "ولت" and float(n.split("/")[0]) > 400:   # 'VR 1610V' is a model, not 1610 volts
                continue
            out.setdefault(f"{n}|{unit}", f"{n} {unit}")
    for m in _re.finditer(_WORDS, t):
        w = _SAME.get(m.group(0), m.group(0))
        out.setdefault(w, w)
    return out


def merged_name(best: str, others: list[str], most: int = 3) -> str:
    """The kept product's title also carries what the other shops' titles told a buyer ('مشتی',
    '550 وات', '4 دور'), so a search for any of them still finds it. A feature the title already
    has, in any spelling, is not added again; nor a second value of a unit it already states."""
    have = features(best)
    dim = lambda u: _DIM.get(u, u)                       # 255 میلی‌متر and 25 سانتی‌متر: one length
    units = {dim(k.split("|")[1]) for k in have if "|" in k}
    if "تیغ" in str(best):                               # 'دو تیغ' written in words
        units.add("تیغ")
    add: dict[str, str] = {}
    for n in others:
        for k, v in features(n).items():
            unit = dim(k.split("|")[1]) if "|" in k else ""
            if k in have or k in add or (unit and (unit in units or any("|" in a and dim(a.split("|")[1]) == unit
                                                                            for a in add))):
                continue
            add[k] = v
    return best if not add else f"{best}، " + "، ".join(list(add.values())[:most])


def _aggregate(g: list[dict]) -> dict:
    best = max(g, key=lambda r: (len(r.get("specs_json") or ""), len(r.get("name") or "")))
    out = dict(best)
    others = [str(r.get("name") or "") for r in g if r is not best]
    if others:
        out["name"] = merged_name(str(best.get("name") or ""), others)
        out["alt_names"] = " | ".join(dict.fromkeys(o for o in others if o and o != best.get("name")))
        specs: dict = {}
        for r in g:                                        # every shop's specs; the best page wins a clash
            try:
                specs.update({k: v for k, v in json.loads(r.get("specs_json") or "{}").items() if k not in specs})
            except (ValueError, AttributeError):
                pass
        try:
            specs = {**specs, **json.loads(best.get("specs_json") or "{}")}
        except (ValueError, AttributeError):
            pass
        if specs:
            out["specs_json"] = json.dumps(specs, ensure_ascii=False)
    good = [r for r in g if not any(f in (r.get("price_flags") or "") for f in BAD_PRICE_FLAGS)]
    prices = [_num(r.get("price_toman")) for r in good]
    prices = [p for p in prices if p]
    trust = [_num(r.get("price_toman")) for r in good
             if str(r.get("source_domain") or "").lower().removeprefix("www.") in TRUSTED and _num(r.get("price_toman"))]
    out["price_toman"] = round(median(trust)) if trust else round(median(prices)) if prices else ""
    if trust:                                         # (7 Nov) a shop the owner found current (barghstore) wins
        out["price_from"] = "trusted shop"
    out["price_min_toman"] = round(min(prices)) if prices else ""
    out["price_max_toman"] = round(max(prices)) if prices else ""
    usd = _num(out.get("usd_rate_toman"))
    out["price_usd"] = round(out["price_toman"] / usd, 2) if prices and usd else ""
    out["n_sources"] = len({r.get("url") for r in g})
    for col, main in (("extra_taxonomy_ids", "taxonomy_id"), ("extra_breadcrumbs", "breadcrumb")):
        # categories of every merged page: its main one and its extra ones
        vals = [str(r.get(main) or "") for r in g] + \
               [x for r in g for x in str(r.get(col) or "").split(" | ")]
        vals = [x for x in vals if x and x != "nan"]
        out[col] = " | ".join(dict.fromkeys(v for v in vals if v not in (out.get("taxonomy_id"), out.get("breadcrumb"))))
    out["n_priced"] = len(prices)
    brands = Counter(r.get("brand") for r in g if r.get("brand"))
    out["brand"] = brands.most_common(1)[0][0] if brands else ""
    out["urls"] = " | ".join(dict.fromkeys(r.get("url", "") for r in g))
    out["sellers"] = " | ".join(dict.fromkeys(r.get("seller_name", "") for r in g if r.get("seller_name")))
    out["seller_phones"] = " | ".join(dict.fromkeys(
        p for r in g for p in str(r.get("seller_phones") or "").split(" | ") if p))
    out["image_urls"] = json.dumps(list(dict.fromkeys(u for r in g for u in _urls(r.get("image_urls"))))[:6],
                                   ensure_ascii=False)
    return out


# ------------------------------------------------------------------ site catalog

def load_site_catalog(path, colmap: dict) -> pd.DataFrame:
    df = pd.read_csv(path, encoding="utf-8-sig", dtype=str, keep_default_na=False)

    def pick(key: str) -> str | None:
        for c in colmap.get(key, []):
            if c in df.columns:
                return c
        return None
    cols = {k: pick(k) for k in ("id", "sku", "name", "price", "categories")}
    if not cols["name"] and len(df.columns) == 1:
        cols["name"] = df.columns[0]                 # a plain list of product names
    if not cols["name"]:
        raise ValueError(f"site export needs a name column; found {list(df.columns)[:15]}")
    out = pd.DataFrame({k: df[c] if c else "" for k, c in cols.items()})
    if not cols["id"]:                               # names only: products are matched, prices cannot be updated
        out["id"] = [f"name-{i + 1}" for i in range(len(out))]
    out = out[out["name"].str.strip() != ""].reset_index(drop=True)
    out["name_n"] = out["name"].map(norm_text)
    return out


class SiteIndex:
    def __init__(self, site: pd.DataFrame):
        self.site = site.reset_index(drop=True)
        self.by_model: dict[str, list[int]] = defaultdict(list)
        self.by_token: dict[str, set[int]] = defaultdict(set)
        for i, r in self.site.iterrows():
            for m in extract_models(r["name"], r["sku"]):
                self.by_model[model_key(m)].append(i)
            if model_key(r["sku"]) and len(model_key(r["sku"])) >= 4:
                self.by_model[model_key(r["sku"])].append(i)
            for t in r["name_n"].split():
                if len(t) > 2:
                    self.by_token[t].add(i)

    def match(self, row: dict) -> tuple[int | None, float, str]:
        mk = model_key(row.get("model"))
        if len(mk) >= 4 and mk in self.by_model:
            cands = self.by_model[mk]
            name = norm_text(row.get("name"))
            best = max(cands, key=lambda i: similarity(name, self.site.at[i, "name_n"]))
            return best, 1.0, "model"
        name = norm_text(row.get("name"))
        toks = [t for t in name.split() if len(t) > 2]
        counts: Counter = Counter()
        for t in toks:
            counts.update(self.by_token.get(t, ()))
        cands = [i for i, c in counts.most_common(40) if c >= min(2, len(toks))]
        if not cands:
            return None, 0.0, ""
        scored = [(similarity(name, self.site.at[i, "name_n"]), i) for i in cands]
        s, i = max(scored)
        return i, s, "name"


def _numbers(name) -> set:
    return set(re.findall(r"\d+(?:[./]\d+)?", str(name or "").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))))


BRAND_ALIASES = [{"گیتی پسند", "گیتی‌پسند", "نیوپایپ", "نیو پایپ", "گیتی کالا", "gitikala", "newpipe"}]


def _other_brand(ours: str, site_name: str) -> bool:
    """(8 Dec) The site product names its brand ('… برند آذین لوله') and it is not ours (nor an alias of ours)."""
    ours = str(ours or "").strip()
    n = str(site_name or "")
    if not ours or "برند" not in n:
        return False
    names = next((g for g in BRAND_ALIASES if ours in g), {ours})
    return not any(x in n for x in names)


def _nums_fit(a, b) -> bool:
    x, y = _numbers(a), _numbers(b)
    return x <= y or y <= x


def split_against_site(merged: pd.DataFrame, site: pd.DataFrame | None,
                       same: float = 0.92, maybe: float = 0.8, same_numbers: bool = False):
    """Return (new, updates, review) DataFrames. same_numbers (8 Dec, seller and size lists): a match by name
    only counts when one name's numbers are all in the other's ('... 32' is not '... 40'; 'NEK 2424 2350 وات'
    is not '3620A 2000 وات'; '8619 20 ولت' is '8619 20 ولت F30')."""
    if site is None or site.empty:
        return merged, merged.iloc[0:0], merged.iloc[0:0]
    idx = SiteIndex(site)
    new, upd, rev = [], [], []
    for r in merged.to_dict("records"):
        i, score, how = idx.match(r)
        if i is not None and same_numbers and how == "name" and (
                not _nums_fit(r.get("name"), idx.site.iloc[i]["name"]) or _other_brand(r.get("brand"), idx.site.iloc[i]["name"])):
            i, score, how = None, 0.0, ""
        if i is not None:
            s = idx.site.iloc[i]
            r = {**r, "site_product_id": s["id"], "site_name": s["name"], "site_price": s["price"],
                 "match_score": round(score, 3), "match_by": how}
        if i is not None and score >= same:
            upd.append(r)
        elif i is not None and score >= maybe:
            rev.append(r)
        else:
            new.append(r)
    cols = list(merged.columns) + ["site_product_id", "site_name", "site_price", "match_score", "match_by"]
    return (pd.DataFrame(new, columns=cols), pd.DataFrame(upd, columns=cols),
            pd.DataFrame(rev, columns=cols))
