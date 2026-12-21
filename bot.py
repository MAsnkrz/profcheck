"""
Qogita Profit Analysis Bot

A Discord Gateway bot that watches your Qogita monitor channels and
automatically analyses every price-drop / new-listing / back-in-stock
embed using Keepa + a built-in Amazon UK profit calculator.

Only posts a reply if the product passes ALL configured filters:
  - BSR ≤ 100,000 (configurable)
  - Est. monthly sales ≥ 50 (configurable)
  - ROI ≥ 15% (configurable)
  - Profit ≥ £1.00 (configurable)

If the product fails any filter, it still posts a brief "filtered out"
reply explaining why — so you never wonder why something was skipped.

Deploy on Railway (free tier works fine — it just needs to stay alive):
  1. Push this folder to a GitHub repo
  2. railway.app → New Project → Deploy from repo
  3. Set env vars in Railway's Variables tab

Env vars:
  DISCORD_BOT_TOKEN        - from Discord Developer Portal
  KEEPA_API_KEY            - your Keepa access key
  MONITORED_CHANNEL_IDS    - comma-separated Discord channel IDs
  VAT_REGISTERED           - "true" (default) or "false"
  MAX_BSR                  - default 100000
  MIN_MONTHLY_SALES        - default 50
  MIN_ROI_PCT              - default 15.0
  MIN_PROFIT_GBP           - default 1.0

Deps: pip install discord.py keepa requests
"""

import os
import re
import asyncio
import json
import requests
import discord
from urllib.parse import quote

import keepa_lookup
import profit_engine
import qogita_api
import price_watch
import sheet_scan

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

DISCORD_BOT_TOKEN     = os.getenv("DISCORD_BOT_TOKEN", "")
MONITORED_CHANNEL_IDS = {
    int(c.strip())
    for c in os.getenv("MONITORED_CHANNEL_IDS", "").split(",")
    if c.strip()
}

FILTERS = {
    "max_bsr":             int(os.getenv("MAX_BSR", "100000")),
    "min_monthly_sales":   int(os.getenv("MIN_MONTHLY_SALES", "50")),
    "min_roi_pct":         float(os.getenv("MIN_ROI_PCT", "15.0")),
    "min_profit_gbp":      float(os.getenv("MIN_PROFIT_GBP", "1.0")),
    "min_sellers":         int(os.getenv("MIN_SELLERS", "2")),
    "max_buybox_variance": float(os.getenv("MAX_BUYBOX_VARIANCE", "0.15")),
}

# Webhook to post passing leads to a separate Discord channel
CHECK_LEADS_WEBHOOK = os.getenv("CHECK_LEADS_WEBHOOK", "")

# Embed colours
COLOUR_PASS    = 0x00C853   # bright green — passes all filters
COLOUR_FAIL    = 0xE74C3C   # red — fails filters
COLOUR_NODATA  = 0x95A5A6   # grey — no Amazon listing found
COLOUR_ERROR   = 0xFF6B35   # orange — lookup error

# ---------------------------------------------------------------------------
# EMBED PARSING
# ---------------------------------------------------------------------------

def extract_embed_data(embed):
    """
    Pull barcode, cost price, and title from a Qogita monitor embed.
    Handles all field name variants across brand + category monitors.
    """
    barcode    = None
    cost_price = None
    title      = (embed.title or "").strip()

    # Strip emoji + prefix from title to get clean product name
    # e.g. "💵  PRICE DROP -12.3% — Maybelline Mascara" → "Maybelline Mascara"
    title_match = re.search(r"—\s*(.+)$", title)
    clean_title = title_match.group(1).strip() if title_match else title

    for field in (embed.fields or []):
        name_lower  = (field.name or "").lower()
        value       = (field.value or "")

        # Barcode / EAN / GTIN
        if barcode is None and any(k in name_lower for k in ("gtin", "ean", "barcode")):
            m = re.search(r"`?(\d{8,14})`?", value)
            if m:
                barcode = m.group(1)

        # New price — the cost we'll pay to Qogita
        if cost_price is None and "new price" in name_lower and "vat" not in name_lower:
            m = re.search(r"£\s*([\d.]+)", value)
            if m:
                cost_price = m.group(1)

    return barcode, cost_price, clean_title


def is_qogita_embed(embed):
    """
    Check if this embed is from one of our monitors.
    Covers: Qogita brand monitors, deep drop, Cocoon Centre, Notino, George/ASDA.
    """
    footer = (embed.footer.text if embed.footer else "") or ""
    title  = (embed.title or "").upper()
    footer_lower = footer.lower()

    # Footer-based detection
    if any(k in footer_lower for k in ("qogita", "cocooncenter", "notino",
                                        "george", "asda", "verycosmetics",
                                        "wholesale-cosmetics", "cherrycosmetics",
                                        "shure-cosmetics", "wholesale cosmetics",
                                        "rayburn")):
        return True

    # Title-based detection (works even if footer format changes)
    if any(k in title for k in (
        "PRICE DROP", "NEW LISTING", "BACK IN STOCK", "DEEP DROP",
        "NEW ON SALE", "PASSES FILTERS", "COCOON CENTRE", "NOTINO SALE",
        "GEORGE (ASDA)", "NEW —", "🆕", "🟢", "📉"
    )):
        return True

    return False

