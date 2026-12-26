"""Direct publishing to the Caravan Sanat WooCommerce site through its REST API.

Takes exactly what the CSV export would send (pipeline.export_rows, so review decisions,
descriptions and photos are the same) and creates each product as a draft:

  * SKU from the source page (CRV-xxxxxxxxxx): a second publish finds the product by SKU and
    updates it instead of creating a duplicate; its status is never changed on update, so a
    product someone already published stays published
  * categories: taxonomy ID (and the extra categories from merged pages) -> WordPress term ID
    via wp_categories.csv; a product with no mapped category is skipped, never sent uncategorised
  * photos: the local WebP files are uploaded to the media library (application password), so
    the site does not need to reach this server; on update they are only sent if the product
    has none yet
  * price in dollars (the site multiplies it by its own rate), the crawl's toman price kept as meta
  * brand from brands_fa.csv ('آنتو (Antu)'): a WooCommerce Brands term (matched to an existing
    one by Persian or Latin name, created if missing) and the same text as an attribute; products
    whose brand is not in the table yet are skipped, so nothing goes out unreviewed

Results: data/runs/<run>/07_published.csv, one row per SKU, updated on every publish.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd

from .io import read_csv, write_csv
from .wc import WC, WCError, category_map, price_locked

log = logging.getLogger(__name__)

RESULT_FILE = "07_published.csv"
class _ProcLock:
    """A lock for threads of this process AND for other processes (14 Nov: batch lanes run their prepares in
    separate processes; the shared brands table must still be written by one at a time). The file lives in the
    system temp dir, which every process of the container shares."""

    def __init__(self, name: str):
        import tempfile
        self._t = threading.Lock()
        self._path = Path(tempfile.gettempdir()) / f"caravan-{name}.lock"
        self._f = None

    def __enter__(self):
        self._t.acquire()
        try:
            import fcntl
            self._f = open(self._path, "w")
            fcntl.flock(self._f, fcntl.LOCK_EX)
        except (ImportError, OSError):                   # no fcntl (Windows) or no temp dir: threads only
            self._f = None
        return self

    def __exit__(self, *exc):
        try:
            if self._f is not None:
                import fcntl
                fcntl.flock(self._f, fcntl.LOCK_UN)
                self._f.close()
        finally:
            self._f = None
            self._t.release()
        return False


BRANDS_LOCK = _ProcLock("brands")   # (9 Nov) prepares run side by side; brands are shared: one at a time
PARKED = "پیش‌نویس: بی‌دسته؛ وضعیت قبلی"      # resync put the product back to draft; its old status follows
RESULT_COLS = ["sku", "action", "product_id", "status", "name", "brand", "price", "categories", "images",
               "edit_url", "error", "source_url", "published_at", "payload_hash"]


def _split(v) -> list[str]:
    return [x.strip() for x in str(v or "").split("|") if x.strip()]


def local_images(cfg: dict, images: str) -> list[Path]:
    """'https://<server>/img/abc/1.webp, …' (export column) -> local files under data/images."""
    root = Path(cfg["_data_dir"]) / "images"
    out = []
    for u in str(images or "").split(","):
        u = u.strip()
        if "/img/" not in u:
            continue
        p = root / u.split("/img/", 1)[1]
        if p.exists():
            out.append(p)
    return out


def guessed_price(rec: dict) -> bool:
    """The price is a guess from other products (brand, group or category medians, similar sizes), not a
    price some shop asks for this model ('same model …', 'web search for …') nor one a person set."""
    how = str(rec.get("price_estimated") or "").strip()
    return bool(how) and not how.startswith(("same model", "web search", "reviewed"))


def payload(cfg: dict, rec: dict, row: dict, cats: dict[str, str]) -> tuple[dict, list[str]]:
    """WooCommerce product JSON for one export row; second value lists the unmapped taxonomy IDs."""
    tax_ids = list(dict.fromkeys([str(rec.get("taxonomy_id", "")).strip()] + _split(rec.get("extra_taxonomy_ids"))))
    tax_ids = [t for t in tax_ids if t and t not in (rec.get("_dropped_tax") or set())]
    wp_ids = list(dict.fromkeys(cats[t] for t in tax_ids if t in cats))
    missing = [t for t in tax_ids if t not in cats]
    meta = [{"key": k[len("Meta: "):], "value": str(v)} for k, v in row.items()
            if k.startswith("Meta: ") and str(v or "").strip()]
    data = {
        "name": row["Name"], "type": "simple", "status": "draft", "sku": row["SKU"],
        "regular_price": str(row.get("Regular price") or ""),
        "description": row.get("Description") or "", "short_description": row.get("Short description") or "",
        "catalog_visibility": "visible",
        "categories": [{"id": int(x)} for x in wp_ids],
        "meta_data": meta,
    }
    if str(rec.get("in_stock") or "").strip().lower() == "no":   # (20 Dec) the source says out of stock: so it is here
        data["stock_status"] = "outofstock"                      # (Edon Market: 257 items were created in stock)
    if str(row.get("Attribute 1 value(s)") or "").strip():
        data["attributes"] = [{"name": "برند", "options": [str(row["Attribute 1 value(s)"]).strip()],
                               "visible": True, "variation": False}]
    return data, missing


_BRANDS_KEPT: list | None = None                 # the site's brands, kept for the bulk send's next batches


BRANDS_MAX_AGE = 3600    # (26 Nov) the shared list of site brands: read again after an hour (a read takes ~11 min)


def _shared_brands(wc) -> list[dict] | None:
    """The site's brands from the list shared by this machine's processes (WC.list_brands(max_age)); a stand-in
    WC without that argument (tests) reads directly."""
    import inspect
    if "max_age" in inspect.signature(wc.list_brands).parameters:
        return wc.list_brands(max_age=BRANDS_MAX_AGE)
    return wc.list_brands()


class SiteBrands:
    """Brand terms on the site, matched by Persian or Latin name; missing ones are created once."""

    def __init__(self, wc: WC, dry_run: bool = False):
        self.wc, self.dry = wc, dry_run
        global _BRANDS_KEPT
        from . import wcbridge
        if _BRANDS_KEPT is not None and wcbridge.enabled() and not dry_run:
            # (15 Nov) one bulk process sends batch after batch: the ~7,800 brands (78 pages, ~2.5 min)
            # are read once, and brands made since are in the list (create_brand also finds a made one)
            self.terms, self.made = _BRANDS_KEPT, 0
            return
        try:
            self.terms = _shared_brands(wc) if wc.ok() else []
        except WCError as e:
            log.warning("site brands not read (%s): brand kept as an attribute only", e)
            self.terms = None
        if self.terms is not None and wcbridge.enabled() and not dry_run:
            _BRANDS_KEPT = self.terms
        self.made = 0

    @property
    def available(self) -> bool:
        return self.terms is not None

    def id_for(self, br: dict) -> tuple[int | None, bool]:
        from .brands_fa import match_site
        if not self.available or br.get("status") != "ok":
            return None, False
        t = match_site(self.terms, br.get("fa", ""), br.get("en", ""), br["display"], br.get("source", ""))
        if t:
            return t["id"], False
        if self.dry:
            return None, True
        t = self.wc.create_brand(br["display"])
        self.terms.append({"id": t["id"], "name": br["display"]})
        if hasattr(self.wc, "remember_brand"):
            self.wc.remember_brand({"id": t["id"], "name": br["display"]})
        self.made += 1
        log.info("brand created on the site: %s (#%s)", br["display"], t["id"])
        return t["id"], True


def _is_shop_name(name: str, shops: list[str], domain: str = "") -> bool:
    """'نید صنعت' for a needsanat.com page: the page's title was the site's name, not the product's."""
    from .normalize import norm_text
    n = norm_text(name)
    if not n:
        return True
    if any(n == norm_text(s) or (len(n) >= 4 and norm_text(s).startswith(n)) for s in shops if s):
        return True
    return len(n.split()) <= 2 and not any(ch.isdigit() for ch in n) and domain and \
        n.replace(" ", "").replace("\u200c", "") in {norm_text(s).replace(" ", "") for s in shops}


