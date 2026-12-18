"""
Keepa API lookup module for Amazon UK product analysis.

Provides BSR, sales estimates, pricing, and FBA fees for a given
product, identified by EAN/GTIN barcode or title search.

Amazon UK referral fee schedule (Health & Beauty, 2026):
  - 8%  for items with a sale price of £10.00 or below
  - 15% for items with a sale price above £10.00
  Minimum referral fee: £0.30

Deps: pip install keepa requests
"""

import os
import keepa as keepa_lib

KEEPA_API_KEY = os.getenv("KEEPA_API_KEY", "")
DOMAIN        = "GB"   # Amazon UK

_client = None


def _get_client():
    global _client
    if _client is None:
        if not KEEPA_API_KEY:
            raise ValueError("KEEPA_API_KEY not set")
        _client = keepa_lib.Keepa(KEEPA_API_KEY)
    return _client


OFFERS = 20   # live offers to fetch when we need the true cheapest FBA / FBM price


def _query(code, is_asin, offers=False):
    kw = dict(product_code_is_asin=is_asin, domain=DOMAIN, stats=90, history=True, rating=False)
    if offers:
        kw.update(offers=OFFERS, only_live_offers=True)
    return _get_client().query(code, **kw)


def lookup_by_asin(asin, offers=True):
    """Re-fetch one ASIN, by default with live offers (exact cheapest FBA / FBM)."""
    try:
        products = _query(asin, True, offers)
        return _parse_product(products[0]) if products else None
    except Exception as e:
        return {"error": str(e)}


def lookup_by_ean(ean, offers=False):
    """
    Look up a product on Amazon UK by EAN/GTIN barcode.
    Tries multiple EAN formats to maximise match rate:
      1. EAN as-is (e.g. 0000030147317)
      2. EAN with leading zeros stripped (e.g. 30147317)
      3. EAN zero-padded to 13 digits (standard EAN-13)
    Returns a parsed product dict or None if not found.
    """
    api = _get_client()

    # Build list of EAN variants to try
    ean_str = str(ean).strip()
    ean_stripped = ean_str.lstrip("0") or ean_str
    ean_padded   = ean_str.zfill(13) if len(ean_str) <= 13 else ean_str

    candidates = list(dict.fromkeys([ean_str, ean_padded, ean_stripped]))  # dedup, preserve order

    for candidate in candidates:
        try:
            products = _query(candidate, False, offers)
            if products:
                print(f"  Keepa match on EAN variant: {candidate}")
                return _parse_product(products[0])
        except Exception as e:
            return {"error": str(e)}

    return None


def lookup_by_title(title, offers=False):
    """
    Search Amazon UK by product title via Keepa.
    Tries the full title first, then a shortened version (first 5 words)
    for better match rate on long Qogita product names.
    Returns the best-matching parsed product dict or None.
    """
    api = _get_client()

    # Try full title, then shortened version
    short_title = " ".join(title.split()[:6])
    titles_to_try = [title] if title == short_title else [title, short_title]

    for t in titles_to_try:
        try:
            asins = api.search_for_asins_by_title(t, domain=DOMAIN)
        except Exception as e:
            return {"error": str(e)}

        if not asins:
            continue

        # Fetch full data for top result
        try:
            full = _query(asins[0], True, offers)
            if full:
                print(f"  Keepa title match on: {t[:50]}")
                return _parse_product(full[0])
        except Exception as e:
            return {"error": str(e)}

    return None


def _price(current, idx):
    """Extract a price from Keepa's stats.current array (values are in pence)."""
    if current and idx < len(current) and current[idx] and current[idx] > 0:
        return current[idx] / 100.0
    return None


def _estimate_monthly_sales(product):
    """
    Estimate monthly sales using the most reliable available source.

    For high-volume products (BSR < 10,000), Keepa's monthlySold ML
    estimate is most accurate. For low-volume products, salesRankDrops30
    (actual rank changes = approx actual sales) is more reliable.

    Priority:
      1. monthlySold       — Keepa ML estimate, best for popular products
      2. salesRankDrops30  — actual rank drops last 30 days (≈ sales)
      3. salesRankDrops90/3 — 90-day average monthly approximation
    """
    stats = product.get("stats") or {}

    # Keepa's ML estimate — most accurate for bestsellers
    monthly_sold = product.get("monthlySold")
    if monthly_sold and monthly_sold > 0:
        return int(monthly_sold)

    # Fallback: actual rank drops in last 30 days
    drops30 = product.get("salesRankDrops30") or stats.get("salesRankDrops30")
    if drops30 and drops30 > 0:
        return int(drops30)

    # Last resort: 90-day drops averaged to monthly
    drops90 = product.get("salesRankDrops90") or stats.get("salesRankDrops90")
    if drops90 and drops90 > 0:
        return int(drops90 / 3)

    return None


def _live_offer_prices(product):
    """(cheapest FBA, cheapest FBM incl. shipping, number of FBA offers) from live
    offers, or (None, None, None) when offers weren't fetched."""
    offers = product.get("offers")
    if not offers:
        return None, None, None
    order = product.get("liveOffersOrder")
    idx = order if order else range(len(offers))
    fba, fbm, n_fba = [], [], 0
    for i in idx:
        if i is None or i >= len(offers):
            continue
        o = offers[i] or {}
        if o.get("condition", 1) != 1:          # New only
            continue
        csv = o.get("offerCSV") or []
        if len(csv) < 3 or csv[-2] is None or csv[-2] <= 0:
            continue
        price = csv[-2] + max(csv[-1] or 0, 0)  # landed price (item + shipping)
        if o.get("isFBA"):
            fba.append(price); n_fba += 1
        elif not o.get("isAmazon"):
            fbm.append(price)
    return (min(fba) / 100 if fba else None, min(fbm) / 100 if fbm else None, n_fba)