# ---------------------------------------------------------------------------
# DISCORD EMBED BUILDER
# ---------------------------------------------------------------------------

def _sas_title_url(title, cost_price):
    return (
        f"https://sas.selleramp.com/sas/lookup/"
        f"?search_term={quote(title)}&sas_cost_price={cost_price}"
    )


def _sas_ean_url(barcode, cost_price):
    return (
        f"https://sas.selleramp.com/sas/lookup/"
        f"?search_term={barcode}&sas_cost_price={cost_price}"
    )


def send_to_leads_webhook(embed, original_embed, graph_png=None):
    """
    Forward a passing product to the check-leads Discord channel
    via webhook. Includes the original Qogita alert embed + the
    profit analysis embed together in one message.
    """
    if not CHECK_LEADS_WEBHOOK:
        return
    try:
        payload = {
            "embeds": [
                {
                    "title":       original_embed.title,
                    "url":         original_embed.url,
                    "color":       original_embed.color.value if original_embed.color else 0,
                    "fields":      [{"name": f.name, "value": f.value, "inline": f.inline} for f in (original_embed.fields or [])],
                    "thumbnail":   {"url": original_embed.thumbnail.url} if original_embed.thumbnail else None,
                    "footer":      {"text": original_embed.footer.text} if original_embed.footer else None,
                    "timestamp":   original_embed.timestamp.isoformat() if original_embed.timestamp else None,
                },
                {
                    "title":   embed.title,
                    "url":     embed.url,
                    "color":   embed.color.value if embed.color else 0,
                    "fields":  [{"name": f.name, "value": f.value, "inline": f.inline} for f in (embed.fields or [])],
                    "thumbnail": {"url": embed.thumbnail.url} if embed.thumbnail else None,
                    "description": embed.description,
                }
            ]
        }
        # Remove None values from embeds
        payload["embeds"] = [
            {k: v for k, v in e.items() if v is not None}
            for e in payload["embeds"]
        ]

        def _post():
            if graph_png:
                # Attach the Keepa chart as a file and show it inside the analysis embed
                # (the image is downloaded here so the Keepa key never appears in Discord)
                payload["embeds"][-1]["image"] = {"url": "attachment://keepa.png"}
                return requests.post(
                    CHECK_LEADS_WEBHOOK,
                    data={"payload_json": json.dumps(payload)},
                    files={"files[0]": ("keepa.png", graph_png, "image/png")},
                    timeout=20,
                )
            return requests.post(CHECK_LEADS_WEBHOOK, json=payload, timeout=10)

        r = _post()
        if r.status_code == 429:
            import time
            time.sleep(float(r.json().get("retry_after", 5)) + 0.5)
            r = _post()
        r.raise_for_status()
        print(f"  Sent to check-leads webhook")
    except Exception as e:
        print(f"  [!] Failed to send to check-leads webhook: {e}")


def build_pass_embed(barcode, cost_price, keepa_data, profit_data, clean_title):
    roi     = profit_data["roi_pct"]
    profit  = profit_data["profit"]
    monthly = keepa_data.get("monthly_sales")
    bsr     = keepa_data.get("sales_rank")

    fields = [
        # Amazon data
        {"name": f"🛒 Sell ({keepa_data.get('sell_source') or 'Amazon'})", "value": f"£{profit_data['sell_price']:.2f}", "inline": True},
        {"name": "📊 BSR",            "value": f"{bsr:,}" if bsr else "-",           "inline": True},
        {"name": "📦 Est. Sales/mo",  "value": f"~{monthly:,}" if monthly else "-",  "inline": True},
        {"name": "🏪 Sellers",    "value": f"{keepa_data.get('fba_sellers', '-')}", "inline": True},
        {"name": "📈 BB 30d Avg",     "value": f"£{keepa_data['buybox_avg30']:.2f}" if keepa_data.get('buybox_avg30') else "-", "inline": True},
        {"name": "📈 BB 90d Avg",     "value": f"£{keepa_data['buybox_avg90']:.2f}" if keepa_data.get('buybox_avg90') else "-", "inline": True},
        # Cost & fees
        {"name": "💸 Qogita Cost (ex-VAT)", "value": f"£{profit_data['cost']/1.2:.2f}", "inline": True},
        {"name": "💸 Purchase Cost (inc-VAT)","value": f"£{profit_data['cost']:.2f}", "inline": True},
        {"name": "🏦 Referral Fee",            "value": f"£{profit_data['ref_fee']:.2f} ({profit_data['ref_pct']*100:.0f}%)", "inline": True},
        {"name": "📦 FBA Fee",                  "value": f"£{profit_data['fba_fee']:.2f}" if profit_data['fba_fee'] else "N/A", "inline": True},
        {"name": "💻 Digital Services",         "value": f"£{profit_data['dig_fee']:.2f}", "inline": True},
        {"name": "🧾 Total Fees",               "value": f"£{profit_data['total_fees']:.2f}", "inline": True},
        {"name": "🏛️ VAT on Fees (reclaim)",    "value": f"£{profit_data['vat_on_fees']:.2f}", "inline": True},
        {"name": "🏛️ VAT Due (HMRC)",           "value": f"£{profit_data['vat_due']:.2f}", "inline": True},
        {"name": "💰 Net Profit",     "value": f"**£{profit:.2f}**",    "inline": True},
        {"name": "📈 ROI",            "value": f"**{roi:.1f}%**",        "inline": True},
        {"name": "📐 Margin",         "value": f"{profit_data['margin_pct']:.1f}%", "inline": True},
        # ASIN
        {"name": "🔗 ASIN",           "value": f"[{keepa_data['asin']}]({keepa_data['amazon_url']})" if keepa_data.get("asin") else "-", "inline": True},
        # SAS links
        {"name": "🔍 SAS Title",      "value": f"[Search by title]({_sas_title_url(clean_title, str(round(profit_data['cost'],2)))})",    "inline": True},
        {"name": "🔍 SAS EAN",        "value": f"[Search by barcode]({_sas_ean_url(barcode, str(round(profit_data['cost'],2)))})" if barcode else "-", "inline": True},
    ]

    embed = discord.Embed(
        title=f"✅  PASSES FILTERS — {clean_title[:80]}",
        url=keepa_data.get("amazon_url"),
        color=COLOUR_PASS,
        description=(
            f"Filters: BSR ≤{FILTERS['max_bsr']:,} | "
            f"≥{FILTERS['min_monthly_sales']} sales/mo | "
            f"≥{FILTERS['min_roi_pct']}% ROI | "
            f"≥£{FILTERS['min_profit_gbp']} profit | "
            f"≥{FILTERS['min_sellers']} sellers | "
            f"≤{FILTERS['max_buybox_variance']*100:.0f}% BB variance"
        )
    )
    for f in fields:
        embed.add_field(**f)

    if keepa_data.get("image_url"):
        embed.set_thumbnail(url=keepa_data["image_url"])

    return embed


