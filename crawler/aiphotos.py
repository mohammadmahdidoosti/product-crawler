"""After the image step: every photo is checked by a vision model, and the photos still carrying an
advert, phone number, web address or another shop's logo (or a busy background) are fixed:

  1. a product that also has a clean photo simply drops the bad one (free);
  2. otherwise a free fix is tried (crawler.freefix: cut-out, white fill or LaMa, strictly checked),
     then the bad photo is edited by an image model (Qwen Image Turbo, then the fallbacks);
  3. if both refuse, a clean photo of the same product is looked for (image search) and checked;
  4. what still fails is left as it is and listed for review.
AI-edited photos are saved next to the originals (ai<k>_<n>.webp); the originals are kept so the
review page can switch back. 05_vision.csv keeps every check; 05_images.csv is updated.
"""
from __future__ import annotations

import io
import re
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
from PIL import Image

from .config import run_dir, secret
from .io import read_csv, write_csv

log = logging.getLogger(__name__)
VIS_COLS = ["url", "file", "overlay_text", "shop_logo", "white_background", "product_whole", "matches_name", "note",
            "cost", "error", "found_ok"]


def _bad(v: dict, busy: bool) -> bool:
    if v.get("_error"):
        return False
    if v.get("found_ok") is False:                 # a searched photo the strict check is not sure of
        return True
    return v.get("overlay_text") is True or v.get("shop_logo") is True or (busy and v.get("white_background") is False)


def worth_editing(v: dict) -> bool:
    """A paid edit removes marks from a photo of the product; it cannot make a product appear in a
    placeholder ('no image'), a factory or a spec table (both models were paid for one on 29 Oct)."""
    note = str(v.get("note") or "").lower()
    if v.get("matches_name") is False or "placeholder" in note or "no product" in note:
        return False
    return v.get("product_whole") is not False or v.get("matches_name") is True


def best_photo(files: list[str], verdict: dict) -> str:
    """Of a product's photos (all bad), the one worth the one paid fix: it is the product, the whole of
    it, on a plain background, with the fewest marks; on a tie the shop's own first photo. (Sharpness
    is not compared: every photo is already made 1000x1000 by the image step.)"""
    def rank(f):
        v = verdict.get(f) or {}
        return (v.get("matches_name") is not False, v.get("product_whole") is True,
                v.get("white_background") is True,
                -(int(v.get("overlay_text") is True) + int(v.get("shop_logo") is True)),
                -files.index(f))
    return max(files, key=rank)


def image_query(p: dict) -> str:
    """'دریل رونیکس 2513T' finds the maker's clean photo more often than a shop's whole title."""
    from .pipeline import _codes
    name = str(p.get("name_fa") or p.get("name") or "")
    codes = [c for c in _codes(name) if re.search(r"\d", c) and re.search(r"[a-z]", c)]
    brand = str(p.get("brand") or "").split("/")[0].strip()
    if codes and brand:
        return f"{name.split()[0]} {brand} {codes[0]}"
    return name


def _host(u: str) -> str:
    m = re.match(r"https?://(?:www\.)?([^/:]+)", str(u or ""))
    return m.group(1).lower() if m else ""


def _candidates(cfg: dict, f, p: dict, per: int, skip_hosts: set | None = None):
    """Photos to try, cheapest first: the other shops' photos of the same product (merged rows: no
    search, nothing to pay), then an image search by kind + brand + model code, then by full name.
    A search hit from the product's own shop or from a shop whose photos are mostly bad is not tried
    (2 Nov: on 90 held products this found a clean photo for 16 that the plain search had missed)."""
    import json as _j
    try:
        own = [u for u in _j.loads(p.get("image_urls") or "[]") if isinstance(u, str)]
    except ValueError:
        own = []
    seen = set(own[:per])
    for u in own[per:]:
        seen.add(u)
        yield u, False
    from .images import search_images
    q = image_query(p)
    for qq in dict.fromkeys([q, str(p.get("name") or "")]):
        hits = search_images(cfg, f, {**p, "image_query": qq}, n=int(cfg.get("images", {}).get("search_hits", 10)))
        own_host = _host(p.get("url"))
        for u in hits:
            h = _host(u)
            if h == own_host or (skip_hosts and h in skip_hosts):
                continue
            if u not in seen:
                seen.add(u)
                yield u, True
        if hits:                                      # the full-name search only when the short one found nothing
            break


