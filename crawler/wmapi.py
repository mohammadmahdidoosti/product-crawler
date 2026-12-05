"""(5 Dec, owner) One photo in, one clean photo out: the watermark tool as a small API for the site's
price-list products (POST /api/watermark/clean in app.py).

The same way the crawl's photos go, and nothing paid:
  download -> the shop's learned mark off (shop_marks / shop_wm) -> trim, white square, cut-out, our camel
  -> vision check (DeepSeek, ~0.02 cent) -> if not clean: the free fix (cut-out / white fill / LaMa) with
  its three locks (no mark left, white background, >= 80% of the product kept).
No image search and no paid edit: a photo only a paid edit could save is refused.

Auth: header X-WM-Token == env WM_TOKEN (its own key, not the panel password; empty = the API is off).
Answer: {"ok": true, "webp": <base64 1000x1000>, "cleaned": bool, "how": str, "cost_usd": float}
     or {"ok": false, "reason": "fetch_failed" | "watermark_left" | "not_white" | "damaged" | "check_failed"}
At most 4 photos at once; a fifth waits up to 60 s (then 503)."""
from __future__ import annotations

import base64
import csv
import hmac
import io
import ipaddress
import logging
import os
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import numpy as np
import requests
from PIL import Image

log = logging.getLogger(__name__)

SLOTS = threading.BoundedSemaphore(4)
WAIT = 60
MODEL_LOCK = threading.Lock()          # the local models (U2-Net, LaMa) are not thread-safe
MAX_BYTES = 15 * 1024 * 1024
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"
COST_COLS = ["time", "host", "ok", "reason", "how", "cost_usd"]
_cost_lock = threading.Lock()


def token_ok(given: str) -> bool:
    t = os.environ.get("WM_TOKEN", "")
    return bool(t) and hmac.compare_digest(str(given or ""), t)


# ------------------------------------------------------------------ fetching, safely