def build_fail_embed(barcode, cost_price, keepa_data, profit_data, clean_title, failure_reasons):
    bsr     = keepa_data.get("sales_rank") if keepa_data else None
    monthly = keepa_data.get("monthly_sales") if keepa_data else None
    roi     = profit_data["roi_pct"] if profit_data else None
    profit  = profit_data["profit"] if profit_data else None

    reasons_text = "\n".join(f"• {r}" for r in failure_reasons)

    fields = []
    if keepa_data:
        fields += [
            {"name": "🛒 Amazon Price",  "value": f"£{keepa_data['sell_price']:.2f}" if keepa_data.get("sell_price") else "-", "inline": True},
            {"name": "📊 BSR",           "value": f"{bsr:,}" if bsr else "-",          "inline": True},
            {"name": "📦 Est. Sales/mo", "value": f"~{monthly:,}" if monthly else "-", "inline": True},
        ]
    if profit_data:
        fields += [
            {"name": "💰 Profit",  "value": f"£{profit:.2f}" if profit else "-",  "inline": True},
            {"name": "📈 ROI",     "value": f"{roi:.1f}%" if roi else "-",         "inline": True},
        ]
    if barcode:
        fields.append({
            "name": "🔍 SAS EAN",
            "value": f"[Search by barcode]({_sas_ean_url(barcode, cost_price)})",
            "inline": True
        })

    embed = discord.Embed(
        title=f"❌  FILTERED OUT — {clean_title[:80]}",
        color=COLOUR_FAIL,
        description=f"**Why it was filtered:**\n{reasons_text}"
    )
    for f in fields:
        embed.add_field(**f)

    return embed


def build_nodata_embed(barcode, cost_price, clean_title, tried_title=False):
    desc = f"No Amazon UK listing found."
    if barcode:
        desc += f"\nBarcode tried: `{barcode}` (and zero-padded/stripped variants)"
    if tried_title:
        desc += f"\nTitle search also attempted — no match on Amazon UK."
    desc += f"\nProduct may not be listed on Amazon UK, or may be a bundle/multipack."

    fields = []
    if barcode:
        fields.append({"name": "🔍 SAS EAN",   "value": f"[Search by barcode]({_sas_ean_url(barcode, cost_price)})", "inline": True})
    if clean_title:
        fields.append({"name": "🔍 SAS Title", "value": f"[Search by title]({_sas_title_url(clean_title, cost_price)})", "inline": True})

    embed = discord.Embed(
        title=f"🔍  NOT ON AMAZON — {clean_title[:80]}",
        color=COLOUR_NODATA,
        description=desc,
    )
    for f in fields:
        embed.add_field(**f)
    return embed


def build_error_embed(clean_title, error_msg):
    return discord.Embed(
        title=f"⚠️  Keepa lookup failed — {clean_title[:60]}",
        color=COLOUR_ERROR,
        description=f"Error: `{error_msg[:200]}`\nTry checking manually in SellerAmp.",
    )

# ---------------------------------------------------------------------------
# BOT
# ---------------------------------------------------------------------------

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)