def fix_photos(cfg: dict, run: str, paid: bool = True, only: set | None = None) -> dict:
    """paid=False: check, free fixes and search only; a product that still needs the image model is
    marked paid_fix_pending and is fixed when it is published (batch 7: 41 of 46 paid edits went to
    products dropped on review). only: the product urls to work on (None = all)."""
    do_paid = paid                                # 'paid' is reused as a loop name further down
    from .enhance import edit, source_photo
    from .images import download, make, product_key, search_images
    from .vision import ASK_FOUND, check, found_ok
    ic = cfg.get("images", {})
    key = secret("OPENROUTER_API_KEY")
    if not key or not ic.get("ai_fix", True):
        log.info("photo check: off (no OPENROUTER_API_KEY or images.ai_fix false)")
        return {}
    d = run_dir(cfg, run)
    p = d / "05_images.csv"
    if not p.exists():
        return {}
    im = read_csv(p)
    for c in ("originals",):
        if c not in im.columns:
            im[c] = ""
    new = {r["url"]: r for r in read_csv(d / "05_new_products.csv").to_dict("records")}
    base = (ic.get("public_base") or os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    vmodel = ic.get("vision_model", "deepseek/deepseek-v4.1-flash")
    # (18 Nov) the photo checks through one OpenRouter endpoint (images.vision_endpoint, e.g. deepinfra/fp8):
    # same verdicts in a 60-photo test, a little cheaper; the free fixes keep the plain model
    vcheck = vmodel + ("@" + ic["vision_endpoint"] if ic.get("vision_endpoint") else "")
    from . import pricehunt
    if pricehunt.provider(vmodel):                     # (28 Nov) openrouter.approved: the cheapest tested endpoint
        vcheck = vmodel
    root = cfg["_data_dir"] / "images"

    # 0. photos dropped earlier as 'bad' come back to be judged again (the checker used to take our
    #    own watermark for a shop's logo); the bad ones are dropped again below
    for i, r in im.iterrows():
        if "bad_photo_dropped" in str(r.get("notes") or "") and str(r.get("originals") or "").strip():
            back = [f.strip() for f in str(r["originals"]).split("|")
                    if f.strip() and not f.strip().split("/")[-1].startswith("ai") and (root / f.strip()).exists()]
            files = [f.strip() for f in str(r.get("files") or "").split("|") if f.strip()]
            if back:
                im.at[i, "files"] = " | ".join(files + [f for f in back if f not in files])
                im.at[i, "originals"] = ""
                im.at[i, "notes"] = " | ".join(x.strip() for x in str(r["notes"]).split("|")
                                               if x.strip() and x.strip() != "bad_photo_dropped")

    # 0b. redo_found: photos found by search under the old loose check go back to the originals and
    #     are looked for again with the strict check
    if ic.get("redo_found"):
        for i, r in im.iterrows():
            nts = [x.strip() for x in str(r.get("notes") or "").split("|") if x.strip()]
            files = [f.strip() for f in str(r.get("files") or "").split("|") if f.strip()]
            if "found_by_search" in nts and files and files[0].split("/")[-1].startswith("ai9_") \
                    and str(r.get("originals") or "").strip():
                orig = str(r["originals"]).split("|")[0].strip()
                im.at[i, "files"] = " | ".join([orig] + files[1:])
                im.at[i, "originals"] = ""
                im.at[i, "notes"] = " | ".join(x for x in nts if x != "found_by_search")

    # 1. check every photo
    jobs, found = [], set()
    for r in im.to_dict("records"):
        if only is not None and r["url"] not in only:   # (18 Nov) checked at publishing: only the products sent
            continue
        fs = [x.strip() for x in str(r.get("files") or "").split("|") if x.strip()]
        for f in fs:
            p0 = new.get(r["url"], {})
            jobs.append((r["url"], f, p0.get("name_fa") or p0.get("name", "")))
        # the image step may have put a photo found by search first: it gets the strict check too
        if "found_by_search" in str(r.get("notes") or "") and fs:
            found.add((r["url"], fs[0]))
    # a photo checked before (same product, same file) is not sent again: re-runs check only new photos
    vp = d / "05_vision.csv"
    old = read_csv(vp) if vp.exists() else pd.DataFrame(columns=VIS_COLS)
    known = {}
    for o in old.to_dict("records"):
        if not str(o.get("error") or ""):
            known[(o["url"], o["file"])] = {**{k: (True if o.get(k) == "True" else False if o.get(k) == "False" else o.get(k))
                                              for k in VIS_COLS[2:8] + ["found_ok"]}, "_cost": 0}
    # an AI-edited photo judged bad may have been edited again since (same file name): check again;
    # a 'shop logo' with no text was mostly our own watermark (asked again with the clearer question)
    known = {k: v for k, v in known.items() if not (k[1].split("/")[-1].startswith("ai") and _bad(v, True))
             and not (v.get("shop_logo") is True and v.get("overlay_text") is not True)}
    known = {k: v for k, v in known.items() if k not in found or v.get("found_ok") in (True, False)}
    todo = [j for j in jobs if (j[0], j[1]) not in known]
    log.info("photo check: %d photos with %s (%d checked before)", len(todo), vmodel, len(jobs) - len(todo))
    with ThreadPoolExecutor(int(ic.get("vision_workers", 24))) as ex:
        def look(j):
            if (j[0], j[1]) not in found:
                return check(vcheck, f"{base}/img/{j[1]}", j[2], key)
            v = check(vcheck, f"{base}/img/{j[1]}", j[2], key, ASK_FOUND)
            return {**v, "found_ok": found_ok(v)} if not v.get("_error") else v
        fresh = list(ex.map(look, todo))
        # a second look at a photo flagged only for an overlay or a logo: the check is not steady
        # (31 Oct: the same photo passed once and failed once), and each false alarm sends a photo to
        # the paid model (~1.8 cents) for a check that costs ~0.007 cents. Both looks must agree.
        if ic.get("second_look", True):
            again = [i for i, (j, v) in enumerate(zip(todo, fresh)) if (j[0], j[1]) not in found
                     and not v.get("_error") and (v.get("overlay_text") is True or v.get("shop_logo") is True)
                     and v.get("matches_name") is not False]
            def clean(v):
                return not v.get("_error") and v.get("overlay_text") is not True and v.get("shop_logo") is not True

            def looks(i):                           # a shop's advert must never reach the site: a photo
                v2 = check(vcheck, f"{base}/img/{todo[i][1]}", todo[i][2], key)   # is cleared only when
                if not clean(v2):                   # two more looks both find nothing (2 of 3)
                    return v2, None
                return v2, check(vcheck, f"{base}/img/{todo[i][1]}", todo[i][2], key)
            second = list(ex.map(looks, again))
            cleared = 0
            for i, (v2, v3) in zip(again, second):
                c = float(fresh[i].get("_cost") or 0) + float(v2.get("_cost") or 0) + float((v3 or {}).get("_cost") or 0)
                if v3 is not None and clean(v3):
                    fresh[i] = {**v3, "_cost": c, "note": f"cleared on 2 more looks ({fresh[i].get('note', '')})"}
                    cleared += 1
                else:
                    fresh[i] = {**fresh[i], "_cost": c}
            log.info("photo check: second look at %d flagged photo(s), %d cleared", len(again), cleared)
    vis = {**known, **{(j[0], j[1]): v for j, v in zip(todo, fresh)}}
    res = fresh
    redo = {(j[0], j[1]) for j in todo}
    keep_old = old[[(u, f) not in redo for u, f in zip(old["url"], old["file"])]] if len(old) else old
    write_csv(pd.concat([keep_old, pd.DataFrame([{"url": j[0], "file": j[1], **{k: v.get(k, "") for k in VIS_COLS[2:8]},
                                                   "cost": v.get("_cost", ""), "error": v.get("_error", ""),
                                                   "found_ok": v.get("found_ok", "")}
                                                  for j, v in zip(todo, fresh)], columns=VIS_COLS)], ignore_index=True),
              vp)

    # 2-4. fix
    models = [m for m in [ic.get("ai_model", "qwen/qwen-image-2.1-turbo")] + list(ic.get("ai_fallback_models") or []) if m]  # (30 Dec, owner) empty ai_model: no paid edit
    stats = {"checked": len(jobs), "bad": 0, "dropped": 0, "edited": 0, "searched": 0, "left": 0,
             "wrong": 0, "wrong_left": 0, "search_tried": 0, "edit_tried": 0, "free_tried": 0, "free": 0,
             "free_cost": 0.0, "reused": 0, "deferred": 0, "shopwm": 0}
    rows = im.to_dict("records")
    import threading
    lock = threading.Lock()
    model_lock = threading.Lock()
    try:                                          # shops whose photos are mostly bad: their search hits are skipped
        from .ranking import photo_bad_rates
        bad_hosts = {h for h, x in photo_bad_rates(cfg["_data_dir"]).items() if x >= float(ic.get("bad_host_rate", 0.4))}
    except Exception:                             # noqa: BLE001
        bad_hosts = set()

    rewritten: set[tuple[str, str]] = set()
    try:
        from .photoprint import Prints
        prints = Prints(cfg["_data_dir"]) if ic.get("reuse_fixes", True) else None
    except Exception as e:                           # noqa: BLE001 - without it every photo is fixed afresh
        log.info("photo prints: %s", e)
        prints = None

    def bump(k, n=1):
        with lock:
            stats[k] += n

    from .review import decisions
    dropped = {u for u, x in decisions(d).items() if x.get("action") == "drop"}

    def fix_one(r):
        files = [x.strip() for x in str(r.get("files") or "").split("|") if x.strip()]
        if not files or r["url"] in dropped:         # a product taken out on review gets no paid fix
            return
        if only is not None and r["url"] not in only:
            return
        busy = "busy_background" in str(r.get("notes") or "")
        # a photo of something else (a supplier's factory, a spec table, another product) goes when
        # the product has another photo; when all are like that the product is marked for a look
        wrong = [f for f in files if vis.get((r["url"], f), {}).get("matches_name") is False]
        if wrong and len(wrong) < len(files):
            files = [f for f in files if f not in wrong]
            r["files"] = " | ".join(files)
            r["originals"] = " | ".join(x for x in (str(r.get("originals") or ""), " | ".join(wrong)) if x.strip())
            r["notes"] = " | ".join(sorted(set(x.strip() for x in str(r.get("notes") or "").split("|") if x.strip())
                                           | {"wrong_photo_dropped"}))
            bump("wrong", len(wrong))
        elif wrong:
            r["notes"] = " | ".join(sorted(set(x.strip() for x in str(r.get("notes") or "").split("|") if x.strip())
                                           | {"wrong_photo"}))
            bump("wrong_left", len(wrong))
        bad = [f for f in files if _bad(vis.get((r["url"], f), {}), busy)]
        checked = all(not vis.get((r["url"], f), {}).get("_error") for f in files)
        if not bad:
            if checked and r.get("notes"):              # the check found nothing: old flags go
                r["notes"] = " | ".join(x for x in str(r["notes"]).split(" | ")
                                        if x.strip() not in ("text_overlay", "busy_background"))
            return
        bump("bad", len(bad))
        notes = set(x.strip() for x in str(r.get("notes") or "").split("|") if x.strip()) - {"text_overlay", "busy_background"}
        clean = [f for f in files if f not in bad]
        if clean:                                            # 1. another photo is fine: drop the bad ones
            r["files"] = " | ".join(clean)
            r["originals"] = " | ".join(bad)
            notes.add("bad_photo_dropped")
            bump("dropped", len(bad))
        else:                                                # 2. a photo from another shop, 3. an AI edit
            # the one photo to fix is the best of them, not just the first (the rest go)
            pick = best_photo(files, {f: vis.get((r["url"], f), {}) for f in files})
            files = [pick] + [f for f in files if f != pick]
            k = product_key(r["url"])
            n = int(re.findall(r"\d+", files[0].split("/")[-1].split(".")[0])[-1])   # '2.webp', 'ai1_2.webp
            # the shop's original is used only when it is surely photo n: the image step numbers the
            # photos it could make, while source_images keeps every address it tried (29 Oct: a free fix
            # of photo 1 was made from another address, another motor); else our own photo n
            made = len([p for p in (root / k).glob("*.webp") if re.fullmatch(r"\d{1,2}\.webp", p.name)]) \
                if (root / k).is_dir() else 0
            tried = len([u for u in str(r.get("source_images") or "").split(" | ") if u.strip()])
            # a searched photo's address may serve another picture later (29 Oct, #1: same count, another
            # motor came back): our own copy is the photo that was judged
            ours = not (made and made == tried) or "found_by_search" in notes or "text_photo_replaced" in notes
            if ours:
                own = root / k / f"{n}.webp"
                src = Image.open(own).convert("RGB") if own.exists() else None
                if src is not None:                  # our camel mark goes; the finished photo gets it back
                    from PIL import ImageDraw
                    ImageDraw.Draw(src).rectangle([0.88 * src.width, 0.9 * src.height, src.width, src.height],
                                                  fill="white")
            else:
                src = source_photo(r, n, cfg["_data_dir"])
            fixed = ""
            again = "paid_fix_pending" in notes and do_paid   # free fix and search were tried at crawl time
            if any(x.startswith("ai_fixed") for x in notes):   # edited before and still not clean: no second edit
                src = None
            if not worth_editing(vis.get((r["url"], files[0]), {})):   # an edit cannot make the product appear
                src = None
                notes.add("no_product_in_photo")
            # 2·. the same photo fixed before (another product, an earlier run): its fix is copied
            if not fixed and src is not None and prints is not None \
                    and not files[0].split("/")[-1].startswith("ai"):
                hit = prints.find(root / files[0])
                if hit:
                    import shutil
                    rel = f"{k}/ai7_{n}.webp"
                    shutil.copyfile(root / hit["fixed"], root / rel)
                    fixed = rel
                    notes.add("reused_fix")
                    if hit.get("how"):
                        notes.add(hit["how"])
                    bump("reused")
            # 2a. free first: the product cut out, or small edge marks painted white / filled by LaMa;
            #     used only when the strict check passes it (else on to search and the paid models)
            # 2a·. the shop's own watermark, learned from its photos, taken off the original (free);
            #      the result still has to pass the free fix's checks
            if not fixed and ic.get("shop_watermarks", True) and not any(x.startswith("free_fixed") for x in notes):
                try:
                    from .shopwm import remove as wm_remove, template as wm_template
                    from .freefix import free_fix as _ff
                    urls_ = [u for u in str(r.get("source_images") or "").split(" | ") if u]
                    u_ = urls_[n - 1] if 0 < n <= len(urls_) else ""
                    orig = source_photo(r, n, cfg["_data_dir"]) if u_ else None
                    t_ = wm_template(cfg["_data_dir"], u_, orig.size) if orig is not None else None
                    if t_ is not None:
                        clean_, why_ = wm_remove(orig, t_)
                        if clean_ is not None:
                            bump("free_tried")
                            out, how, c = _ff(clean_, new.get(r["url"], {}).get("name", ""), vmodel, key,
                                              lock=model_lock, check=check, size=int(ic.get("size", 1000)),
                                              first_as_is=True)
                            bump("free_cost", c)
                            if out is not None:                   # nothing but the mark may change
                                from .freefix import unchanged
                                from .images import square as _sq, trim as _tr, watermark as _wm
                                same_, c2_, note_ = unchanged(vmodel, _wm(_sq(_tr(orig), int(ic.get("size", 1000)))), out, key)
                                bump("free_cost", c2_)
                                if not same_:
                                    log.info("photo fix %s shop watermark changed more: %s", r["url"][-40:], note_)
                                    out = None
                            if out is not None:
                                rel = f"{k}/ai0_{n}.webp"
                                out.save(root / rel, "WEBP", quality=88, method=4)
                                fixed = rel
                                notes.add(f"free_fixed:shopwm+{how}")
                                bump("free")
                                bump("shopwm")
                            else:
                                log.info("photo fix %s shop watermark: %s", r["url"][-40:], how[:80])
                except Exception as e:                   # noqa: BLE001 - on to the other ways
                    log.info("photo fix %s shop watermark failed: %s", r["url"][-40:], e)
            if not fixed and src is not None and ic.get("free_fix", True) and not again \
                    and not any(x.startswith("free_fixed") for x in notes):
                from .freefix import free_fix
                bump("free_tried")
                out, how, c = free_fix(src, new.get(r["url"], {}).get("name", ""), vmodel, key, lock=model_lock,
                                       check=check, size=int(ic.get("size", 1000)), ours=ours)
                bump("free_cost", c)
                if out is not None:
                    rel = f"{k}/ai0_{n}.webp"
                    out.save(root / rel, "WEBP", quality=88, method=4)
                    fixed = rel
                    notes.add(f"free_fixed:{how}")
                    bump("free")
                else:
                    log.info("photo fix %s free: %s", r["url"][-40:], how[:80])
            if not fixed and not again and int(ic.get("search_max", 40)) > 0:   # 2. a clean photo from another shop first:
                bump("search_tried")                              # a real photo, and cheaper than an AI edit
                from .pipeline import _fetchers
                f = _fetchers(cfg)["iran"]
                looked = 0
                for u, paid in _candidates(cfg, f, new.get(r["url"], {}), int(ic.get("per_product", 3)), bad_hosts):
                    if looked >= int(ic.get("search_checks", 8)):   # each look is a vision call (~0.01 cent);
                        break                                      # past 8 an AI edit is the surer way
                    data = download(f, u, min_side=350)
                    if not data:
                        continue
                    with Image.open(io.BytesIO(data)) as one:
                        with model_lock:
                            pic, _ = make(one, None, int(ic.get("size", 1000)))
                    rel = f"{k}/ai9_{n}.webp"
                    pic.save(root / rel, "WEBP", quality=85, method=4)
                    v = check(vcheck, f"{base}/img/{rel}", new.get(r["url"], {}).get("name", ""), key, ASK_FOUND)
                    looked += 1
                    if found_ok(v):                      # strict: unsure is a no (batch 5: 8 of 44 were wrong)
                        fixed = rel
                        notes.add("found_by_search" if paid else "found_other_source")
                        bump("searched")
                        break
            if not fixed and src is not None and not do_paid:
                notes.add("paid_fix_pending")            # done at publish, for the products kept
                bump("deferred")
            elif not fixed and src is not None:
                bump("edit_tried")
                notes.discard("paid_fix_pending")
            for mi, m in enumerate(models, 1):
                if fixed or src is None or not do_paid:
                    break
                out, status = edit(m, src, key)
                if out is None:
                    log.info("photo fix %s with %s: %s", r["url"][-40:], m, status[:80])
                    continue
                with model_lock:                         # the local image models are not thread-safe
                    pic, _ = make(out, None, int(ic.get("size", 1000)), cutout=False)
                rel = f"{k}/ai{mi}_{n}.webp"
                pic.save(root / rel, "WEBP", quality=88, method=4)
                # the edit is looked at before it is used: an edit of a 'فروخته شد' stamp is still a stamp
                v = check(vcheck, f"{base}/img/{rel}", new.get(r["url"], {}).get("name", ""), key)
                if _bad(v, False) or v.get("matches_name") is False:
                    log.info("photo fix %s with %s: the edit still fails the check (%s)", r["url"][-40:], m,
                             str(v.get("note") or "")[:60])
                    continue
                fixed = rel
                notes.add(f"ai_fixed:{m.split('/')[-1]}")
                break
            if fixed and prints is not None and "reused_fix" not in notes \
                    and not fixed.split("/")[-1].startswith("ai9") and not files[0].split("/")[-1].startswith("ai"):
                how = next((x for x in notes if x.startswith(("ai_fixed:", "free_fixed:"))), "")
                prints.add(root / files[0], fixed, how)
            if fixed:
                notes.discard("paid_fix_pending")
                r["files"] = " | ".join([fixed] + [f for f in files[1:] if f not in bad])
                with lock:
                    rewritten.add((r["url"], fixed))             # same file name, new picture: check it again
                r["originals"] = files[0]
                bump("edited", int(fixed.split("/")[-1].startswith("ai") and "found_by_search" not in notes))
            else:
                notes.add("text_overlay")
                bump("left")
        r["notes"] = " | ".join(sorted(notes))
    # products are fixed side by side: an image-model edit takes 20-40 s each
    def safe(r):
        try:
            fix_one(r)
        except Exception as e:                       # noqa: BLE001 - one product must not stop the rest
            log.warning("photo fix %s: %s", r.get("url", "")[-50:], e)
    with ThreadPoolExecutor(int(ic.get("fix_workers", 6))) as ex:
        list(ex.map(safe, rows))
    cols = list(im.columns)
    write_csv(pd.DataFrame(rows, columns=cols), p)
    if rewritten and vp.exists():                        # the old verdict on a rewritten file is stale
        vv = read_csv(vp)
        write_csv(vv[[(u, f) not in rewritten for u, f in zip(vv["url"], vv["file"])]], vp)
    cost = sum(float(v.get("_cost") or 0) for v in res)
    log.info("photo check: %s; vision cost $%.3f", stats, cost)
    from .costs import add
    add(d, "photo_check", stats["checked"], cost, "vision")
    paid = int(stats["edit_tried"])
    add(d, "photo_fix", paid + int(stats["free_tried"]),
        paid * float(ic.get("ai_edit_usd", 0.02)) + float(stats["free_cost"]),
        f"paid edits {paid}, free fixes {stats['free']}/{stats['free_tried']}, reused {stats['reused']}, "
        f"found by search {stats['searched']}, paid fix deferred {stats['deferred']}, shop watermarks {stats['shopwm']}", estimated=bool(paid))
    return stats