def remove(cfg: dict, run: str, urls: list[str], wc: WC | None = None) -> dict:
    """Take products out of a run for good: dropped on the review page (never exported or published
    again) and, if already on the site, moved to the WordPress trash."""
    from . import review as RV
    from .pipeline import run_dir
    d = run_dir(cfg, run)
    wc = wc or WC()
    done = _results(d)
    trashed, failed = [], []
    for u in urls:
        RV.save_decision(cfg, run, {"url": u, "action": "drop", "note": "removed"})
        rows = done[(done["source_url"] == u) & (done["product_id"].astype(str) != "")] if len(done) else done
        for _, r in rows.iterrows():
            pid = int(float(r["product_id"]))
            try:
                wc.trash_product(pid)
                trashed.append(pid)
            except WCError as e:
                if e.status == 404:
                    trashed.append(pid)
                else:
                    failed.append({"id": pid, "error": str(e)[:200]})
        if len(done):
            done.loc[done["source_url"] == u, ["action", "status", "error"]] = ["removed", "trash", "حذف شد"]
    if len(done):
        write_csv(done.reindex(columns=RESULT_COLS).fillna(""), d / RESULT_FILE)
    log.info("removed from %s: %d product(s), %d trashed on the site", run, len(urls), len(trashed))
    return {"removed": len(urls), "trashed": trashed, "failed": failed}


DROPS_FILE = "05_category_drops.csv"


def category_drops(d: Path) -> dict[str, set[str]]:
    """url -> taxonomy IDs taken away from that product by a person (or a repair): never sent again."""
    p = d / DROPS_FILE
    if not p.exists():
        return {}
    out: dict[str, set[str]] = {}
    for r in read_csv(p).to_dict("records"):
        out.setdefault(r["url"], set()).add(str(r["taxonomy_id"]))
    return out


def recategorize(cfg: dict, run: str, drops: list[dict], fallback: dict[str, str] | None = None,
                 wc: WC | None = None, dry_run: bool = True) -> dict:
    """drops: [{url, taxonomy_id}] -> that category is removed from the product, in the run (so a
    later publish does not add it back) and on the site (its other categories are kept; a product
    left with none gets `fallback[taxonomy_id]`, the parent category's WordPress ID)."""
    from .pipeline import run_dir
    d = run_dir(cfg, run)
    wc = wc or WC()
    cats = category_map()
    done = _results(d)
    pid_of = {r["source_url"]: int(float(r["product_id"])) for r in done.to_dict("records")
              if str(r.get("product_id") or "") and r.get("action") in ("created", "updated")}
    by_url: dict[str, set[str]] = {}
    for x in drops:
        by_url.setdefault(x["url"], set()).add(str(x["taxonomy_id"]))
    changed, failed, report = 0, [], []
    for url, taxes in by_url.items():
        pid = pid_of.get(url)
        if pid is None:
            continue
        rm = {int(cats[t]) for t in taxes if t in cats}
        try:
            cur = wc.get_product(pid)
            have = [c["id"] for c in cur.get("categories") or []]
            keep = [c for c in have if c not in rm]
            if not keep:
                keep = list(dict.fromkeys(int(fallback[t]) for t in taxes if fallback and fallback.get(t)))
            report.append({"id": pid, "name": cur.get("name"), "from": have, "to": keep})
            if not dry_run and keep != have and keep:
                wc.update_product(pid, {"categories": [{"id": c} for c in keep]})
                changed += 1
        except WCError as e:
            failed.append({"id": pid, "error": str(e)[:200]})
    if not dry_run:
        old = read_csv(d / DROPS_FILE) if (d / DROPS_FILE).exists() else pd.DataFrame(columns=["url", "taxonomy_id"])
        new = pd.DataFrame([{"url": u, "taxonomy_id": t} for u, ts in by_url.items() for t in ts])
        write_csv(pd.concat([old, new]).drop_duplicates(), d / DROPS_FILE)
    log.info("recategorize %s: %d product(s), %d changed%s", run, len(by_url), changed, " (dry run)" if dry_run else "")
    return {"products": len(by_url), "changed": changed, "failed": failed, "report": report}