async def analyse_embed(message, embed):
    barcode, cost_price, clean_title = extract_embed_data(embed)

    if not cost_price:
        return  # can't calculate profit without a price

    print(f"  Analysing: {clean_title[:60]} | barcode={barcode} | cost=£{cost_price}")

    loop = asyncio.get_event_loop()

    # Step 1: Keepa lookup by barcode
    keepa_data = None
    tried_title = False

    if barcode:
        keepa_data = await loop.run_in_executor(None, lambda: keepa_lookup.lookup_by_ean(barcode, offers=True))

    # Step 2: fallback to title search if barcode didn't work
    if keepa_data is None and clean_title:
        print(f"  No barcode match — trying title search...")
        tried_title = True
        keepa_data = await loop.run_in_executor(
            None, lambda: keepa_lookup.lookup_by_title(clean_title, offers=True)
        )

    # Step 3: handle error
    if keepa_data and keepa_data.get("error"):
        reply = build_error_embed(clean_title, keepa_data["error"])
        await message.reply(embed=reply, mention_author=False)
        return

    # Step 4: no Amazon listing at all
    if keepa_data is None:
        reply = build_nodata_embed(barcode, cost_price, clean_title, tried_title)
        await message.reply(embed=reply, mention_author=False)
        return

    # Step 5: profit calculation
    profit_data = profit_engine.calculate(cost_price, keepa_data)

    # Step 6: filter check
    passed, failures = profit_engine.passes_filters(profit_data, keepa_data, FILTERS)

    # Step 7: send to check-leads webhook if passes, silently ignore if fails
    if passed and profit_data:
        reply = build_pass_embed(barcode, cost_price, keepa_data, profit_data, clean_title)
        graph_png = await loop.run_in_executor(
            None, keepa_lookup.graph_image, keepa_data.get("asin")
        )
        await loop.run_in_executor(None, send_to_leads_webhook, reply, embed, graph_png)
        print(f"  PASS: {clean_title[:50]} | ROI={profit_data['roi_pct']:.1f}% — sent to check-leads")
    else:
        print(f"  FAIL (ignored): {clean_title[:50]} | reasons: {', '.join(failures)}")


# ---------------------------------------------------------------------------
# !scan <qogita supplier-inventory link>  — scan one supplier's whole inventory
# ---------------------------------------------------------------------------

SCAN_ALLOWED_USER_IDS = {
    int(u) for u in os.getenv("SCAN_ALLOWED_USER_IDS", "").split(",") if u.strip().isdigit()
}
_scan_lock = asyncio.Lock()
_scan_state = {"stop": False, "code": None}


def _supplier_embed(code, p):
    inc = f"{float(p['price']) * 1.2:.2f}"
    tag = "📅 PRE-ORDER" if p.get("pre_order") else "🏭"
    e = discord.Embed(
        title=f"{tag}  SUPPLIER {code} — {(p.get('title') or p['gtin'])[:200]}",
        url=p.get("url") or f"https://www.qogita.com/supplier-inventory/{code}/",
        color=0x3498DB,
    )
    e.add_field(name="💰 New Price", value=f"**£{p['price']}**", inline=True)
    e.add_field(name="💷 Price (inc. VAT)", value=f"£{inc}", inline=True)
    e.add_field(name="🔢 GTIN / EAN", value=f"`{p['gtin']}`", inline=True)
    e.add_field(name="🏷️ Brand", value=p.get("brand") or "-", inline=True)
    e.add_field(name="📦 Pack Size", value=str(p["unit_size"]), inline=True)
    if p.get("pre_order"):
        e.add_field(name="📅 Pre-order", inline=True,
                    value=f"Yes{' · due ' + p['eta'] if p.get('eta') else ''}"
                          f"{' · ' + format(p['inventory'], ',') + ' units' if p['inventory'] else ''}")
    else:
        e.add_field(name="📊 Supplier Stock", value=f"{p['inventory']:,} units", inline=True)
    e.add_field(name="🧾 Price Tier", value=f"order ≥ {p['tier']}", inline=True)
    e.add_field(name="📑 Traceable", value="✅" if p["traceable"] else "—", inline=True)
    if p.get("image"):
        e.set_thumbnail(url=p["image"])
    e.set_footer(text=f"Qogita Supplier {code} Scan • qogita.com")
    return e


