"""WooCommerce / WordPress REST client for direct publishing (keys only from the environment).

WC_URL, WC_KEY, WC_SECRET   WooCommerce REST API key (read/write) of the caravan-crawler user
WP_USER, WP_APP_PASSWORD    the same user's WordPress application password (media uploads)
assets/wp_categories.csv    taxonomy ID -> WordPress product_cat term ID
                            (a copy in DATA_DIR wins, so the map can be replaced without a deploy;
                            not kept under data/ itself: on Render the disk is mounted there and
                            hides whatever the repo has in that folder)
"""
from __future__ import annotations

import logging
import mimetypes
import os
import threading
import time
from pathlib import Path

import requests

from . import wcbridge as bridge

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent


PRICE_LOCK_KEY = "_caravan_price_lock"


def price_locked(product: dict | None) -> bool:
    """A price set by hand from a supplier's price list (the owner's rule, 3 Nov): the crawler never
    writes another price on that product. The mark is the product's meta _caravan_price_lock."""
    for m in (product or {}).get("meta_data") or []:
        if m.get("key") == PRICE_LOCK_KEY and str(m.get("value") or "").strip() not in ("", "0", "no", "false"):
            return True
    return False


class WCError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class WC:
    def __init__(self, timeout: int = 60):
        self.base = (os.environ.get("WC_URL") or "").rstrip("/")
        self.key, self.secret = os.environ.get("WC_KEY", ""), os.environ.get("WC_SECRET", "")
        self.wp_user = os.environ.get("WP_USER", "caravan-crawler")
        self.wp_pass = os.environ.get("WP_APP_PASSWORD", "")
        self.timeout = timeout
        self._local = threading.local()                # one HTTP session per thread (parallel publish)

    @property
    def s(self) -> requests.Session:
        s = getattr(self._local, "s", None)
        if s is None:
            s = requests.Session()
            s.headers.update({"User-Agent": "CaravanSanatCrawler/1.0 (+https://caravansanat.com)"})
            self._local.s = s
        return s

    def ok(self) -> bool:
        return bool(self.base and ((self.key and self.secret) or bridge.enabled()))

    def can_upload(self) -> bool:
        return bool(self.base and ((self.wp_user and self.wp_pass) or bridge.enabled()))

    def _wc(self, method: str, path: str, **kw):
        if bridge.enabled():                            # (15 Nov) through the SSH bridge (wcbridge.py)
            return bridge.request("wc", method, path, params=kw.get("params"), json_body=kw.get("json"),
                                  data=kw.get("data"), headers=kw.get("headers"))
        return self.s.request(method, f"{self.base}/wp-json/wc/v3/{path.lstrip('/')}", auth=(self.key, self.secret),
                              timeout=self.timeout, **kw)

    def _wp(self, method: str, path: str, **kw):
        if bridge.enabled():
            return bridge.request("wp", method, path, params=kw.get("params"), json_body=kw.get("json"),
                                  data=kw.get("data"), headers=kw.get("headers"))
        return self.s.request(method, f"{self.base}/wp-json/wp/v2/{path.lstrip('/')}",
                              auth=(self.wp_user, self.wp_pass.replace(" ", "")), timeout=self.timeout, **kw)

    # ------------------------------------------------------------------ writes

    def _call(self, fn, what: str, tries: int = 3):
        """One REST call with retries on network errors and 5xx/429; a clear error otherwise."""
        last = None
        for i in range(tries):
            try:
                r = fn()
            except requests.RequestException as e:
                last = WCError(f"{what}: {e}")
            else:
                if r.ok:
                    try:
                        return r.json()
                    except ValueError:
                        raise WCError(f"{what}: not JSON ({r.text[:150]})", r.status_code)
                msg = r.text[:300]
                try:
                    j = r.json()
                    msg = f"{j.get('code', '')}: {j.get('message', '')}".strip(": ") or msg
                except ValueError:
                    pass
                last = WCError(f"{what}: HTTP {r.status_code} {msg}", r.status_code)
                if r.status_code < 500 and r.status_code != 429:
                    raise last
            time.sleep(2 * (i + 1))
        raise last

    def find_by_sku(self, sku: str) -> dict | None:
        j = self._call(lambda: self._wc("GET", "products", params={"sku": sku, "status": "any", "per_page": 5}),
                       f"find {sku}")
        return next((p for p in j if p.get("sku") == sku), None) if isinstance(j, list) else None

    def trash_product(self, pid: int) -> dict:
        """Move a product to the WordPress trash (it can be restored from there)."""
        return self._call(lambda: self._wc("DELETE", f"products/{pid}"), f"trash product {pid}")

    def get_product(self, pid: int) -> dict:
        return self._call(lambda: self._wc("GET", f"products/{pid}"), f"product {pid}")

    def create_product(self, data: dict) -> dict:
        return self._call(lambda: self._wc("POST", "products", json=data), "create product", tries=1)

    def update_product(self, pid: int, data: dict) -> dict:
        return self._call(lambda: self._wc("PUT", f"products/{pid}", json=data), f"update product {pid}")

    def products_page(self, page: int, per_page: int = 100, fields: str = "", status: str = "any") -> tuple[list, int, int]:
        """One page of the catalog (read-only): (products, total, total_pages). Retries like _call.
        context=edit: the prices as stored (dollars). In the default 'view' context the site's
        currency plugin (WebiCurrency) returns them already multiplied by the dollar rate (toman)."""
        params = {"per_page": per_page, "page": page, "status": status, "orderby": "id", "order": "asc",
                  "context": "edit"}
        if fields:
            params["_fields"] = fields
        last = None
        for i in range(4):
            try:
                r = self._wc("GET", "products", params=params)
            except requests.RequestException as e:
                last = WCError(f"products page {page}: {e}")
            else:
                if r.ok:
                    try:
                        j = r.json()
                    except ValueError:
                        raise WCError(f"products page {page}: not JSON ({r.text[:150]})", r.status_code)
                    return (j if isinstance(j, list) else [], int(r.headers.get("X-WP-Total") or 0),
                            int(r.headers.get("X-WP-TotalPages") or 0))
                last = WCError(f"products page {page}: HTTP {r.status_code} {r.text[:200]}", r.status_code)
                if r.status_code < 500 and r.status_code != 429:
                    raise last
            time.sleep(3 * (i + 1))
        raise last

    def list_variations(self, pid: int) -> list[dict]:
        out, page = [], 1
        while True:
            j = self._call(lambda: self._wc("GET", f"products/{pid}/variations",
                                            params={"per_page": 100, "page": page}), f"variations of {pid}")
            if not isinstance(j, list) or not j:
                return out
            out += j
            if len(j) < 100:
                return out
            page += 1

    def batch_variations(self, pid: int, create: list[dict] | None = None, update: list[dict] | None = None) -> dict:
        """POST products/<id>/variations/batch (up to 100 creates + updates per call)."""
        body = {k: v for k, v in (("create", create), ("update", update)) if v}
        return self._call(lambda: self._wc("POST", f"products/{pid}/variations/batch", json=body),
                          f"variations of {pid}")

    def _brands_file(self) -> Path | None:
        """The shared list's file: in WC_BRANDS_CACHE_DIR, else /data/tmp on the crawler; None (no sharing) elsewhere."""
        import hashlib
        d = os.environ.get("WC_BRANDS_CACHE_DIR") or ("/data/tmp" if Path("/data/tmp").is_dir() else "")
        if not d or not self.base:
            return None
        tag = hashlib.md5(self.base.encode()).hexdigest()[:10]
        return Path(d) / f"site_brands_{tag}.json"

    def list_brands(self, max_age: int | None = None) -> list[dict] | None:
        """All WooCommerce brand terms (WooCommerce 9.6+ 'Brands'); None if the site has no such endpoint.

        (26 Nov, owner's OK) max_age (seconds): take the list from a file shared by every process on this
        machine while it is younger than that. Each lane's prepare read the 78 pages twice and each sender
        once: ~70 full reads (~5,500 requests) in 4 hours, the shop's heaviest load. Brands made since are
        added to the file (remember_brand); one made by another machine is found by create_brand anyway.
        """
        f = self._brands_file() if max_age is not None else None
        if f is None:
            return self._list_brands_site()
        import fcntl
        import json
        def kept(fresh_only: bool):
            try:
                if f.exists() and (not fresh_only or time.time() - f.stat().st_mtime < max_age):
                    return json.loads(f.read_text(encoding="utf-8"))["terms"]
            except (OSError, ValueError, KeyError):
                pass
            return None
        with open(f.with_suffix(".lock"), "a") as lk:
            try:                                        # (26 Nov) a full read takes ~11 min (15,800 brands, 159 pages):
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)   # while one process reads the site the others
            except OSError:                             # take the older list instead of waiting for it
                old = kept(False)
                if old is not None:
                    return old
                fcntl.flock(lk, fcntl.LOCK_EX)
            terms = kept(True)
            if terms is not None:
                return terms
            terms = self._list_brands_site()
            if terms is not None:
                tmp = f.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps({"terms": terms}, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, f)
            return terms

    def remember_brand(self, term: dict) -> None:
        """A brand just made: into the shared list too, so a process using the file does not miss it."""
        import fcntl
        import json
        f = self._brands_file()
        if f is None:
            return
        try:
            with open(f.with_suffix(".lock"), "a") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                if not f.exists():
                    return
                st = f.stat()
                data = json.loads(f.read_text(encoding="utf-8"))
                if not any(t.get("id") == term.get("id") for t in data["terms"]):
                    data["terms"].append(term)
                    tmp = f.with_suffix(f".{os.getpid()}.tmp")
                    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp, f)
                    os.utime(f, (st.st_atime, st.st_mtime))  # its age stays that of the site read
        except (OSError, ValueError, KeyError) as e:
            log.info("brand %s not added to the shared list (%s)", term.get("name"), e)

    def _list_brands_site(self) -> list[dict] | None:
        out, page = [], 1
        while True:
            try:
                j = self._call(lambda: self._wc("GET", "products/brands", params={"per_page": 100, "page": page,
                                                                               "hide_empty": "false"}), "brands")
            except WCError as e:
                if e.status == 404:
                    return None
                raise
            if not isinstance(j, list) or not j:
                return out
            out += j
            if len(j) < 100:
                return out
            page += 1

    def batch_update(self, items: list[dict]) -> dict:
        """POST products/batch {update: [...]} (WooCommerce takes up to 100 per call)."""
        return self._call(lambda: self._wc("POST", "products/batch", json={"update": items}), "batch update")

    def products_of_brand(self, brand_id: int) -> list[dict]:
        """Every product (any status) carrying a brand; refuses if the site ignores the brand filter."""
        out, page = [], 1
        while True:
            j = self._call(lambda: self._wc("GET", "products", params={"brand": brand_id, "status": "any",
                                                                       "per_page": 100, "page": page}), "products of brand")
            if not isinstance(j, list) or not j:
                return out
            wrong = [p["id"] for p in j if brand_id not in [b.get("id") for b in p.get("brands") or []]]
            if wrong:
                raise WCError(f"the site ignored the brand filter (product {wrong[0]} lacks brand {brand_id})")
            out += j
            if len(j) < 100:
                return out
            page += 1

    def merge_brands(self, src: int, dst: int, dry_run: bool = True) -> dict:
        """Move every product of brand `src` to brand `dst`, then delete `src`."""
        terms = {t["id"]: t for t in (self.list_brands() or [])}
        if src not in terms or dst not in terms or src == dst:
            raise WCError(f"brand IDs not found or equal: {src} -> {dst}")
        prods = self.products_of_brand(src)
        rep = {"from": terms[src]["name"], "to": terms[dst]["name"], "products": [
            {"id": p["id"], "name": p.get("name"), "status": p.get("status")} for p in prods], "deleted": False}
        if dry_run:
            return rep
        for p in prods:
            ids = [b["id"] for b in p.get("brands") or [] if b.get("id") != src]
            ids = ids + [dst] if dst not in ids else ids
            self.update_product(p["id"], {"brands": [{"id": i} for i in ids]})
        left = self.products_of_brand(src)
        if left:
            raise WCError(f"{len(left)} product(s) still on brand {src}; it was not deleted")
        self._call(lambda: self._wc("DELETE", f"products/brands/{src}", params={"force": "true"}), f"delete brand {src}")
        rep["deleted"] = True
        log.info("brands merged: %s -> %s (%d products)", rep["from"], rep["to"], len(prods))
        return rep

    def create_brand(self, name: str) -> dict:
        try:
            return self._call(lambda: self._wc("POST", "products/brands", json={"name": name}), f"brand {name}", tries=1)
        except WCError as e:
            # a term with this name exists already (e.g. made a moment ago): WordPress returns its ID
            if e.status == 400 and "term_exists" in str(e):
                r = self._wc("POST", "products/brands", json={"name": name})
                tid = ((r.json() or {}).get("data") or {}).get("resource_id")
                if tid:
                    return {"id": tid, "name": name}
            raise

    def upload_media(self, path: Path, filename: str, alt: str = "") -> dict:
        ctype = mimetypes.guess_type(filename)[0] or "image/webp"
        data = path.read_bytes()
        # alt text and title travel with the upload itself (query parameters): one request per photo
        params = {"alt_text": alt, "title": alt} if alt else None
        return self._call(lambda: self._wp("POST", "media", data=data, params=params, headers={
            "Content-Type": ctype, "Content-Disposition": f'attachment; filename="{filename}"'}),
            f"upload {filename}")

    # ------------------------------------------------------------------ checks

    def test(self) -> dict:
        """Read-only checks: the site answers, the WooCommerce key works, the app password works."""
        out = {}

        def probe(name, fn):
            t0 = time.time()
            try:
                r = fn()
                body = r.text[:200]
                try:
                    j = r.json()
                    if name == "wc_products":
                        body = f"{len(j)} product(s) read" if isinstance(j, list) else body
                    if name == "wp_media":
                        body = "application password ok (media library readable)" if r.ok else body
                    if name == "wp_me":
                        if isinstance(j, dict) and r.ok:
                            caps = j.get("capabilities") or {}
                            body = (f"user: {j.get('name') or j.get('slug')}, upload_files: "
                                    f"{bool(caps.get('upload_files'))}, edit_products: {bool(caps.get('edit_products'))}")
                    if name == "wc_brands":
                        body = (f"brands endpoint ok (total: {r.headers.get('X-WP-Total', '?')})"
                                if isinstance(j, list) and r.ok else body)
                    if name == "wc_category":
                        body = f"category: {j.get('name')}" if isinstance(j, dict) and r.ok else body
                except ValueError:
                    pass
                out[name] = {"status": r.status_code, "info": body, "seconds": round(time.time() - t0, 2),
                             "first_byte": round(r.elapsed.total_seconds(), 2), "kb": len(r.content) // 1024,
                             "server": {k: v for k, v in r.headers.items()
                                        if k.lower() in ("server", "x-cache", "cf-cache-status", "x-litespeed-cache",
                                                         "x-powered-by", "cache-control", "age", "x-ar-cache")}}
            except requests.RequestException as e:
                out[name] = {"status": None, "info": str(e)[:200], "seconds": round(time.time() - t0, 2)}

        probe("home_page", lambda: self.s.get(f"{self.base}/", timeout=self.timeout))       # what a visitor waits for
        probe("site", lambda: self.s.get(f"{self.base}/wp-json/", timeout=self.timeout))
        probe("wc_products", lambda: self._wc("GET", "products", params={"per_page": 1}))
        cats = category_map()
        out["category_map"] = {"status": 200 if cats else None, "info": f"{len(cats)} taxonomy IDs mapped"}
        some = next(iter(cats.values()), None)
        if some:
            probe("wc_category", lambda: self._wc("GET", f"products/categories/{some}"))
        probe("wc_brands", lambda: self._wc("GET", "products/brands", params={"per_page": 1}))
        # the media library with the application password (what photo uploads need); users/me is
        # often closed by the site's firewall, so it is not used for this check
        probe("wp_media", lambda: self._wp("GET", "media", params={"per_page": 1, "context": "edit"}))
        out["ok"] = all((v.get("status") or 0) == 200 for k, v in out.items() if isinstance(v, dict))
        log.info("WC_TEST %s", {k: v.get("status") for k, v in out.items() if isinstance(v, dict)})
        return out


_CAT_CACHE: dict = {"key": None, "map": {}}


def category_map() -> dict[str, str]:
    import pandas as pd
    data_dir = Path(os.environ.get("DATA_DIR", ROOT / "data"))
    p = next((x for x in (data_dir / "wp_categories.csv", ROOT / "assets" / "wp_categories.csv") if x.exists()), None)
    if p is None:
        return {}
    rcp = data_dir / "row_categories.csv"
    key = (str(p), p.stat().st_mtime, rcp.stat().st_mtime if rcp.exists() else 0)
    if _CAT_CACHE["key"] != key:
        d = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
        m = {a.strip(): b.strip() for a, b in zip(d["ID"], d["wp_id"]) if b.strip()}
        rc = data_dir / "row_categories.csv"          # (26 Dec) the round sheet's rows: r<row> -> the site category id
        if rc.exists():
            e = pd.read_csv(rc, dtype=str, encoding="utf-8-sig").fillna("")
            m.update({a.strip(): b.strip() for a, b in zip(e["ID"], e["wp_id"]) if b.strip()})
        _CAT_CACHE.update(key=key, map=m)
    return _CAT_CACHE["map"]