def resync(cfg: dict, run: str, dry_run: bool = True, wc: WC | None = None, progress=None, stop=None) -> dict:
    """After the filter or the merge changed (new rules, second chance): the run's products on the
    site get the categories the run gives them now. Categories we sent before that no longer fit
    are taken away (a product left with none goes to its old category's parent); new categories
    and new products come with a normal publish (republish). Categories set by hand on the site
    (never sent by us) are never touched. The plan is written to 07_resync_plan.csv."""
    from .pipeline import export_rows, run_dir
    from .taxonomy import load_taxonomy
    d = run_dir(cfg, run)
    wc = wc or WC()
    cats = category_map()
    inv = {}
    for t, w in cats.items():
        inv.setdefault(int(w), t)
    parent_of, crumb_of = {}, {}
    tp = Path(cfg.get("taxonomy", {}).get("file") or "")
    if tp.exists():
        tx = load_taxonomy(tp)
        parent_of = dict(zip(tx["taxonomy_id"], tx["parent_id"]))
        crumb_of = dict(zip(tx["taxonomy_id"], tx["breadcrumb"]))

    def fitting_ancestor(tid: str, name: str) -> str:
        """The nearest category above `tid` the product really is (same filter rules): a corded
        Makita jigsaw out of 'اره عمود بر شارژی ماکیتا' goes up to 'اره عمود بر ماکیتا', not to
        'اره عمود بر شارژی'. '' when nothing above fits (a hacksaw under 'اره گردبر')."""
        from .rules import judge
        pt = parent_of.get(tid, "")
        while pt:
            cr = crumb_of.get(pt, "")
            if pt in cats and cr.count(">") >= 1:
                v = judge(cr, cr.split(">")[-1].strip(), {"name": name, "source_type": "iran"})
                if v["relevant"]:
                    return pt
            pt = parent_of.get(pt, "")
        return ""
    done = _results(d)
    # products an earlier resync put back to draft (no category fitted): their old categories are
    # still on the site, so the record keeps them (a later resync takes them away once a right
    # category is found) and the marker keeps the status they had (publish restores it)
    # a record that lost its product ID (an older publish wrote 'skipped' over it) is looked up
    # on the site by SKU, so the product is not forgotten there
    if len(done) and not dry_run and wc.ok():
        lost = done[(done["action"] == "skipped") & (done["product_id"].astype(str).str.strip() == "")]
        healed = 0
        for i, r in lost.iterrows():
            try:
                ex = wc.find_by_sku(r["sku"])
            except WCError:
                continue
            if ex:
                done.loc[i, ["action", "product_id", "status", "categories"]] = [
                    "updated", str(ex["id"]), ex.get("status", ""), ",".join(str(c["id"]) for c in ex.get("categories") or [])]
                healed += 1
        if healed:
            write_csv(done.reindex(columns=RESULT_COLS).fillna(""), d / RESULT_FILE)
            log.info("resync %s: %d product record(s) found again on the site by SKU", run, healed)
    pp = d / "07_resync_plan.csv"
    if len(done) and pp.exists():
        oldp = read_csv(pp)
        fixed_record = False
        if "to_draft" in oldp.columns:
            for x in oldp[oldp["to_draft"].astype(str) == "True"].to_dict("records"):
                m = done["sku"] == x["sku"]
                if m.any() and not str(done.loc[m, "categories"].iloc[0]).strip():
                    done.loc[m, "categories"] = ",".join(str(x.get("remove") or "").split())
                    if not str(done.loc[m, "error"].iloc[0]).startswith(PARKED):
                        done.loc[m, "error"] = f"{PARKED} {done.loc[m, 'status'].iloc[0]}"
                    done.loc[m, "status"] = "draft"
                    fixed_record = True
            if fixed_record:                             # kept even when this call is a plan only
                write_csv(done.reindex(columns=RESULT_COLS).fillna(""), d / RESULT_FILE)
    on_site = done[done["action"].isin(["created", "updated"]) & (done["product_id"].astype(str) != "")]
    from .merge_site import registry
    merged = registry(cfg)
    if merged:                                         # merged products keep the categories the merge gave them
        on_site = on_site[~on_site["sku"].isin(set(merged))]
    now: dict[str, set[int]] = {}
    for rec, row in export_rows(cfg, run):
        data, _ = payload(cfg, rec, row, cats)
        now[row["SKU"]] = {c["id"] for c in data["categories"]}
    plan = []
    for r in on_site.to_dict("records"):
        before = {int(x) for x in str(r.get("categories") or "").split(",") if x.strip().isdigit()}
        after = now.get(r["sku"], set())
        remove = sorted(before - after)
        add = sorted(after - before)
        fallback = []
        if not after and before:                          # out of the run now: the nearest category above that fits
            for w in before:
                pt = fitting_ancestor(inv.get(w, ""), str(r.get("name") or ""))
                if pt:
                    fallback.append(int(cats[pt]))
        if remove or add:
            # nothing fits any more: the product goes back to draft (kept, not deleted) for a look
            plan.append({"sku": r["sku"], "product_id": int(float(r["product_id"])), "name": r.get("name", ""),
                         "remove": " ".join(map(str, remove)), "add": " ".join(map(str, add)),
                         "fallback": " ".join(map(str, dict.fromkeys(fallback))), "in_run": bool(after),
                         "to_draft": bool(not after and before and not fallback)})
    write_csv(pd.DataFrame(plan, columns=["sku", "product_id", "name", "remove", "add", "fallback", "in_run", "to_draft"]),
              d / "07_resync_plan.csv")
    res = {"products_on_site": len(on_site), "to_change": len(plan),
           "lose_a_category": sum(1 for x in plan if x["remove"]), "gain_a_category": sum(1 for x in plan if x["add"]),
           "out_of_run": sum(1 for x in plan if not x["in_run"]), "to_draft": sum(1 for x in plan if x["to_draft"]),
           "changed": 0, "failed": []}
    if dry_run:
        log.info("resync %s (plan only): %s", run, res)
        return res
    lock = threading.Lock()

    def one(x):
        if stop and stop():
            return
        rm = {int(v) for v in x["remove"].split()}
        try:
            cur = wc.get_product(x["product_id"])
            have = [c["id"] for c in cur.get("categories") or []]
            keep = [c for c in have if c not in rm]
            data = {}
            if not keep:
                keep = [int(v) for v in x["add"].split()] or [int(v) for v in x["fallback"].split()] or have
                if x["to_draft"]:
                    data["status"] = "draft"
            if keep != have or data:
                wc.update_product(x["product_id"], {**data, "categories": [{"id": c} for c in keep]})
                with lock:
                    res["changed"] += 1
        except WCError as e:
            with lock:
                res["failed"].append({"id": x["product_id"], "error": str(e)[:200]})
    todo = [x for x in plan if x["remove"]]
    with ThreadPoolExecutor(max(1, int(cfg.get("publish", {}).get("workers", 6)))) as ex:
        for i, f in enumerate([ex.submit(one, x) for x in todo]):
            f.result()
            if progress:
                progress(i + 1, len(todo))
    # the record now holds what the site holds, so the next resync starts from here
    if len(done):
        for x in plan:
            m = done["sku"] == x["sku"]
            if x["to_draft"]:                    # parked: the site still has its old categories
                done.loc[m, "categories"] = ",".join(x["remove"].split())
                if not str(done.loc[m, "error"].iloc[0]).startswith(PARKED):
                    done.loc[m, "error"] = f"{PARKED} {done.loc[m, 'status'].iloc[0]}"
                done.loc[m, "status"] = "draft"
            else:
                done.loc[m, "categories"] = ",".join(str(c) for c in sorted(now.get(x["sku"], set())))
        write_csv(done.reindex(columns=RESULT_COLS).fillna(""), d / RESULT_FILE)
    log.info("resync %s: %s", run, {k: (v if k != "failed" else len(v)) for k, v in res.items()})
    return res