async def run_supplier_scan(message, code, include_preorders=True):
    loop = asyncio.get_event_loop()
    status = await message.reply(f"🏭 **Supplier `{code}`** — logging in to Qogita…", mention_author=False)

    async def say(text):
        try:
            await status.edit(content=text)
        except Exception:
            pass

    session = qogita_api.QogitaSession()
    try:
        await loop.run_in_executor(None, session.__enter__)
        await say(f"🏭 **Supplier `{code}`** — exporting Qogita offers (takes a few minutes)…")
        csv_text = await loop.run_in_executor(None, session.offer_export_csv)
        rows, seen = qogita_api.supplier_offers(csv_text, code, include_preorders)
        if not seen:
            await say(f"❌ Supplier `{code}` wasn't found in the Qogita offer export — check the link.")
            return
        if not rows:
            await say(f"ℹ️ Supplier `{code}` has no in-stock or pre-order offers right now.")
            return

        total, passes, checked, no_amz, pre_passes = len(rows), 0, 0, 0, 0
        results = []
        n_pre = sum(1 for p in rows if p.get("pre_order"))
        await say(f"🏭 **Supplier `{code}`** — {total - n_pre} in stock + {n_pre} pre-order products. Keepa-checking…")
        for p in rows:
            if _scan_state["stop"]:
                break
            p.update(await loop.run_in_executor(None, session.product_info, p["gtin"]))
            title = p.get("title") or p["gtin"]
            kd = await loop.run_in_executor(None, keepa_lookup.lookup_by_ean, p["gtin"])
            checked += 1
            row = {"gtin": p["gtin"], "title": title, "cost_ex_vat": p["price"],
                   "pre_order": "yes" if p.get("pre_order") else "", "pre_order_eta": p.get("eta", ""),
                   "asin": "", "sell_price": "", "sell_source": "", "profit": "", "roi_pct": "", "result": ""}
            if not kd or kd.get("error"):
                no_amz += 1
                row["result"] = "no Amazon match" if not kd else f"error: {kd['error'][:60]}"
            else:
                pdata = profit_engine.calculate(p["price"], kd)
                ok, fails = profit_engine.passes_filters(pdata, kd, FILTERS)
                # Cheap pass can't see the true cheapest FBA price. If the product is
                # within reach (FBA usually sits above the cheapest FBM offer), re-fetch
                # it with live offers and decide on the exact FBA price.
                if pdata and kd.get("asin") and not kd.get("offers_checked") and \
                        pdata["profit"] >= FILTERS["min_profit_gbp"] - 2.0:
                    kd2 = await loop.run_in_executor(None, keepa_lookup.lookup_by_asin, kd["asin"])
                    if kd2 and not kd2.get("error") and kd2.get("sell_price"):
                        kd = kd2
                        pdata = profit_engine.calculate(p["price"], kd)
                        ok, fails = profit_engine.passes_filters(pdata, kd, FILTERS)
                row.update(asin=kd.get("asin", ""), sell_price=kd.get("sell_price", ""),
                           sell_source=kd.get("sell_source", ""),
                           profit=f"{pdata['profit']:.2f}" if pdata else "",
                           roi_pct=f"{pdata['roi_pct']:.1f}" if pdata else "")
                if ok and pdata:
                    passes += 1
                    pre_passes += 1 if p.get("pre_order") else 0
                    row["result"] = "PASS"
                    reply = build_pass_embed(p["gtin"], p["price"], kd, pdata, title)
                    graph = await loop.run_in_executor(None, keepa_lookup.graph_image, kd.get("asin"))
                    await loop.run_in_executor(None, send_to_leads_webhook, reply,
                                               _supplier_embed(code, p), graph)
                else:
                    row["result"] = "; ".join(fails)[:200]
                print(f"  [scan {code}] {p['gtin']} {title[:50]} | sell £{kd.get('sell_price')} "
                      f"({kd.get('sell_source', '')}) cost £{p['price']} -> "
                      f"{'PASS' if ok and pdata else 'FAIL: ' + '; '.join(fails)[:160]}")
            results.append(row)
            if checked % 10 == 0 or checked == total:
                await say(f"🏭 **Supplier `{code}`** — checked {checked}/{total} · "
                          f"✅ {passes} leads · {no_amz} not on Amazon")

        # Summary + CSV of everything checked
        import csv, io
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=list(results[0].keys()) if results else ["gtin"])
        w.writeheader(); w.writerows(results)
        stopped = " (stopped early)" if _scan_state["stop"] else ""
        await message.reply(
            f"🏁 **Supplier `{code}` scan done{stopped}** — {checked}/{total} checked · "
            f"✅ **{passes} leads** sent to check-leads"
            f"{f' ({pre_passes} pre-order)' if pre_passes else ''} · {no_amz} not on Amazon.",
            file=discord.File(io.BytesIO(buf.getvalue().encode()), filename=f"qogita_{code}_scan.csv"),
            mention_author=False,
        )
    except Exception as e:
        print(f"[scan] {code} failed: {e}")
        await say(f"❌ Supplier `{code}` scan failed: {str(e)[:300]}")
    finally:
        await loop.run_in_executor(None, session.__exit__, None, None, None)


def _sheet_embed(supplier, p, prices_inc_vat):
    ex = p["price"]
    e = discord.Embed(title=f"📄 {supplier} — {(p.get('title') or p['gtin'])[:200]}", color=0x9B59B6)
    e.add_field(name="💰 Cost (ex VAT)", value=f"**£{ex:.2f}**", inline=True)
    e.add_field(name="💷 Cost (inc. VAT)", value=f"£{ex * 1.2:.2f}", inline=True)
    e.add_field(name="🔢 EAN", value=f"`{p['gtin']}`", inline=True)
    if p.get("brand"):
        e.add_field(name="🏷️ Brand", value=p["brand"], inline=True)
    if p.get("stock"):
        e.add_field(name="📊 Supplier Stock", value=str(p["stock"]), inline=True)
    e.set_footer(text=f"Supplier list scan • {supplier}"
                      + (" • sheet prices were inc VAT" if prices_inc_vat else ""))
    return e


