"""
Qogita price-target watches for the Discord bot.

  !watch <qogita product link or GTIN> <target £> [mov500]   add a watch
  !watches                                                 list watches
  !unwatch <number or GTIN>                                remove a watch

Every WATCH_INTERVAL_MIN minutes the bot reads each product's live offers
(GET /v1/buyers/products/{gtin}/offers/ - same prices as the website) and
posts an embed when the cheapest unit price is at or below the target.
It alerts once per drop: again only if the price falls further, and it
re-arms after the price goes back above the target.

Alerts go to PRICE_WATCH_WEBHOOK if set, otherwise to the channel the
watch was created in. Watches persist in WATCH_FILE (a Railway volume at
/data when mounted).
"""
import json, os, re, threading, time
from datetime import datetime, timezone

import requests

import qogita_api

WATCH_INTERVAL_MIN = int(os.getenv("WATCH_INTERVAL_MIN", "30"))
PRICE_WATCH_WEBHOOK = os.getenv("PRICE_WATCH_WEBHOOK", "")
WATCH_FILE = os.getenv("WATCH_FILE") or (
    "/data/price_watches.json" if os.path.isdir("/data") else "price_watches.json")

_lock = threading.Lock()
QID_RE = re.compile(r"qogita\.com/products/([A-Za-z0-9]{4,10})", re.I)
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


# -- storage ------------------------------------------------------------------

def load():
    try:
        with open(WATCH_FILE) as f:
            ws = json.load(f)
    except Exception:
        return []
    for w in ws:                      # watches saved before the pence fix
        if not w.get("pence_fixed"):
            for k in ("start_price", "last_price", "last_alert"):
                if w.get(k) is not None:
                    w[k] = round(w[k] / 100.0, 2)
            w["pence_fixed"] = True
    return ws


def save(watches):
    with _lock:
        tmp = WATCH_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(watches, f, indent=1)
        os.replace(tmp, WATCH_FILE)


# -- parsing ------------------------------------------------------------------

def parse_watch_args(args):
    """'<link|gtin> <price> [mov500]' -> (link_or_gtin, target, max_mov) or None."""
    parts = args.split()
    target, max_mov, ref = None, None, None
    for p in parts:
        pl = p.lower().replace("£", "")
        m = re.fullmatch(r"mov(\d+)", pl)
        if m:
            max_mov = float(m.group(1)); continue
        if ref is None and ("qogita.com" in pl or re.fullmatch(r"\d{8,14}", pl)):
            ref = p.strip("<>"); continue
        if re.fullmatch(r"\d+(\.\d{1,2})?", pl):
            target = float(pl)
    if not ref or target is None:
        return None
    return ref, target, max_mov


def resolve_gtin(ref):
    """GTIN from a bare code or a qogita.com/products/<qid>/ link (read from the public page)."""
    if re.fullmatch(r"\d{8,14}", ref):
        return ref.zfill(13), None
    m = QID_RE.search(ref)
    url = ref if ref.startswith("http") else "https://" + ref
    try:
        r = requests.get(url, headers=UA, timeout=30)
        g = re.search(r'"gtin13"\s*:\s*"(\d{8,14})"', r.text) or \
            re.search(r"GTIN:\s*(?:<!-- -->)?\s*(\d{8,14})", r.text)
        if g:
            return g.group(1).zfill(13), url
        print(f"[watch] no GTIN on {url} (HTTP {r.status_code})")
    except Exception as e:
        print(f"[watch] page fetch failed for {url}: {e}")
    return None, (url if m else None)


def _amount(v):
    """Qogita money -> pounds. Whole numbers are minor units (pence): 182 = £1.82.
    A decimal string ("1.82") is already in pounds."""
    if isinstance(v, dict):
        v = v.get("amount")
    if v is None:
        return None
    try:
        if isinstance(v, str) and "." in v:
            return float(v)
        return int(float(v)) / 100.0
    except (TypeError, ValueError):
        return None


# -- Qogita reads ---------------------------------------------------------------

def product_meta(sess, gtin):
    r = sess.request("GET", f"/v1/buyers/products/{gtin}/", params={"currency": "GBP"})
    if not r or not r.ok:
        return {}
    d = r.json()
    imgs = d.get("image_urls") or []
    brand = d.get("brand")
    return {"name": d.get("name") or "", "image": imgs[0] if imgs else "",
            "brand": (brand.get("name") if isinstance(brand, dict) else brand) or ""}


def cheapest(sess, gtin, max_mov=None):
    """Cheapest live unit price (GBP) across every buyable offer, optionally only
    tiers whose MOV is at most max_mov. None if nothing can be bought."""
    best, offers, path = None, 0, f"/v1/buyers/products/{gtin}/offers/"
    params = {"currency": "GBP", "page_size": 100}
    for _ in range(5):
        r = sess.request("GET", path, params=params)
        if r is not None and r.status_code == 404:
            return None
        if not r or not r.ok:
            raise RuntimeError(f"offers HTTP {getattr(r, 'status_code', '?')}")
        d = r.json()
        for o in d.get("results") or []:
            offers += 1
            for t in o.get("tier_prices") or []:
                price, mov = _amount(t.get("unit_price")), _amount(t.get("mov")) or 0
                if price is None or (max_mov is not None and mov > max_mov):
                    continue
                if best is None or price < best["price"]:
                    best = {"price": price, "mov": mov, "supplier": o.get("supplier") or "",
                            "inventory": o.get("inventory"),
                            "delivery": (o.get("delivery_time") or {}).get("amount")}
        nxt = d.get("next")
        if not nxt:
            break
        path, params = nxt.replace(qogita_api.API, ""), None
    if best:
        best["offers"] = offers
    return best