def _results(d: Path) -> pd.DataFrame:
    p = d / RESULT_FILE
    return read_csv(p) if p.exists() else pd.DataFrame(columns=RESULT_COLS)


def _save(d: Path, done: pd.DataFrame, new_rows: list[dict]) -> None:
    if not new_rows:
        return
    # a product already on the site that is skipped this time keeps its record (its ID and the
    # categories it has); only the reason is noted, so resync and later publishes still find it
    on = {}
    if len(done):
        for r in done.to_dict("records"):
            if str(r.get("product_id") or "").strip() and r.get("action") in ("created", "updated"):
                on[r["sku"]] = r
    rows = []
    for r in new_rows:
        if r.get("action") in ("skipped", "error") and r["sku"] in on:
            r = {**on[r["sku"]], "error": r.get("error", "")}
        rows.append(r)
    df = pd.concat([done, pd.DataFrame(rows)], ignore_index=True)
    df = df.drop_duplicates("sku", keep="last").reindex(columns=RESULT_COLS).fillna("")
    write_csv(df, d / RESULT_FILE)


PHOTO_HELD = "05_photo_held.csv"


def _paid_photo_fixes(cfg: dict, run: str, d, items: list, explicit: bool = False, checked: bool = False) -> list:
    """Products whose photo still needs the paid image model (left for publishing by the image step)
    get it now, only these, and are built again with the new photo.
    (18 Nov) images.defer_check: the photo check itself (and the free fixes, the search) is done here, for
    the products being sent only. images.paid_fix_at_publish false: no paid edit at all; a product whose
    photo still needs one is held back (not sent, listed in 05_photo_held.csv) unless it was asked for by
    SKU (explicit), the owner's own pick.
    (25 Nov) checked: tools/presend.py did the photo check for this batch just before: not again."""
    from .pipeline import export_rows
    ic = cfg.get("images", {})
    urls = {rec.get("url") for rec, _ in items}
    if ic.get("defer_check") and urls and not checked:
        from .aiphotos import fix_photos
        try:
            log.info("publish %s: photo check for %d product(s) first", run, len(urls))
            fix_photos(cfg, run, paid=False, only=urls)
        except Exception as e:                           # noqa: BLE001 - the products go with the photos they have
            log.warning("publish %s: photo check failed (%s)", run, e)
    p = d / "05_images.csv"
    im = read_csv(p) if p.exists() else pd.DataFrame(columns=["url", "notes"])
    pending = set(im.loc[im["notes"].astype(str).str.contains("paid_fix_pending"), "url"]) if "notes" in im else set()
    want = urls & pending
    held = set()
    if want and not explicit and not ic.get("paid_fix_at_publish", True):
        held, want = want, set()
        rows = [{"url": rec.get("url"), "sku": row.get("SKU"), "name": row.get("Name"),
                 "time": time.strftime("%Y-%m-%d %H:%M")} for rec, row in items if rec.get("url") in held]
        hp = d / PHOTO_HELD
        old = read_csv(hp) if hp.exists() else pd.DataFrame(columns=["url", "sku", "name", "time"])
        write_csv(pd.concat([old[~old["url"].isin(held)], pd.DataFrame(rows)], ignore_index=True), hp)
        log.info("publish %s: %d product(s) held back, their photo needs the paid model (05_photo_held.csv)",
                 run, len(held))
    dp = d / "05_descriptions.csv"
    templ = set()
    if dp.exists():                                      # the model writes only for the products sent
        dd = read_csv(dp)
        last = dd.drop_duplicates("url", keep="last")
        templ = set(last.loc[last["method"] == "template", "url"]) & urls
    if not want and not templ:
        return [x for x in items if x[0].get("url") not in held]
    if templ:
        from .describe import step_describe
        try:
            log.info("publish %s: descriptions for %d product(s) first", run, len(templ))
            step_describe(cfg, run, only=templ)
        except Exception as e:                           # noqa: BLE001 - the template text stays
            log.warning("publish %s: descriptions failed (%s)", run, e)
    if want:
        from .aiphotos import fix_photos
        try:
            log.info("publish %s: paid photo fix for %d product(s) first", run, len(want))
            fix_photos(cfg, run, paid=True, only=want)
        except Exception as e:                           # noqa: BLE001 - the product goes with the photo it has
            log.warning("publish %s: paid photo fix failed (%s)", run, e)
    items = [x for x in items if x[0].get("url") not in held]
    skus = [row["SKU"] for _, row in items]
    fresh = {row["SKU"]: (rec, row) for rec, row in export_rows(cfg, run)}
    return [fresh.get(s, x) for s, x in zip(skus, items)]


def presend(cfg: dict, run: str) -> dict:
    """(25 Nov) The photo work of publishing (check, free fixes, search, held list, model texts), done ahead
    on the crawler for the products publishing would send now (tools/presend.py). Nothing is sent."""
    from .llm import require_credit
    from .pipeline import export_rows, run_dir
    require_credit("آماده‌سازی " + run)
    d = run_dir(cfg, run)
    items = export_rows(cfg, run)
    done = _results(d)
    sent = set(done.loc[done["action"].isin(["created", "updated"]), "sku"]) if len(done) else set()
    items = [x for x in items if x[1]["SKU"] not in sent]
    if items:
        items = _paid_photo_fixes(cfg, run, d, items)
    return {"items": len(items)}