async def run_sheet_scan(message, att, prices_inc_vat=False):
    loop = asyncio.get_event_loop()
    fname = att.filename
    supplier = re.sub(r"[_\-]+", " ", fname.rsplit(".", 1)[0]).strip()[:80]
    status = await message.reply(f"📄 **{supplier}** — reading the sheet…", mention_author=False)

    async def say(text):
        try:
            await status.edit(content=text)
        except Exception:
            pass

    try:
        data = await att.read()
        rows, info = await loop.run_in_executor(None, sheet_scan.parse, data, fname)
    except Exception as e:
        await say(f"❌ Couldn't read `{fname}`: {str(e)[:300]}")
        return
    if not rows:
        await say(f"❌ No products with an EAN and a price found in `{fname}`.")
        return
    if prices_inc_vat:
        for p in rows:
            p["price"] = round(p["price"] / 1.2, 4)
    total, checked, passes, no_amz, results = len(rows), 0, 0, 0, []
    await say(f"📄 **{supplier}** — {total} products (EAN: *{info['ean_col']}*, price: *{info['price_col']}*, "
              f"{'inc → ex VAT' if prices_inc_vat else 'ex VAT'}). Keepa-checking…")
    for p in rows:
        if _scan_state["stop"]:
            break
        title = p.get("title") or p["gtin"]
        kd = await loop.run_in_executor(None, keepa_lookup.lookup_by_ean, p["gtin"])
        checked += 1
        row = {"ean": p["gtin"], "title": title, "cost_ex_vat": f"{p['price']:.2f}", "asin": "",
               "sell_price": "", "sell_source": "", "profit": "", "roi_pct": "", "bsr": "",
               "monthly_sales": "", "result": ""}
        if not kd or kd.get("error"):
            no_amz += 1
            row["result"] = "no Amazon match" if not kd else f"error: {kd['error'][:60]}"
        else:
            pdata = profit_engine.calculate(f"{p['price']:.2f}", kd)
            ok, fails = profit_engine.passes_filters(pdata, kd, FILTERS)
            if pdata and kd.get("asin") and not kd.get("offers_checked") and \
                    pdata["profit"] >= FILTERS["min_profit_gbp"] - 2.0:
                kd2 = await loop.run_in_executor(None, keepa_lookup.lookup_by_asin, kd["asin"])
                if kd2 and not kd2.get("error") and kd2.get("sell_price"):
                    kd = kd2
                    pdata = profit_engine.calculate(f"{p['price']:.2f}", kd)
                    ok, fails = profit_engine.passes_filters(pdata, kd, FILTERS)
            row.update(asin=kd.get("asin", ""), sell_price=kd.get("sell_price", ""),
                       sell_source=kd.get("sell_source", ""), bsr=kd.get("sales_rank") or "",
                       monthly_sales=kd.get("monthly_sales") or "",
                       profit=f"{pdata['profit']:.2f}" if pdata else "",
                       roi_pct=f"{pdata['roi_pct']:.1f}" if pdata else "")
            if ok and pdata:
                passes += 1
                row["result"] = "PASS"
                reply = build_pass_embed(p["gtin"], f"{p['price']:.2f}", kd, pdata, title)
                graph = await loop.run_in_executor(None, keepa_lookup.graph_image, kd.get("asin"))
                await loop.run_in_executor(None, send_to_leads_webhook, reply,
                                           _sheet_embed(supplier, p, prices_inc_vat), graph)
            else:
                row["result"] = "; ".join(fails)[:200]
            print(f"  [sheet] {p['gtin']} {title[:50]} | sell £{kd.get('sell_price')} "
                  f"({kd.get('sell_source', '')}) cost £{p['price']:.2f} -> "
                  f"{'PASS' if ok and pdata else 'FAIL: ' + '; '.join(fails)[:160]}")
        results.append(row)
        if checked % 10 == 0 or checked == total:
            await say(f"📄 **{supplier}** — checked {checked}/{total} · ✅ {passes} leads · "
                      f"{no_amz} not on Amazon")
    import csv, io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(results[0].keys()) if results else ["ean"])
    w.writeheader(); w.writerows(results)
    stopped = " (stopped early)" if _scan_state["stop"] else ""
    safe = re.sub(r"[^A-Za-z0-9]+", "_", supplier).strip("_") or "supplier"
    await message.reply(
        f"🏁 **{supplier} scan done{stopped}** — {checked}/{total} checked · ✅ **{passes} leads** "
        f"sent to check-leads · {no_amz} not on Amazon.",
        file=discord.File(io.BytesIO(buf.getvalue().encode()), filename=f"{safe}_scan.csv"),
        mention_author=False,
    )


async def run_check(message, args):
    """!check <EAN or ASIN> <cost ex VAT> — full profit breakdown for one product."""
    parts = args.split()
    if len(parts) < 2:
        await message.reply("Usage: `!check <EAN> <Qogita price ex VAT>` e.g. `!check 3600531608729 3.81`",
                            mention_author=False)
        return
    code, cost = parts[0], parts[1].replace("£", "")
    loop = asyncio.get_event_loop()
    kd = await loop.run_in_executor(None, lambda: keepa_lookup.lookup_by_ean(code, offers=True))
    if not kd or kd.get("error"):
        await message.reply(f"❌ No Amazon UK match for `{code}`" + (f" ({kd['error'][:80]})" if kd else ""),
                            mention_author=False)
        return
    pdata = profit_engine.calculate(cost, kd)
    if not pdata:
        await message.reply("❌ Couldn't calculate profit (no Amazon sell price?)", mention_author=False)
        return
    ok, fails = profit_engine.passes_filters(pdata, kd, FILTERS)
    fp = lambda v: f"£{v:.2f}" if isinstance(v, (int, float)) else "—"
    e = discord.Embed(title=f"{'✅ PASS' if ok else '❌ FAIL'} — {(kd.get('title') or code)[:200]}",
                      url=f"https://www.amazon.co.uk/dp/{kd.get('asin')}",
                      color=0x00C853 if ok else 0xE53935)
    e.add_field(name="🔢 ASIN", value=f"`{kd.get('asin')}`", inline=True)
    e.add_field(name=f"🛒 Sell ({kd.get('sell_source') or '?'})", value=fp(kd.get("sell_price")), inline=True)
    e.add_field(name="🏷️ FBA / FBM low", value=f"{fp(kd.get('fba_price'))} / {fp(kd.get('fbm_price'))}", inline=True)
    e.add_field(name="💷 Cost inc VAT", value=fp(pdata["cost"]), inline=True)
    e.add_field(name="💸 Fees", value=f"{fp(pdata['total_fees'])} (ref {pdata['ref_pct']*100:.0f}%, FBA {fp(pdata['fba_fee'])})", inline=True)
    e.add_field(name="🧾 VAT due", value=fp(pdata["vat_due"]), inline=True)
    e.add_field(name="💰 Profit", value=fp(pdata["profit"]), inline=True)
    e.add_field(name="📈 ROI", value=f"{pdata['roi_pct']:.0f}%" if pdata.get("roi_pct") is not None else "—", inline=True)
    e.add_field(name="📊 BSR · sales/mo", value=f"{kd.get('sales_rank') or '—'} · {kd.get('monthly_sales') or '—'}", inline=True)
    e.add_field(name="📈 BB avg 30d / 90d", value=f"{fp(kd.get('buybox_avg30'))} / {fp(kd.get('buybox_avg90'))}", inline=True)
    e.add_field(name="👥 Sellers (FBA)", value=f"{kd.get('fba_sellers') or '—'} ({kd.get('fba_offer_count') if kd.get('fba_offer_count') is not None else '?'} FBA)", inline=True)
    if fails:
        e.add_field(name="⛔ Failed because", value="\n".join(f"• {f}" for f in fails)[:1000], inline=False)
    e.set_footer(text="Same Keepa data, profit maths and filters as check-leads")
    await message.reply(embed=e, mention_author=False)