def _parse_product(product):
    """Extract all the fields we need from a raw Keepa product dict."""
    stats   = product.get("stats") or {}
    current = stats.get("current") or []

    live_fba, live_fbm, live_n_fba = _live_offer_prices(product)
    offers_checked = live_fba is not None or live_fbm is not None
    fba_price     = live_fba if offers_checked else _price(current, 10)  # cheapest FBA seller
    fbm_price     = live_fbm if offers_checked else _price(current, 7)   # cheapest FBM incl. shipping
    amazon_price  = _price(current, 0)
    new_price     = _price(current, 1)   # cheapest new offer of any kind
    # Sell price: cheapest FBA seller; if there are no FBA offers, cheapest FBM seller
    sell_price    = fba_price or fbm_price or new_price or amazon_price
    sell_source   = ("FBA" if fba_price else "FBM" if fbm_price else
                     "New" if new_price else "Amazon" if amazon_price else "")
    buybox_price  = fba_price            # kept for the variance filter (compares like with like)

    # Sales rank — index 3 in current array
    sales_rank = None
    if len(current) > 3 and current[3] and current[3] > 0:
        sales_rank = current[3]

    # 30-day avg sales rank
    avg_rank_30 = stats.get("avg30", [None] * 4)
    avg_sales_rank_30 = avg_rank_30[3] if len(avg_rank_30) > 3 else None

    # FBA fees
    fba_fees      = product.get("fbaFees") or {}
    pick_pack_fee = fba_fees.get("pickAndPackFee")
    pick_pack_fee = pick_pack_fee / 100.0 if pick_pack_fee else None

    # Category
    category_tree = [c.get("name") for c in (product.get("categoryTree") or []) if c.get("name")]

    # Buy box averages — try multiple indices since Keepa's CSV type
    # mapping varies: index 10 = Buy Box (new), index 18 = Buy Box shipping
    # The avg30/avg90 arrays mirror the same CSV type indices as current[]
    avg30 = stats.get("avg30") or []
    avg90 = stats.get("avg90") or []

    def _avg_price(arr, *indices):
        for idx in indices:
            if len(arr) > idx and arr[idx] and arr[idx] > 0:
                return arr[idx] / 100.0
        return None

    # Try buy box (10), new price (1), Amazon price (0) in that order
    buybox_avg30 = _avg_price(avg30, 10, 18, 1, 0)
    buybox_avg90 = _avg_price(avg90, 10, 18, 1, 0)

    # Total offer count — Keepa stores this in the current stats array
    # at index 11 (Count of retrieved live offers, new condition)
    offer_count_from_csv = None
    if len(current) > 11 and current[11] and current[11] > 0:
        offer_count_from_csv = current[11]

    fba_count = (
        offer_count_from_csv or
        product.get("totalOfferCount") or
        product.get("numberOfOffers") or
        (stats.get("offerCountFba") or 0) + (stats.get("offerCountFbm") or 0) or
        None
    )

    print(f"  [debug] current array len={len(current)}, index11={current[11] if len(current)>11 else 'N/A'}")
    print(f"  [debug] fba_count={fba_count}, product offer keys={[k for k in product.keys() if any(x in k.lower() for x in ['offer','count','live','seller'])]}")

    return {
        "asin":            product.get("asin"),
        "title":           product.get("title"),
        "sell_price":      sell_price,
        "sell_source":     sell_source,
        "offers_checked":  offers_checked,
        "fba_offer_count": live_n_fba,
        "fba_price":       fba_price,
        "fbm_price":       fbm_price,
        "buybox_price":    buybox_price,
        "buybox_avg30":    buybox_avg30,
        "buybox_avg90":    buybox_avg90,
        "amazon_price":    amazon_price,
        "sales_rank":      sales_rank,
        "avg_sales_rank_30": avg_sales_rank_30,
        "monthly_sales":   _estimate_monthly_sales(product),
        "fba_sellers":     fba_count,   # FBA-only seller count
        "fba_pick_pack":   pick_pack_fee,
        "category_tree":   category_tree,
        "amazon_url":      f"https://www.amazon.co.uk/dp/{product.get('asin')}" if product.get("asin") else None,
        "image_url":       (product.get("imagesCSV") or "").split(",")[0] if product.get("imagesCSV") else None,
    }


# ---------------------------------------------------------------------------
# PRICE GRAPH (Keepa graph image API — 1 token per image)
# ---------------------------------------------------------------------------

GRAPH_DAYS = int(os.getenv("KEEPA_GRAPH_DAYS", "180"))


def graph_image(asin, days=None):
    """
    Download the Keepa price chart for an Amazon UK ASIN as PNG bytes.
    Shows Buy Box, Amazon and New prices plus sales rank.
    Returns None if anything goes wrong (the lead is still posted without it).
    """
    if not asin or not KEEPA_API_KEY:
        return None
    import requests
    params = {
        "key":       KEEPA_API_KEY,
        "domain":    2,              # amazon.co.uk -> prices in GBP
        "asin":      asin,
        "range":     days or GRAPH_DAYS,
        "amazon":    1,
        "new":       1,
        "bb":        1,
        "salesrank": 1,
        "width":     800,
        "height":    400,
    }
    try:
        r = requests.get("https://api.keepa.com/graphimage", params=params, timeout=20)
        if r.ok and r.headers.get("content-type", "").startswith("image/"):
            return r.content
        print(f"  [!] Keepa graph HTTP {r.status_code}: {r.text[:120]!r}")
    except Exception as e:
        print(f"  [!] Keepa graph error: {e}")
    return None