def prepare(cfg: dict, run: str, wc: WC | None = None) -> dict:
    """(5 Nov, speed) What publishing does before the first product, done ahead while the batch before is
    being sent: the brands' Persian names, the model descriptions and the paid photo fixes. Nothing is sent."""
    from .llm import require_credit
    from .pipeline import export_rows, run_dir
    require_credit("آماده‌سازی " + run)
    d = run_dir(cfg, run)
    items = export_rows(cfg, run)
    if not items:
        return {"items": 0}
    if any((rec.get("_brand") or {}).get("status") == "missing" for rec, _ in items):
        from . import brands_fa as BF
        with BRANDS_LOCK:                                # the shared brands table (brands_fa.csv)
            BF.build(cfg, [rec for rec, _ in items], wc=wc or WC())
        items = export_rows(cfg, run)
    done = _results(d)
    sent = set(done.loc[done["action"].isin(["created", "updated"]), "sku"]) if len(done) else set()
    items = [x for x in items if x[1]["SKU"] not in sent]
    made = 0
    if items:
        _paid_photo_fixes(cfg, run, d, items)
        items = [x for x in export_rows(cfg, run) if x[1]["SKU"] not in sent]
        # the new brands are made on the site now too (5 Nov: 296 brands at ~5 s each held batch 23 for 25 min)
        # (25 Nov) the ~7,800 site brands are read OUTSIDE the lock: read inside, nine lanes and the senders
        # queued behind one lane's 78-page read for an hour. A brand made meanwhile by another process is
        # found again by create_brand (term_exists), so a slightly old list makes no second brand.
        brands = SiteBrands(wc or WC())
        with BRANDS_LOCK:                                # two batches must not make the same brand twice
            seen = set()
            for rec, _ in items:
                br = rec.get("_brand") or {}
                if br.get("status") == "ok" and br.get("display") and br["display"] not in seen:
                    seen.add(br["display"])
                    try:
                        made += int(brands.id_for(br)[1])
                    except Exception as e:               # noqa: BLE001 - publishing makes it later
                        log.info("prepare %s: brand %s not made (%s)", run, br.get("display"), e)
    return {"items": len(items), "brands_made": made}


def _publish_workers(cfg: dict, hour: int | None = None) -> int:
    """More products at a time at night (00-08 Tehran), when the shop has few visitors (5 Nov)."""
    pc = cfg.get("publish", {})
    if hour is None:
        import datetime as dt
        hour = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3, minutes=30)).hour
    n = pc.get("night_workers") if 0 <= hour < 8 and pc.get("night_workers") else pc.get("workers", 6)
    return max(1, int(n))