async def run_watch_command(message, low, text):
    loop = asyncio.get_running_loop()
    if low.startswith("!watches"):
        ws = price_watch.load()
        if not ws:
            await message.reply("No price watches. Add one with `!watch <qogita link> <price>`.",
                                mention_author=False)
            return
        lines = []
        for i, w in enumerate(ws, 1):
            now = f"£{w['last_price']:.2f}" if w.get("last_price") is not None else "no offers"
            mov = f" · MOV ≤ £{w['max_mov']:,.0f}" if w.get("max_mov") else ""
            hit = " ✅" if w.get("last_price") is not None and w["last_price"] <= w["target"] else ""
            lines.append(f"**{i}.** [{w['name'][:60]}]({w['url']}) — now **{now}**, "
                         f"target £{w['target']:.2f}{mov}{hit}")
        e = discord.Embed(title=f"👀 Qogita price watches ({len(ws)})", description="\n".join(lines)[:4000],
                          color=0x3498DB)
        e.set_footer(text=f"Checked every {price_watch.WATCH_INTERVAL_MIN} min · !unwatch <number> to remove")
        await message.reply(embed=e, mention_author=False)
        return
    if low.startswith("!unwatch"):
        key = text[8:].strip()
        gone = price_watch.remove_watch(key) if key else []
        await message.reply(("🗑️ Removed: " + ", ".join(w["name"][:60] for w in gone)) if gone
                            else "Usage: `!unwatch <number from !watches or GTIN>`", mention_author=False)
        return
    parsed = price_watch.parse_watch_args(text[6:])
    if not parsed:
        await message.reply("Usage: `!watch <qogita product link or GTIN> <target price>`\n"
                            "e.g. `!watch https://www.qogita.com/products/5K77DD/... 1.50`\n"
                            "Add `mov500` to only count prices you can get with a £500 MOV.",
                            mention_author=False)
        return
    ref, target, max_mov = parsed
    note = await message.reply("🔎 Looking up the product on Qogita…", mention_author=False)
    try:
        w, now = await loop.run_in_executor(None, price_watch.add_watch, ref, target, max_mov,
                                            message.channel.id, message.author.id)
    except Exception as ex:
        await note.edit(content=f"❌ Couldn't add the watch: {ex}")
        return
    e = discord.Embed(title=f"👀 Watching: {w['name'][:200]}", url=w["url"], color=0x3498DB)
    e.add_field(name="🎯 Alert at", value=f"£{target:.2f} or below"
                + (f" (MOV ≤ £{max_mov:,.0f})" if max_mov else ""), inline=True)
    e.add_field(name="💷 Cheapest now", value=(f"£{now['price']:.2f} (£{now['mov']:,.0f} MOV, "
                                              f"{now.get('supplier') or '?'})") if now else "No offers",
                inline=True)
    e.add_field(name="🔢 GTIN", value=f"`{w['gtin']}`", inline=True)
    where = ("the price-watch webhook" if price_watch.PRICE_WATCH_WEBHOOK else "this channel") + \
        (f", tagging {price_watch.WATCH_MENTION}" if price_watch.WATCH_MENTION else "")
    e.set_footer(text=f"Checks every {price_watch.WATCH_INTERVAL_MIN} min · alerts go to {where}")
    if w.get("image"):
        e.set_thumbnail(url=w["image"])
    await note.edit(content=None, embed=e)
    if now and now["price"] <= target:
        await message.channel.send("ℹ️ It's already at or below your target — you'll get an alert on the next check.")