def _public_host(host: str) -> bool:
    """Every address the name resolves to is a public one (no localhost, LAN, cloud metadata ...)."""
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for i in infos:
        ip = ipaddress.ip_address(i[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            return False
    return bool(infos)


def fetch(url: str, timeout: int = 30) -> bytes | None:
    """The photo's bytes, or None. Redirects are followed by hand (3 at most), each one checked."""
    for _ in range(4):
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not _public_host(u.hostname or ""):
            return None
        try:
            r = requests.get(url, timeout=timeout, stream=True, allow_redirects=False, headers={"User-Agent": UA})
        except requests.RequestException as e:
            log.info("wmapi fetch %s: %s", url[:80], e)
            return None
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            url = urljoin(url, r.headers["Location"])
            r.close()
            continue
        if r.status_code != 200:
            return None
        buf, t0 = io.BytesIO(), time.time()
        for chunk in r.iter_content(64 * 1024):
            buf.write(chunk)
            if buf.tell() > MAX_BYTES or time.time() - t0 > timeout:
                r.close()
                return None
        return buf.getvalue() or None
    return None


# ------------------------------------------------------------------ the shop's mark

def _shop_mark(data_dir: Path, host: str):
    p = Path(data_dir) / "shop_marks" / (re.sub(r"[^a-z0-9.-]", "_", host.lower()) + ".npy")
    try:
        return np.load(p) if p.exists() else None
    except Exception:                                       # noqa: BLE001
        return None


def _reason(how: str, verdict: dict | None = None) -> str:
    h = (how or "").lower()
    if "check failed" in h or (verdict or {}).get("_error"):
        return "check_failed"
    if "background not white" in h:
        return "not_white"
    if "lost" in h or "product cut" in h or "changed more" in h:
        return "damaged"
    return "watermark_left"


def _log_cost(data_dir: Path, row: dict) -> None:
    p = Path(data_dir) / "wm_api_costs.csv"
    with _cost_lock:
        new = not p.exists()
        with open(p, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, COST_COLS)
            if new:
                w.writeheader()
            w.writerow(row)


# ------------------------------------------------------------------ the work

def clean(cfg: dict, url: str, name: str = "") -> dict:
    """See the module text. Never raises: every failure is an answer."""
    from .config import secret
    from .freefix import data_url, free_fix, passes, unchanged
    from .images import make, square, trim, watermark
    from .shopwm import remove as wm_remove, template as wm_template
    from .vision import check

    data_dir = Path(cfg["_data_dir"])
    ic = cfg.get("images", {})
    size = int(ic.get("size", 1000))
    model = ic.get("vision_model", "deepseek/deepseek-v4.1-flash")
    key = secret("OPENROUTER_API_KEY")
    host = (urlparse(url).hostname or "").lower()
    cost, how, out, cleaned, reason = 0.0, "", None, False, ""

    def finish(res: dict) -> dict:
        _log_cost(data_dir, {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "host": host, "ok": res["ok"],
                             "reason": res.get("reason", ""), "how": how[:120], "cost_usd": round(cost, 6)})
        res["cost_usd"] = round(cost, 6)
        return res

    if not key:
        return finish({"ok": False, "reason": "check_failed"})
    data = fetch(url)
    if not data:
        return finish({"ok": False, "reason": "fetch_failed"})
    try:
        with Image.open(io.BytesIO(data)) as one:
            one.load()
            if min(one.size) < 250:
                return finish({"ok": False, "reason": "fetch_failed"})
            orig = one.convert("RGB")
    except Exception:                                       # noqa: BLE001 - not a picture
        return finish({"ok": False, "reason": "fetch_failed"})

    # 1. the shop's mark learned from its photos (the see-through / frame template first, then the grey mark)
    shop_clean = None
    try:
        t = wm_template(data_dir, url, orig.size)
        if t is not None:
            shop_clean, _ = wm_remove(orig, t)
    except Exception as e:                                  # noqa: BLE001
        log.info("wmapi shop template %s: %s", host, e)
    with MODEL_LOCK:
        pic, notes = make(shop_clean if shop_clean is not None else orig, _shop_mark(data_dir, host), size)
    v = check(model, data_url(pic), name, key)
    cost += float(v.get("_cost") or 0)
    good, why = passes(v)
    if good:
        out, how = pic, "as_made"
        cleaned = shop_clean is not None or bool({"shop_mark_removed", "logo_text_removed"} & set(notes))
    elif v.get("_error"):
        how = "check failed"
    else:
        # 2. the free fix, on the shop-cleaned photo when there is one (tried as it is first), else the original
        src = shop_clean if shop_clean is not None else orig
        fixed, how, c = free_fix(src, name, model, key, lock=MODEL_LOCK, size=size, first_as_is=shop_clean is not None)
        cost += c
        if fixed is not None and shop_clean is not None:   # nothing but the shop's mark may change
            same, c2, note = unchanged(model, watermark(square(trim(orig), size)), fixed, key)
            cost += c2
            if not same:
                fixed, how = None, f"changed more than the mark ({note})"
        if fixed is not None:
            out, cleaned = fixed, True
        else:
            reason = _reason(how or why)
    if out is None:
        return finish({"ok": False, "reason": reason or _reason(how, v)})
    b = io.BytesIO()
    out.convert("RGB").save(b, "WEBP", quality=int(ic.get("quality", 85)), method=4)
    return finish({"ok": True, "webp": base64.b64encode(b.getvalue()).decode(), "cleaned": bool(cleaned),
                   "how": how})


def handle(cfg: dict, body: dict) -> tuple[int, dict]:
    """(HTTP code, answer) for one request; at most 4 run at once."""
    url = str((body or {}).get("url") or "").strip()
    name = str((body or {}).get("name") or "").strip()[:300]
    if not url:
        return 400, {"ok": False, "reason": "no url"}
    if not SLOTS.acquire(timeout=WAIT):
        return 503, {"ok": False, "reason": "busy"}
    try:
        return 200, clean(cfg, url, name)
    except Exception as e:                                  # noqa: BLE001 - an answer, never a dead request
        log.warning("wmapi %s: %s", url[:80], e)
        return 200, {"ok": False, "reason": "check_failed"}
    finally:
        SLOTS.release()
