"""(29 Nov, owner) A short daily report of the crawler and the shop to the owner's Bale (or Telegram) chat.

Runs on the crawler HOST from cron, next to ops_agent.py (it reuses its status text):

    30 4 * * * /usr/bin/python3 /root/ops/daily_report.py >> /root/ops/daily_report.log 2>&1

(29 Nov) First choice: the site's own Bale bot (WebiPeyk), to the one admin receiver named in /root/ops/bale.receiver.
Otherwise a bot of its own, set up once by the owner (the token is never typed by anyone else):
  1. In Bale, open @botfather, make a bot, copy its token into /root/ops/bale.token (one line, chmod 600).
  2. Send /start to the new bot from the account that should get the reports.
  3. Run `python3 /root/ops/daily_report.py` once: it finds that chat (getUpdates) and keeps its id in
     /root/ops/bale.chat, then sends the first report.
Telegram works the same with /root/ops/telegram.token (api.telegram.org) when the server can reach it.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

APIS = {"bale": "https://tapi.bale.ai/bot{}/", "telegram": "https://api.telegram.org/bot{}/"}


def call(base: str, method: str, data: dict | None = None) -> dict:
    body = urllib.parse.urlencode(data or {}).encode() if data else None
    with urllib.request.urlopen(base + method, body, timeout=30) as r:
        return json.loads(r.read().decode())


def chat_id(name: str, base: str) -> str:
    f = HERE / f"{name}.chat"
    if f.exists():
        return f.read_text().strip()
    ups = call(base, "getUpdates").get("result") or []
    ids = [u["message"]["chat"]["id"] for u in ups if "message" in u]
    if not ids:
        raise SystemExit(f"{name}: no chat yet - send /start to the bot first")
    f.write_text(str(ids[-1]))
    return str(ids[-1])


def grab(text: str, start: str) -> str:
    return next((l for l in text.splitlines() if l.startswith(start)), "")


def report() -> str:
    from ops_agent import a_status
    s = a_status({})
    q = grab(s, "queue")
    m = re.search(r"todo (\d+)\s+doing (\d+)\s+ready (\d+)\s+sending (\d+)\s+done (\d+)\s+failed (\d+)", q)
    shop = grab(s, "shop")
    shop_disk = re.search(r"(\d+)%", shop)
    crawl_disk = re.search(r"(\d+)%", grab(s, "crawler disk"))
    load = re.search(r"shop ([\d.]+)", shop)
    sends = [l for l in s.splitlines() if "SENT" in l]
    created = sum(int(x) for l in sends for x in re.findall(r"'created': (\d+)", l))
    errors = sum(int(x) for l in sends for x in re.findall(r"'error': (\d+)", l))
    lines = ["گزارش روزانهٔ کاروان صنعت"]
    if m:
        t, d, r, sg, dn, f = m.groups()
        lines.append(f"صف: در انتظار {t} · در حال خزش {d} · آمادهٔ ارسال {r} · در حال ارسال {sg} · تمام‌شده {dn} · خطادار {f}")
    lines.append(f"آخرین ارسال‌ها: {len(sends)} بچ، {created} محصول جدید، {errors} خطا")
    if load:
        lines.append(f"بار سرور سایت: {load.group(1)} از ۸ هسته")
    lines.append("دیسک: سایت " + (shop_disk.group(1) + "٪" if shop_disk else "؟") +
                 " · خزنده " + (crawl_disk.group(1) + "٪" if crawl_disk else "؟"))
    left = grab(s, "openrouter")
    if left:
        lines.append("اعتبار OpenRouter: " + left.replace("openrouter left", "").strip())
    b = [l for l in s.splitlines() if re.search(r"files ok|FILES FAILED|db ok", l)]
    if b:
        lines.append("بکاپ سایت: " + ("خطا" if any("FAILED" in l for l in b[-3:]) else "سالم"))
    oom = grab(s, "oom")
    if oom and oom != "oom none":
        lines.append("هشدار: کمبود حافظه (OOM) روی سرور خزنده")
    pw = [l for l in s.splitlines() if " CHEAPER " in l or " CHANGED " in l]
    if pw:
        lines.append("قیمت مدل‌ها: " + pw[-1][-120:])
    return "\n".join(lines)


def via_site(text: str) -> bool:
    """(29 Nov, owner) Through the site's own Bale bot (WebiPeyk), to ONE of its admin receivers only:
    the receiver named in /root/ops/bale.receiver (its name in the WebiPeyk receivers list). No token here."""
    import base64
    import subprocess
    rf = HERE / "bale.receiver"
    if not rf.exists():
        return False
    who = base64.b64encode(rf.read_text().strip().encode()).decode()
    msg = base64.b64encode(text.encode()).decode()
    php = ("$w=base64_decode('%s');$t=base64_decode('%s');$o=get_option('webipeyk_options',[]);$id='';"
           "foreach((array)($o['receivers']??[]) as $r){if(($r['name']??'')===$w){$id=(string)($r['bale_id']??'');}}"
           "if($id===''){echo 'NO_RECEIVER';return;}"
           "$x=\\KarvanMarket\\Notify_Channels::send_bot('bale',$t,$id);echo !empty($x['ok'])?'SENT':'FAILED '.$x['message'];"
           % (who, msg))
    cmd = ["ssh", "-o", "BatchMode=yes", "shop",
           "f=$(mktemp /tmp/crreport.XXXX.php) && cat > $f && chmod 644 $f && "
           "cd /home/caravan/htdocs/caravansanat.com && sudo -u caravan wp eval-file $f; rm -f $f"]
    out = subprocess.run(cmd, input="<?php " + php, capture_output=True, text=True, timeout=120).stdout.strip()
    print("site bot:", out[-200:])
    return out.endswith("SENT")


def main() -> None:
    text = report()
    sent = via_site(text)
    for name, url in APIS.items():
        tf = HERE / f"{name}.token"
        if not tf.exists():
            continue
        base = url.format(tf.read_text().strip())
        try:
            call(base, "sendMessage", {"chat_id": chat_id(name, base), "text": text})
            sent = True
            print(name, "sent")
        except Exception as e:  # noqa: BLE001 - the other messenger may still work
            print(name, "failed:", type(e).__name__, str(e)[:200])
    if not sent:
        print("not sent (no token file or all failed)\n" + text)


if __name__ == "__main__":
    main()