# -- add / list / remove --------------------------------------------------------

def add_watch(ref, target, max_mov, channel_id, user_id):
    gtin, url = resolve_gtin(ref)
    if not gtin:
        raise ValueError("Couldn't read the GTIN from that link - send `!watch <GTIN> <price>` instead.")
    with qogita_api.QogitaSession() as s:
        meta = product_meta(s, gtin)
        now = cheapest(s, gtin, max_mov)
    watches = [w for w in load() if not (w["gtin"] == gtin and w.get("max_mov") == max_mov)]
    w = {"gtin": gtin, "url": url or f"https://www.qogita.com/products/?query={gtin}",
         "name": meta.get("name") or gtin, "image": meta.get("image", ""),
         "target": target, "max_mov": max_mov, "channel_id": channel_id, "user_id": user_id,
         "start_price": now["price"] if now else None, "last_price": now["price"] if now else None,
         "last_alert": None, "checked_at": _now(), "added_at": _now(), "pence_fixed": True}
    watches.append(w)
    save(watches)
    return w, now


def remove_watch(key):
    watches = load()
    if re.fullmatch(r"\d{1,3}", key) and 1 <= int(key) <= len(watches):
        gone = [watches.pop(int(key) - 1)]
    else:
        g = key.zfill(13)
        gone = [w for w in watches if w["gtin"] == g]
        watches = [w for w in watches if w["gtin"] != g]
    save(watches)
    return gone


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")


# -- the periodic check -----------------------------------------------------------

def run_cycle():
    """Check every watch once. Returns [(watch, offer)] that should alert."""
    watches = load()
    if not watches:
        return []
    alerts = []
    with qogita_api.QogitaSession() as s:
        for w in watches:
            try:
                o = cheapest(s, w["gtin"], w.get("max_mov"))
            except Exception as e:
                print(f"[watch] {w['gtin']} check failed: {e}")
                continue
            w["checked_at"] = _now()
            w["last_price"] = o["price"] if o else None
            print(f"[watch] {w['gtin']} {w['name'][:40]} now "
                  f"{'£%.2f' % o['price'] if o else 'no offers'} target £{w['target']:.2f}")
            if o and o["price"] <= w["target"] + 1e-9:
                if w.get("last_alert") is None or o["price"] < w["last_alert"] - 0.005:
                    w["last_alert"] = o["price"]
                    alerts.append((dict(w), o))
            elif o and o["price"] > w["target"]:
                w["last_alert"] = None              # re-arm for the next drop
    # merge back: watches may have changed while we were checking
    fresh = {(w["gtin"], w.get("max_mov")): w for w in watches}
    merged = [fresh.get((w["gtin"], w.get("max_mov")), w) for w in load()]
    save(merged)
    return alerts


def alert_embed(w, o):
    tier = f"£{o['mov']:,.0f} MOV" if o.get("mov") else "no MOV"
    drop = ""
    if w.get("start_price"):
        pct = (w["start_price"] - o["price"]) / w["start_price"] * 100
        drop = (f" (down {pct:.0f}% from £{w['start_price']:.2f} when added)" if pct >= 0.5
                else f" (£{w['start_price']:.2f} when added)")
    fields = [
        {"name": "💷 Price now", "value": f"**£{o['price']:.2f}**{drop}", "inline": False},
        {"name": "🎯 Target", "value": f"£{w['target']:.2f}"
                                      + (f" (MOV ≤ £{w['max_mov']:,.0f})" if w.get("max_mov") else ""),
         "inline": True},
        {"name": "🏷️ Tier", "value": tier, "inline": True},
        {"name": "🏪 Supplier", "value": o.get("supplier") or "—", "inline": True},
        {"name": "📦 Stock", "value": f"{o['inventory']:,}" if isinstance(o.get("inventory"), int) else "—",
         "inline": True},
        {"name": "🔢 GTIN", "value": f"`{w['gtin']}`", "inline": True},
    ]
    e = {"title": f"🔔 Price target hit: {w['name'][:200]}", "url": w["url"], "color": 0x2ECC71,
         "fields": fields, "footer": {"text": "Qogita price watch · checks every "
                                               f"{WATCH_INTERVAL_MIN} min · ex VAT"},
         "timestamp": datetime.now(timezone.utc).isoformat()}
    if w.get("image"):
        e["thumbnail"] = {"url": w["image"]}
    return e


WATCH_MENTION = os.getenv("WATCH_MENTION", "@everyone")   # "@everyone", "@here" or "" for none


def post_webhook(embed, mention_user=None):
    if not PRICE_WATCH_WEBHOOK:
        return False
    body = {"embeds": [embed], "content": WATCH_MENTION or None,
            "allowed_mentions": {"parse": ["everyone"] if WATCH_MENTION else []}}
    r = requests.post(PRICE_WATCH_WEBHOOK, json=body, timeout=30)
    return r.ok