async def price_watch_loop():
    await client.wait_until_ready()
    loop = asyncio.get_running_loop()
    while not client.is_closed():
        try:
            alerts = await loop.run_in_executor(None, price_watch.run_cycle)
            for w, o in alerts:
                emb = price_watch.alert_embed(w, o)
                sent = False
                if price_watch.PRICE_WATCH_WEBHOOK:
                    sent = await loop.run_in_executor(None, price_watch.post_webhook, emb, w.get("user_id"))
                if not sent:
                    ch = client.get_channel(w.get("channel_id"))
                    if ch:
                        await ch.send(content=price_watch.WATCH_MENTION or None,
                                      embed=discord.Embed.from_dict(emb),
                                      allowed_mentions=discord.AllowedMentions(everyone=True))
        except Exception as ex:
            print(f"[watch] cycle error: {ex}")
        await asyncio.sleep(price_watch.WATCH_INTERVAL_MIN * 60)


async def handle_command(message):
    text = (message.content or "").strip()
    low = text.lower()
    if re.match(r"!(watch|watches|unwatch)\b", low):
        if SCAN_ALLOWED_USER_IDS and message.author.id not in SCAN_ALLOWED_USER_IDS:
            return True
        await run_watch_command(message, low, text)
        return True
    if low.startswith("!check"):
        if SCAN_ALLOWED_USER_IDS and message.author.id not in SCAN_ALLOWED_USER_IDS:
            return True
        await run_check(message, text[6:])
        return True
    if low.startswith("!sheet"):
        if SCAN_ALLOWED_USER_IDS and message.author.id not in SCAN_ALLOWED_USER_IDS:
            return True
        att = next((a for a in message.attachments
                    if a.filename.lower().endswith((".xlsx", ".xlsm", ".csv"))), None)
        if not att:
            await message.reply("Attach the supplier's price list (.xlsx or .csv) to the `!sheet` message.\n"
                                "Prices are read as **ex VAT** — add `inc` if the sheet's prices include VAT.",
                                mention_author=False)
            return True
        if _scan_lock.locked():
            await message.reply(f"⏳ A scan of `{_scan_state['code']}` is already running — "
                                f"wait for it or send `!stopscan`.", mention_author=False)
            return True
        inc = "inc" in low.split()
        async with _scan_lock:
            _scan_state.update(stop=False, code=att.filename)
            await run_sheet_scan(message, att, inc)
        return True
    if not (low.startswith("!scan") or low.startswith("!stopscan")):
        return False
    if SCAN_ALLOWED_USER_IDS and message.author.id not in SCAN_ALLOWED_USER_IDS:
        await message.reply("⛔ You're not allowed to run scans.", mention_author=False)
        return True
    if low.startswith("!stopscan"):
        if _scan_lock.locked():
            _scan_state["stop"] = True
            await message.reply(f"🛑 Stopping the `{_scan_state['code']}` scan after the current product…",
                                mention_author=False)
        else:
            await message.reply("No scan is running.", mention_author=False)
        return True
    args = text[5:]
    include_pre = not any(w in args.lower().split() for w in ("nopre", "instock", "no-preorders"))
    code = qogita_api.parse_supplier_code(" ".join(w for w in args.split()
                                                   if w.lower() not in ("nopre", "instock", "no-preorders")))
    if not code:
        await message.reply("Usage: `!scan https://www.qogita.com/supplier-inventory/XXXXXX/` "
                            "(add `nopre` to skip pre-orders, or `!stopscan`)", mention_author=False)
        return True
    if _scan_lock.locked():
        await message.reply(f"⏳ A scan of `{_scan_state['code']}` is already running — "
                            f"wait for it or send `!stopscan`.", mention_author=False)
        return True
    async with _scan_lock:
        _scan_state.update(stop=False, code=code)
        await run_supplier_scan(message, code, include_pre)
    return True


_watch_task = None


@client.event
async def on_ready():
    print(f"Logged in as {client.user}")
    print(f"Filters: {FILTERS}")
    print(f"Watching {len(MONITORED_CHANNEL_IDS)} channel(s): {MONITORED_CHANNEL_IDS}")
    global _watch_task
    if _watch_task is None:
        print(f"[watch] price watches stored in {price_watch.WATCH_FILE}: {len(price_watch.load())}")
        _watch_task = asyncio.create_task(price_watch_loop())


@client.event
async def on_message(message):
    # Debug: log every message so we can see what the bot receives
    print(f"[MSG] channel={message.channel.id} webhook_id={message.webhook_id} embeds={len(message.embeds)}")

    # Commands typed by a person: !scan <link>, !stopscan
    if message.webhook_id is None:
        if not message.author.bot:
            await handle_command(message)
        return

    if MONITORED_CHANNEL_IDS and message.channel.id not in MONITORED_CHANNEL_IDS:
        print(f"[SKIP] channel {message.channel.id} not in monitored list")
        return

    if not message.embeds:
        return

    for embed in message.embeds:
        footer = (embed.footer.text if embed.footer else "") or ""
        print(f"[EMBED] footer={footer!r} title={str(embed.title or '')[:60]!r}")
        if is_qogita_embed(embed):
            print(f"[MATCH] Recognised — analysing...")
            await analyse_embed(message, embed)
        else:
            print(f"[SKIP] Embed not recognised by is_qogita_embed")


if __name__ == "__main__":
    if not DISCORD_BOT_TOKEN:
        raise SystemExit("[!] DISCORD_BOT_TOKEN not set")
    client.run(DISCORD_BOT_TOKEN)
