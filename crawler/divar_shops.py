"""(9 Dec, owner) Divar shops that sell a product/brand, by city: «رونیکس» + تهران → only Tehran's shops;
«شهرستان‌ها» → the big cities other than Tehran. Only links are kept: the shop's name, city, its Divar page
(divar.ir/pro/…, else the ad) and how many of its ads name the word. No phone or ad text is collected; the
finder's Maps step may find a shop's phone by its name, as for every other source.

api.divar.ir's robots.txt allows all (checked 9 Dec); it is read first anyway and the source stops if that changes,
or on a 403/451. Honest bot name, one request every GAP seconds, at most MAX_DETAIL ad pages per run.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.robotparser as RP

import requests

log = logging.getLogger(__name__)
API = "https://api.divar.ir"
BOT = "CaravanSanatBot"
H = {"User-Agent": "CaravanSanatBot/0.1 (+https://caravansanat.com)", "Content-Type": "application/json",
     "Origin": "https://divar.ir", "Referer": "https://divar.ir/"}
# (10 Dec, owner) not the parent «tools-materials-equipment»: it holds building materials too, where «رونیکس» is a
# security-door model («درب ضدسرقت رونیکس» brought فروشگاه دربینو). 'wholesale' is not a search category.
CATS = ["toolbox", "industrial-machinery"]
NOT_TOOLS = re.compile(r"درب|در\s*ضد\s*سرقت|چهارچوب|چارچوب|پنجره|کابینت|کاشی|سرامیک|شیرآلات|مبل|فرش")
# the city list of the select box; «شهرستان‌ها» = all of these but Tehran
CITIES = ["تهران", "کرج", "اصفهان", "مشهد", "شیراز", "تبریز", "اهواز", "قم", "اراک", "رشت", "کرمانشاه", "یزد",
          "کرمان", "همدان", "ارومیه", "قزوین", "ساری", "زنجان", "بندرعباس", "سمنان"]
OUTSIDE = "شهرستان‌ها"
GAP, MAX_DETAIL, PAGES = 1.5, 60, 2

_s = requests.Session()
_s.headers.update(H)
_city_ids: dict[str, str] = {}
_last = [0.0]


def _norm(x: str) -> str:
    return re.sub(r"[‌ ]", "", x or "").replace("ي", "ی").replace("ك", "ک")


class Refused(Exception):
    pass


def _req(method: str, url: str, body=None):
    for _ in range(3):
        w = GAP - (time.time() - _last[0])
        if w > 0:
            time.sleep(w)
        _last[0] = time.time()
        r = _s.request(method, url, data=json.dumps(body) if body is not None else None, timeout=30)
        if r.status_code in (403, 451):
            raise Refused(f"divar {r.status_code}")
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(15)
            continue
        if r.status_code >= 400:
            return None
        return r.json()
    return None


def robots_ok() -> bool:
    try:
        t = _s.get(API + "/robots.txt", timeout=15)
    except requests.RequestException:
        return False
    if t.status_code in (401, 403):
        return False
    rp = RP.RobotFileParser()
    rp.parse(t.text.splitlines() if t.status_code == 200 else [])
    return rp.can_fetch(BOT, API + "/v8/postlist/w/search")


def city_ids() -> dict[str, str]:
    if not _city_ids:
        for c in (_req("GET", f"{API}/v8/places/cities") or {}).get("cities", []):
            _city_ids[_norm(c.get("name", ""))] = str(c.get("id"))
    return _city_ids


def cities_for(city: str) -> list[str]:
    """«» or «تهران» → [تهران]; «شهرستان‌ها» → the list without Tehran; any other name → that city."""
    c = (city or "").strip() or "تهران"
    if _norm(c) == _norm(OUTSIDE):
        return [x for x in CITIES if x != "تهران"]
    return [c]


def _body(slug: str, cid: str, q: str, pag=None) -> dict:
    b = {"search_data": {"form_data": {"data": {"category": {"str": {"value": slug}}}},
                         "query": q,
                         "server_payload": {"@type": "type.googleapis.com/widgets.SearchData.ServerPayload",
                                            "additional_form_data": {"data": {"sort": {"str": {"value": "sort_date"}}}}}},
         "city_ids": [cid]}
    if pag:
        b["pagination_data"] = pag
    return b


def search(q: str, city: str = "", mentions=None) -> dict:
    """Shop ads (red_text «فروشگاه») whose title names q, grouped by the ad owner; returns rows for supply_sources."""
    words = [w for w in _norm(q).split() if w] or [_norm(q)]
    has = mentions or (lambda t: all(w in _norm(t) for w in words[:2]))
    if not robots_ok():
        return {"rows": [], "searches": 0, "note": "robots.txt دیوار اجازه نداد"}
    ids, n, shops, detail = city_ids(), 0, {}, 0
    try:
        for city_name in cities_for(city):
            cid = ids.get(_norm(city_name))
            if not cid:
                continue
            toks: dict[str, str] = {}
            for slug in CATS:
                pag = None
                for _ in range(PAGES):
                    r = _req("POST", f"{API}/v8/postlist/w/search", _body(slug, cid, q, pag)) or {}
                    n += 1
                    for w in r.get("list_widgets") or []:
                        d = w.get("data") or {}
                        t_ = d.get("title") or ""
                        if "فروشگاه" in (d.get("red_text") or "") and d.get("token") and has(t_) and not NOT_TOOLS.search(t_):
                            toks.setdefault(d["token"], d.get("title") or "")
                    pag = (r.get("pagination") or {}).get("data")
                    if not pag:
                        break
            for tok, title in toks.items():
                if detail >= MAX_DETAIL:
                    break
                d = _req("GET", f"{API}/v8/posts-v2/web/{tok}")
                detail += 1
                if not d:
                    continue
                J = json.dumps(d, ensure_ascii=False)
                owner = (re.search(r'"hashed_post_owner_user_id": ?"([0-9a-f]{16})', J) or [None, "t" + tok])[1]
                sh = shops.setdefault(owner, {"city": city_name, "n": 0, "titles": [], "pro": "", "name": "", "tok": tok})
                sh["n"] += 1
                sh["titles"].append(title)
                if not sh["pro"] and "BUSINESS_SECTION" in J:
                    b = json.dumps(_req("POST", f"{API}/v8/premium-user/post-page/business-data/{tok}/lazy", {}) or {},
                                   ensure_ascii=False)
                    detail += 1
                    bt = re.search(r'"brand_token": ?"([^"]+)"', b)
                    if bt:
                        sh["pro"] = "https://divar.ir/pro/" + bt.group(1)
                        sh["name"] = (re.search(r'"title": ?"([^"]{2,80})"', b) or [None, ""])[1]
    except Refused as e:
        log.warning("divar stopped: %s", e)
    rows = []
    for sh in sorted(shops.values(), key=lambda x: -x["n"]):
        rows.append({"name": (sh["name"] or sh["titles"][0])[:90], "city": sh["city"], "n": sh["n"],
                     "url": sh["pro"] or f"https://divar.ir/v/{sh['tok']}",
                     "evidence": f"{sh['n']} آگهی در دیوار ({sh['city']}): " + " | ".join(sh["titles"][:2])})
    return {"rows": rows, "searches": 0, "requests": n + detail}
