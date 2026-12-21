"""
Read a supplier's wholesale price list (.xlsx / .xls-as-xlsx / .csv) for the !sheet command.

Finds the header row by itself (EAN / Barcode / GTIN + a price column), so
offer sheets with logos, notes and summary boxes above the table still work.
"""
import csv, io, re

EAN_HDR   = re.compile(r"\b(ean|barcode|bar code|gtin|upc|ean ?code|ean13)\b", re.I)
PRICE_HDR = re.compile(r"(price|cost|unit ?price|net|trade|wsp|£)", re.I)
TITLE_HDR = re.compile(r"(product|description|title|item|name)", re.I)
BRAND_HDR = re.compile(r"\bbrand\b", re.I)
STOCK_HDR = re.compile(r"(stock|qty available|available|quantity|qty|units)", re.I)
SKIP_PRICE = re.compile(r"(rrp|retail|order|total|value|sell|amazon)", re.I)


def _rows(data, filename):
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        best = []
        for ws in wb.worksheets:                     # the sheet with the most rows
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            if len(rows) > len(best):
                best = rows
        return best
    text = data.decode("utf-8-sig", errors="replace")
    dialect = csv.Sniffer().sniff(text[:5000], delimiters=",;\t|") if text.strip() else csv.excel
    return [r for r in csv.reader(io.StringIO(text), dialect)]


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _ean(v):
    s = _cell(v).replace(" ", "").lstrip("'")
    if re.fullmatch(r"\d+(\.0+)?", s):
        s = s.split(".")[0]
    elif re.fullmatch(r"\d(\.\d+)?[eE]\+\d+", s):     # 3.61E+12 from Excel
        s = str(int(float(s)))
    return s if re.fullmatch(r"\d{8,14}", s) else ""


def _price(v):
    s = _cell(v).replace("£", "").replace("€", "").replace(",", "").strip()
    try:
        p = float(s)
        return p if p > 0 else None
    except ValueError:
        return None


def parse(data, filename):
    """-> (products, info). products: [{gtin, title, brand, price, stock}]"""
    rows = _rows(data, filename)
    hdr_i, cols = None, {}
    for i, r in enumerate(rows[:60]):
        cells = [_cell(c) for c in r]
        ean = next((j for j, c in enumerate(cells) if c and EAN_HDR.search(c)), None)
        prices = [j for j, c in enumerate(cells) if c and PRICE_HDR.search(c) and not SKIP_PRICE.search(c)]
        if ean is not None and prices:
            hdr_i = i
            cols = {"ean": ean, "price": prices[0],
                    "title": next((j for j, c in enumerate(cells) if j not in (ean, prices[0])
                                   and c and TITLE_HDR.search(c)), None),
                    "brand": next((j for j, c in enumerate(cells) if c and BRAND_HDR.search(c)), None),
                    "stock": next((j for j, c in enumerate(cells) if j not in (ean, prices[0])
                                   and c and STOCK_HDR.search(c) and not re.search("order", c, re.I)), None)}
            break
    if hdr_i is None:
        raise ValueError("Couldn't find the header row - the sheet needs an EAN/Barcode column "
                         "and a price column.")
    header = [_cell(c) for c in rows[hdr_i]]
    title_line = next((_cell(r[0]) for r in rows[:hdr_i] if r and _cell(r[0])
                       and re.search(r"offer|list|stock|price", _cell(r[0]), re.I)), "")
    seen, out, skipped = set(), [], 0
    for r in rows[hdr_i + 1:]:
        get = lambda k: r[cols[k]] if cols.get(k) is not None and cols[k] < len(r) else None
        g, p = _ean(get("ean")), _price(get("price"))
        if not g or p is None:
            if any(_cell(c) for c in r):
                skipped += 1
            continue
        if g in seen:
            continue
        seen.add(g)
        stock = _cell(get("stock"))
        out.append({"gtin": g, "title": _cell(get("title")), "brand": _cell(get("brand")),
                    "price": p, "stock": stock})
    return out, {"ean_col": header[cols["ean"]], "price_col": header[cols["price"]],
                 "title_col": header[cols["title"]] if cols.get("title") is not None else "",
                 "title_line": title_line, "skipped": skipped}