def publish(cfg: dict, run: str, limit: int = 3, skus: list[str] | None = None, dry_run: bool = False,
            republish: bool = False, wc: WC | None = None, progress=None, stop=None, keep_draft: bool = False,
            workers: int = 0, photos_done: bool = False) -> dict:
    """Send up to `limit` products of a run (the ones not yet sent first; `skus` picks exact ones).
    dry_run: build and check every payload, upload nothing.
    photos_done: tools/presend.py did the photo check ahead (25 Nov): not again here."""
    from .pipeline import export_rows, run_dir
    d = run_dir(cfg, run)
    items = export_rows(cfg, run)
    if not items:
        raise ValueError("این اجرا محصول تازه‌ی قیمت‌دار ندارد (مرحله‌ی «ادغام» را ببینید).")
    wc = wc or WC()
    if not dry_run and not wc.ok():
        raise ValueError("WC_URL / WC_KEY / WC_SECRET روی سرور تنظیم نشده")
    if not dry_run:
        from .llm import require_credit
        require_credit("ارسال " + run)                  # no product goes with a template text for want of credit
    if not dry_run and any((rec.get("_brand") or {}).get("status") == "missing" for rec, _ in items):
        # the brands step was not run for this batch: 83 of 87 were skipped for it on 29 Oct.
        # It names the new brands now (shops get none) and the products are built again.
        from . import brands_fa as BF
        try:
            log.info("publish %s: brands not in the table yet, building them first", run)
            BF.build(cfg, [rec for rec, _ in items], wc=wc)
            items = export_rows(cfg, run)
        except Exception as e:                           # noqa: BLE001 - those products are skipped as before
            log.warning("publish %s: brands not built (%s)", run, e)
    cats = category_map()
    if not cats:
        raise ValueError("نگاشت دسته‌های وردپرس (wp_categories.csv) پیدا نشد")
    done = _results(d)
    sent = set(done.loc[done["action"].isin(["created", "updated"]), "sku"]) if len(done) else set()
    if skus:
        want = set(skus)
        items = [x for x in items if x[1]["SKU"] in want]
    elif not republish:
        items = [x for x in items if x[1]["SKU"] not in sent]
    items = items[:max(int(limit or 0), 0)] if limit else items
    if not dry_run and items:
        items = _paid_photo_fixes(cfg, run, d, items, explicit=bool(skus), checked=photos_done)
    log.info("publish %s: %d product(s)%s", run, len(items), " (dry run)" if dry_run else "")
    specs = {}
    if not dry_run and items and cfg.get("publish", {}).get("spec_table", True):
        # the «ویژگی‌ها» list becomes rows of the spec table (the shop, 1 Nov); turned once per list
        from . import specs as SP
        from .config import secret
        from .costs import add as add_cost
        try:
            specs, usd, calls = SP.prefetch(cfg["_data_dir"], [(r["Name"], r.get("Description") or "") for _, r in items],
                                            secret("OPENROUTER_API_KEY"))
            if calls:
                add_cost(d, "spec_table", calls, usd, f"feature lists turned into spec rows: {calls}")
        except Exception as e:                           # noqa: BLE001 - the products keep their lists
            log.warning("publish %s: spec rows not made (%s)", run, e)

    brands = SiteBrands(wc, dry_run) if (wc.ok() or not dry_run) else None
    if brands is not None and not brands.available:
        log.warning("the site has no WooCommerce Brands endpoint: brand kept as an attribute only")
    known = {}                                       # SKU -> (product id, had photos) from earlier publishes
    parked = {}                                      # SKU -> status it had before resync parked it in draft
    prev = {r["sku"]: r for r in done.to_dict("records")
            if r.get("action") in ("created", "updated") and str(r.get("product_id") or "").strip()} if len(done) else {}
    if len(done):
        for r in done.to_dict("records"):
            if str(r.get("error") or "").startswith(PARKED):
                parked[r["sku"]] = str(r["error"])[len(PARKED):].strip()
    if len(done):
        for r in done.to_dict("records"):
            pid = str(r.get("product_id") or "").replace(".0", "")
            if pid and r.get("action") in ("created", "updated"):
                known[r["sku"]] = (int(pid), str(r.get("images") or "0") not in ("0", ""))

    # 1. checks and brand terms, one after the other (cheap; a new brand is created exactly once)
    dropped_of: dict[str, set] = {}                  # SKU -> taxonomy IDs found wrong for it
    out, counts, work = [], {"created": 0, "updated": 0, "skipped": 0, "error": 0, "checked": 0}, []
    from .merge_site import registry
    merged = registry(cfg)                            # products merged on the site: never undone here
    from . import pricelist as PL
    plist = PL.load_index(cfg)
    if plist:
        from .fx import today_rate
        prate = float(today_rate(cfg)["usd_rate_toman"])
    for rec, row in items:
        data, missing = payload(cfg, rec, row, cats)
        lp = PL.list_price(cfg, data["name"], data.get("sku", ""), plist) if plist and not rec.get("_no_price") else None
        if rec.get("_no_price"):                         # (8 Dec) no price, no stock: the seller's list sets them
            data["regular_price"] = ""
            data.pop("sale_price", None)
            data.pop("stock_status", None)
            data["meta_data"] = [m for m in data["meta_data"] if m["key"] not in
                                 ("_caravan_price_usd", "_caravan_price_toman", "_caravan_price_estimated",
                                  "_caravan_price_check", "_caravan_price_date", "_caravan_usd_rate")]
        if lp:                                           # the supplier's list price, locked (pricelist.py)
            data["regular_price"] = f"{lp['toman'] / prate:.4f}"
            data["meta_data"] = [m for m in data["meta_data"] if m["key"] not in
                                 ("_caravan_price_toman", "_caravan_price_estimated", "_caravan_price_lock")] \
                + [m for m in PL.lock_meta(lp["run"], lp["toman"], lp.get("date", "")) if m["key"] != "_caravan_price_date"]
            rec = {**rec, "price_check": ""}             # a list price is never 'doubtful'
        elif guessed_price(rec) and cfg.get("publish", {}).get("guessed_price_out_of_stock", False):
            # (6 Nov) optional: a price guessed from similar products shown but not orderable. Off: the owner
            # publishes everything and lets the market's feedback correct it
            data["stock_status"] = "outofstock"

        if cfg.get("publish", {}).get("spec_table", True):
            from .specs import apply as spec_apply
            data = spec_apply(data, specs or {})
        if cfg.get("publish", {}).get("banned_words", True):
            from .banned import clean_payload                # (26 Dec, SEO) no banned words in name / attributes
            data = clean_payload(data)
        m = merged.get(row["SKU"])
        if m and m.get("role") == "dup":              # a hidden duplicate of another product: not sent again
            out.append({"sku": row["SKU"], "name": row["Name"], "action": "skipped", "product_id": m.get("product_id", ""),
                        "error": f"ادغام‌شده در محصول {m.get('keep_id')}", "source_url": rec.get("url", ""),
                        "published_at": time.strftime("%Y-%m-%d %H:%M")})
            counts["skipped"] += 1
            continue
        if m and m.get("role") == "keep":             # the merged title, price and categories stay
            data["name"] = m.get("name") or data["name"]
            data["regular_price"] = m.get("price_usd") or data["regular_price"]
            ids = {c["id"] for c in data["categories"]} | {int(x) for x in str(m.get("categories") or "").split(",")
                                                          if x.strip().isdigit()}
            data["categories"] = [{"id": c} for c in sorted(ids)]
        files = local_images(cfg, row.get("Images"))
        br = rec.get("_brand") or {}
        res = {"sku": row["SKU"], "name": row["Name"], "price": data["regular_price"], "brand": br.get("display", ""),
               "categories": ",".join(str(c["id"]) for c in data["categories"]),
               "source_url": rec.get("url", ""), "published_at": time.strftime("%Y-%m-%d %H:%M"),
               "images": len(files), "status": "", "product_id": "", "edit_url": "", "error": ""}
        problems = []
        if not data["categories"]:
            problems.append(f"دسته‌ی وردپرس برای شناسه‌ی {', '.join(missing) or '؟'} پیدا نشد")
        if not data["regular_price"] and not rec.get("_no_price"):
            problems.append("بدون قیمت دلاری")
        doubt = ""
        if str(rec.get("price_check") or "").startswith("suspicious"):
            doubt = "قیمت مشکوک (" + rec["price_check"].replace("suspicious: ", "") + ")"
            if row["SKU"] in known:                  # on the site already: its price is not touched
                problems.append(doubt + " — در صفحه‌ی بازبینی قیمت را تأیید کنید")
        shops = [x.strip() for x in str(rec.get("sellers") or rec.get("seller_name") or "").split(" | ") if x.strip()]
        bare = row["Name"].split(" برند ")[0].strip()
        if _is_shop_name(bare, shops, str(rec.get("source_domain") or "")):
            problems.append("نام محصول اسم فروشگاه است (عنوان صفحه درست خوانده نشد)")
        if br.get("status") == "missing":
            problems.append(f"برند «{br.get('source')}» هنوز در جدول برندها نیست")
        if problems:
            res.update(action="skipped", error=" · ".join(problems))
            counts["skipped"] += 1
            log.warning("publish skip %s: %s", row["SKU"], res["error"])
            out.append(res)
            continue
        if missing:
            res["error"] = f"دسته‌های بدون نگاشت حذف شدند: {', '.join(missing)}"
        if doubt and cfg.get("publish", {}).get("doubtful_publish", True):
            # (6 Nov, the owner) a price the detective's search could not settle goes out with the others;
            # the market's feedback (orders, the Torob check) corrects it. It is marked for the Torob check.
            data["meta_data"] = data["meta_data"] + [{"key": "_caravan_price_doubt", "value": doubt[:200]}]
            res["error"] = " · ".join(x for x in ("قیمت نامطمئن (منتشر می‌شود): " + doubt, res["error"]) if x)
        elif doubt:
            # a new product with a doubtful price goes to the site as 'pending review' (در انتظار
            # بررسی): it is checked there with the other new products, price fixed in place, and the
            # bulk 'publish all' leaves it alone
            data["status"] = "pending"
            res["error"] = " · ".join(x for x in (doubt + " — در وردپرس «در انتظار بررسی»", res["error"]) if x)
        try:
            if brands is not None:
                with BRANDS_LOCK:                        # (9 Nov) a prepare may be making brands right now
                    bid, new_brand = brands.id_for(br)
                if bid:
                    data["brands"] = [{"id": int(bid)}]   # the product schema validates objects, not bare IDs
                if new_brand:
                    res["brand"] += " (تازه)"
        except (WCError, OSError) as e:
            res.update(action="error", error=str(e)[:400])
            counts["error"] += 1
            out.append(res)
            if isinstance(e, WCError) and e.status in (401, 403):
                log.warning("publish stopped: the site refused the key (%s)", e.status)
                work = []
                break
            continue
        if dry_run:
            res.update(action="checked", status="draft")
            counts["checked"] += 1
            out.append(res)
            continue
        dropped_of[row["SKU"]] = set(rec.get("_dropped_tax") or set())
        # what the site would receive; a product on the site with the same content is not sent again
        # (every update is heavy work for WordPress: a re-run must not touch a thousand products)
        h = hashlib.sha1(json.dumps({k: v for k, v in data.items() if k not in ("images", "status")},
                                    sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]
        res["payload_hash"] = h
        old = prev.get(row["SKU"])
        if old and old.get("payload_hash") == h and row["SKU"] not in parked and not dropped_of[row["SKU"]] \
                and not skus:                            # products asked for by SKU are always sent
            counts["unchanged"] = counts.get("unchanged", 0) + 1
            continue
        work.append((row, data, files, res))

    # 2. photos + product, several products at the same time
    lock, halt = threading.Lock(), threading.Event()
    workers = int(workers) if workers else _publish_workers(cfg)   # (5 Nov) a person's number for a load test
    state = {"n": 0, "since_save": 0}

    pause = float(cfg.get("publish", {}).get("pause_seconds", 0.5))
    slow = float(cfg.get("publish", {}).get("slow_seconds", 25))
    busy = {"wait": 0.0}

    def send(row, data, files, res):
        if halt.is_set() or (stop and stop()):
            return None
        if pause or busy["wait"]:
            time.sleep(pause + busy["wait"])             # a breath between products for the shop's server
        t0 = time.time()
        try:
            return _send(row, data, files, res)
        finally:                                         # the shop answers slowly: give it room, then speed up again
            took = time.time() - t0
            busy["wait"] = min(30.0, busy["wait"] + 5) if took > slow else max(0.0, busy["wait"] - 1)

    def _send(row, data, files, res):
        sku = row["SKU"]
        ex = None
        try:
            pid, had_photos = known.get(sku, (None, False))
            if files and not had_photos and wc.can_upload():
                data["images"] = [{"id": wc.upload_media(f, f"{sku.lower()}-{n}{f.suffix}", alt=row["Name"])["id"]}
                                  for n, f in enumerate(files, 1)]
            elif files and not had_photos:
                data["images"] = [{"src": u.strip()} for u in str(row.get("Images") or "").split(",") if u.strip()]
            p = None
            if pid is None:
                try:
                    p = wc.create_product(data)
                    res["action"] = "created"
                except WCError as e:
                    # the SKU is on the site already (an earlier run, or a create whose answer was lost
                    # when the connection dropped): find it and update it instead of making a duplicate
                    if e.status not in (None, 400, 500, 502, 503, 504):
                        raise
                    ex = wc.find_by_sku(sku)
                    if ex is None:
                        if e.status == 400:
                            raise
                        p = wc.create_product(data)          # nothing was made: try once more
                        res["action"] = "created"
                    else:
                        pid = ex["id"]
                        if ex.get("images"):
                            data.pop("images", None)
            if p is None:
                status = data.pop("status", None)             # never un-publish a product someone published
                if parked.get(sku) == "publish" and data.get("categories") and not keep_draft:
                    data["status"] = "publish"                    # parked for want of a category: it has one now
                try:
                    # the product may sit in categories of another run (or ones set by hand): the new
                    # categories are added to them, never put in their place
                    cur = ex if (ex and ex.get("id") == pid) else wc.get_product(pid)
                    # categories found wrong for this product (05_category_drops) never stay on it
                    wrong = {int(cats[t]) for t in dropped_of.get(sku, set()) if t in cats}
                    have = [c["id"] for c in cur.get("categories") or [] if c["id"] not in wrong]
                    new = [c["id"] for c in data.get("categories") or []]
                    data["categories"] = [{"id": i} for i in dict.fromkeys(have + new)]
                    if price_locked(cur):                 # price from the supplier's list: kept
                        data.pop("regular_price", None)
                        data.pop("sale_price", None)
                    elif live_price_jump(cur, data):
                        # (7 Nov) a live product's price is not swapped for one 3x lower or higher by a
                        # crawl (fuse #143025: 291,600 -> 2,700 toman from a 'from' price); kept, and marked
                        log.warning("publish %s: live price %s kept (new %s is a jump)", sku,
                                    cur.get("regular_price"), data.get("regular_price"))
                        data.pop("regular_price", None)
                        data.pop("sale_price", None)
                        data["meta_data"] = [m for m in data.get("meta_data") or []
                                             if m.get("key") not in ("_caravan_price_usd", "_caravan_usd_rate")] + [
                            {"key": "_caravan_price_doubt", "value": f"new price {data.pop('_jump', '')} not applied"}]
                    p = wc.update_product(pid, data)
                    res["action"] = "updated"
                except WCError as e:
                    if e.status != 404:
                        raise
                    log.info("publish %s: product #%s was deleted on the site, made again", sku, pid)
                    data["status"] = status or "draft"
                    if files and "images" not in data and wc.can_upload():
                        data["images"] = [{"id": wc.upload_media(f, f"{sku.lower()}-{n}{f.suffix}", alt=row["Name"])["id"]}
                                          for n, f in enumerate(files, 1)]
                    p = wc.create_product(data)
                    res["action"] = "created"
            res.update(product_id=p.get("id", ""), status=p.get("status", ""),
                       edit_url=f"{wc.base}/wp-admin/post.php?post={p.get('id')}&action=edit",
                       images=len(p.get("images") or []) or res["images"])
            log.info("publish %s %s -> #%s (%s)", res["action"], sku, res["product_id"], res["status"])
        except (WCError, OSError) as e:
            res.update(action="error", error=str(e)[:400])
            prev = done[done["sku"] == sku] if len(done) else done
            if len(prev) and str(prev.iloc[-1].get("product_id") or ""):
                res.update(product_id=prev.iloc[-1]["product_id"], edit_url=prev.iloc[-1]["edit_url"],
                           status=prev.iloc[-1]["status"])
            log.warning("publish error %s: %s", sku, e)
            if isinstance(e, WCError) and e.status in (401, 403):
                log.warning("publish stopped: the site refused the key (%s)", e.status)
                halt.set()
        with lock:
            out.append(res)
            counts[res["action"]] += 1
            state["n"] += 1
            state["since_save"] += 1
            if progress:
                progress(state["n"], len(work))
            if state["since_save"] >= 20:                     # a restart mid-way loses at most 20 rows
                _save(d, done, [x for x in out if x["action"] != "checked"])
                state["since_save"] = 0
        return res

    if work:
        log.info("publish: %d product(s) to the site, %d at a time", len(work), workers)
        with ThreadPoolExecutor(workers) as ex:
            for f in [ex.submit(send, *w) for w in work]:
                f.result()
    if progress:
        progress(len(work), len(work))
    if dry_run:
        write_csv(pd.DataFrame(out).reindex(columns=RESULT_COLS).fillna(""), d / "07_publish_check.csv")
    else:
        _save(d, done, out)
    log.info("publish %s done: %s", run, counts)
    return {"counts": counts, "rows": out}


def results(cfg: dict, run: str) -> list[dict]:
    from .pipeline import run_dir
    return _results(run_dir(cfg, run)).to_dict("records")


def set_status(cfg: dict, run: str, status: str = "publish", skus: list[str] | None = None,
               wc: WC | None = None, progress=None, stop=None, force: bool = False, workers: int = 0) -> dict:
    """Publish (or return to draft) every product of a run that is on the site, 50 per request.
    Publishing never takes along what waits for a person (a doubtful price, a product parked for
    want of a category), with or without a SKU list: on 28 Oct a SKU list published 86 doubtful
    prices. force=True publishes them anyway (a person checked them)."""
    from .pipeline import run_dir
    if status not in ("publish", "draft", "pending", "private"):
        raise ValueError("bad status")
    wc = wc or WC()
    if not wc.ok():
        raise ValueError("WC_URL / WC_KEY / WC_SECRET روی سرور تنظیم نشده")
    d = run_dir(cfg, run)
    done = _results(d)
    on_site = done[(done["product_id"].astype(str) != "") & done["action"].isin(["created", "updated"])]
    if skus:
        on_site = on_site[on_site["sku"].isin(skus)]
    if status == "publish" and not force:
        # publishing leaves out what waits for a person: a doubtful price (pending review) and
        # products parked in draft for want of a category
        err = on_site["error"].astype(str)
        held = err.str.startswith(PARKED)
        if not cfg.get("publish", {}).get("doubtful_publish", True):     # (6 Nov) on: doubtful prices go out too
            held = held | err.str.startswith("قیمت مشکوک") | (on_site["status"] == "pending")
        if held.any():
            log.info("status publish: %d product(s) left as they are (doubtful price / no category)", int(held.sum()))
        on_site = on_site[~held]
        absurd = absurd_prices(cfg, on_site)
        if absurd.any():
            log.warning("status publish: %d product(s) left as they are: final price above %s toman (unit error?)",
                        int(absurd.sum()), f"{_max_publish_toman(cfg):,.0f}")
        on_site = on_site[~absurd]
    ids = [int(float(x)) for x in on_site["product_id"]]
    log.info("status %s: %d product(s) of %s", status, len(ids), run)
    changed, failed = {}, []
    chunks = [ids[i:i + 50] for i in range(0, len(ids), 50)]
    done_n = [0]
    lock = threading.Lock()

    def one(chunk: list[int]) -> None:
        if stop and stop():
            return
        try:
            j = wc.batch_update([{"id": i, "status": status} for i in chunk])
        except WCError as e:
            with lock:
                failed.extend({"id": i, "error": str(e)[:200]} for i in chunk)
            log.warning("status batch failed: %s", e)
            return
        with lock:
            for p in j.get("update") or []:
                if p.get("error"):
                    failed.append({"id": p.get("id"), "error": str(p["error"].get("message", p["error"]))[:200]})
                else:
                    changed[int(p["id"])] = p.get("status", "")
            done_n[0] += len(chunk)
            if progress:
                progress(done_n[0], len(ids))
    # (14 Nov, owner: faster) several requests of 50 side by side; 1 = the old one-at-a-time
    n = max(1, int(workers or cfg.get("publish", {}).get("status_workers", 4)))
    if n == 1:
        for c in chunks:
            one(c)
    else:
        with ThreadPoolExecutor(n) as ex:
            list(ex.map(one, chunks))
    if changed:
        df = done.copy()
        pid = df["product_id"].astype(str).str.replace(r"\.0$", "", regex=True)
        for i, st in changed.items():
            df.loc[pid == str(i), "status"] = st
        write_csv(df.reindex(columns=RESULT_COLS).fillna(""), d / RESULT_FILE)
    res = {"requested": len(ids), "changed": len(changed), "failed": failed[:20]}
    log.info("status %s done: %s", status, {k: (v if k != "failed" else len(failed)) for k, v in res.items()})
    return res


def _max_publish_toman(cfg: dict) -> float:
    return float(cfg.get("publish", {}).get("max_publish_toman", 2_000_000_000))


def absurd_prices(cfg: dict, rows: pd.DataFrame) -> pd.Series:
    """(14 Nov) A product whose final price would be absurd is never published: a toman price stored as dollars
    showed laser markers at 8 billion toman. 07_published.csv keeps the dollar price that was sent; the site
    multiplies it by its rate. Rows with no price or no rate are let through (the old behaviour)."""
    if rows.empty or "price" not in rows:
        return pd.Series(False, index=rows.index)
    try:
        from .pipeline import _send_rate
        rate = float((_send_rate(cfg) or {}).get("usd_rate_toman") or 0)
    except Exception:                                    # noqa: BLE001 - no rate: no check
        rate = 0.0
    if rate <= 0:
        return pd.Series(False, index=rows.index)
    usd = pd.to_numeric(rows["price"], errors="coerce").fillna(0.0)
    return usd * rate > _max_publish_toman(cfg)


def live_price_jump(cur: dict, data: dict, factor: float = 3.0) -> bool:
    """A published product with a price, and the new price 3x lower or higher than it. Prices are sent in
    dollars (the site turns them into toman and the API reads back toman), so the old one is the product's
    _caravan_price_usd meta, never its regular_price."""
    if (cur or {}).get("status") != "publish" or "regular_price" not in data:
        return False
    old = next((m.get("value") for m in cur.get("meta_data") or [] if m.get("key") == "_caravan_price_usd"), None)
    try:
        old, new = float(old or 0), float(data.get("regular_price") or 0)
    except (TypeError, ValueError):
        return False
    if old <= 0 or new <= 0:
        return False
    if new < old / factor or new > old * factor:
        data["_jump"] = f"{new:g} usd (was {old:g})"
        return True
    return False
