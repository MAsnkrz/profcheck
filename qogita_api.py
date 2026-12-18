"""
Qogita Public API v1 helpers for the !scan command.

Login uses QOGITA_EMAIL / QOGITA_PASSWORD (Railway variables), then creates a
short-lived API credential (catalog:read) that is deleted after the scan —
the same flow as the GitHub brand-cycle monitor.
"""
import csv, gzip, io, os, re, time
from datetime import datetime, timezone

import requests

API = "https://api.qogita.com"
QOGITA_EMAIL    = os.getenv("QOGITA_EMAIL", "")
QOGITA_PASSWORD = os.getenv("QOGITA_PASSWORD", "")
TEMP_PREFIX = "discord-scan-"
TIERS = ["price_at_mov_500", "price_at_mov_1500", "price_at_mov_5000",
         "price_at_mov_10000", "price_at_mov_15000"]

SUPPLIER_RE = re.compile(r"supplier-inventory/([A-Za-z0-9]{4,12})", re.I)


def parse_supplier_code(text):
    """Accept a qogita.com/supplier-inventory/<CODE>/ link or a bare code."""
    text = (text or "").strip()
    m = SUPPLIER_RE.search(text)
    if m:
        return m.group(1).upper()
    if re.fullmatch(r"[A-Za-z0-9]{4,12}", text):
        return text.upper()
    return None


def _int(v):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


class QogitaSession:
    def __init__(self):
        self.login_headers = self.headers = self.cred_id = None

    def __enter__(self):
        if not QOGITA_EMAIL or not QOGITA_PASSWORD:
            raise RuntimeError("QOGITA_EMAIL / QOGITA_PASSWORD are not set on Railway")
        r = requests.post(f"{API}/auth/login/",
                          json={"email": QOGITA_EMAIL, "password": QOGITA_PASSWORD}, timeout=30)
        r.raise_for_status()
        d = r.json()
        tok = d.get("access_token") or d.get("accessToken") or d.get("access")
        if not tok:
            raise RuntimeError("Qogita login returned no token")
        self.login_headers = {"Authorization": f"Bearer {tok}"}
        self._cleanup_stale()
        r = requests.post(f"{API}/auth/api-credentials/", headers=self.login_headers,
                          json={"name": f"{TEMP_PREFIX}{int(time.time())}",
                                "capabilities": ["catalog:read"]}, timeout=30)
        if not r.ok:
            raise RuntimeError(f"Create API credential failed: HTTP {r.status_code}")
        cred = r.json()
        self.cred_id = cred["id"]
        t = requests.post(cred["tokenUrl"], auth=(cred["clientId"], cred["clientSecret"]),
                          data={"grant_type": "client_credentials", "scope": cred["tokenScope"]},
                          timeout=30)
        t.raise_for_status()
        self.headers = {"Authorization": f"Bearer {t.json()['access_token']}"}
        return self

    def _cleanup_stale(self):
        try:
            r = requests.get(f"{API}/auth/api-credentials/", headers=self.login_headers, timeout=30)
            d = r.json()
            items = d.get("results", []) if isinstance(d, dict) else d
            now = datetime.now(timezone.utc)
            for c in items:
                if not str(c.get("name", "")).startswith(TEMP_PREFIX):
                    continue
                try:
                    made = datetime.fromisoformat(str(c.get("createdAt")).replace("Z", "+00:00"))
                    if (now - made).total_seconds() < 6 * 3600:
                        continue          # may belong to a scan still running
                except Exception:
                    pass
                requests.delete(f"{API}/auth/api-credentials/{c['id']}/",
                                headers=self.login_headers, timeout=30)
        except Exception as e:
            print(f"[qogita] stale credential cleanup skipped: {e}")

    def __exit__(self, *exc):
        if self.cred_id and self.login_headers:
            try:
                requests.delete(f"{API}/auth/api-credentials/{self.cred_id}/",
                                headers=self.login_headers, timeout=30)
            except Exception as e:
                print(f"[qogita] could not delete temporary credential: {e}")
        return False

    def request(self, method, path, **kw):
        r = None
        for _ in range(6):
            r = requests.request(method, f"{API}{path}", headers=self.headers, timeout=60, **kw)
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", 30)))
                continue
            return r
        return r

    # -- offers ---------------------------------------------------------------

    def offer_export_csv(self, status_cb=None):
        """One offer export (every offer you can buy), returned as CSV text."""
        eid = None
        for _ in range(40):
            r = self.request("POST", "/v1/buyers/offer-exports/", json={"currency": "GBP"})
            if r.status_code == 409:              # another offer export running
                if status_cb:
                    status_cb("waiting for another Qogita export to finish…")
                time.sleep(15)
                continue
            if not r.ok:
                raise RuntimeError(f"Offer export failed to start: HTTP {r.status_code} {r.text[:200]}")
            eid = r.json()["id"]
            break
        if not eid:
            raise RuntimeError("Could not start an offer export")
        for _ in range(180):                      # up to 30 min
            time.sleep(10)
            d = self.request("GET", f"/v1/buyers/offer-exports/{eid}/").json()
            if d.get("status") == "succeeded":
                raw = requests.get(d["download_url"], timeout=600).content
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8-sig", errors="replace")
            if d.get("status") == "failed":
                raise RuntimeError(f"Offer export failed: {d.get('error')}")
        raise RuntimeError("Offer export timed out")

    def product_info(self, gtin):
        r = self.request("GET", f"/v1/buyers/products/{gtin}/")
        time.sleep(1.05)                          # 60 requests / minute
        if not r or not r.ok:
            return {}
        d = r.json()
        imgs = d.get("images") or d.get("image_urls") or []
        img = imgs[0] if isinstance(imgs, list) and imgs else (d.get("image_url") or "")
        if isinstance(img, dict):
            img = img.get("url", "")
        brand = d.get("brand")
        return {
            "title": d.get("name") or d.get("title") or "",
            "brand": (brand.get("name") if isinstance(brand, dict) else brand) or "",
            "image": img or "",
            "url": d.get("url") or d.get("product_url") or "",
        }


def _preorder_eta(row):
    """Any pre-order / delivery date column the export provides (names vary)."""
    for k, v in row.items():
        kl = (k or "").lower()
        if v and any(w in kl for w in ("pre_order_date", "preorder_date", "eta", "available_from",
                                        "availability_date", "delivery_date", "ship_date", "release")):
            return str(v).strip()[:10]
    return ""


def supplier_offers(csv_text, supplier, include_preorders=True):
    """One supplier's buyable offers (in stock, plus pre-orders), cheapest tier price ex VAT."""
    rows, seen_supplier = [], False
    for row in csv.DictReader(io.StringIO(csv_text)):
        if (row.get("supplier_id") or "").strip().upper() != supplier:
            continue
        seen_supplier = True
        inv = _int(row.get("inventory")) or 0
        pre = (row.get("is_pre_order") or "").strip().lower() in ("true", "1", "yes")
        if pre and not include_preorders:
            continue
        if inv <= 0 and not pre:
            continue                      # out of stock and not orderable
        tier = next((t for t in TIERS if _int(row.get(t))), None)
        if not tier:
            continue
        rows.append({
            "gtin": (row.get("gtin") or "").strip().lstrip("'"),
            "price": f"{_int(row.get(tier)) / 100:.2f}",
            "tier": tier.replace("price_at_mov_", "€"),
            "unit_size": row.get("unit_size") or "1",
            "inventory": inv,
            "traceable": (row.get("is_traceable") or "").lower() == "true",
            "pre_order": pre,
            "eta": _preorder_eta(row) if pre else "",
        })
    return rows, seen_supplier
