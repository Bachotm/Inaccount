"""Каталог (ценови листи): запис на артикули, надценки, импорт от Excel/CSV, кеш на снимки."""
import hashlib
import os
import re
import time
import urllib.request
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

import db
from db import dec

FIELDS = {  # поле -> (етикет, синоними на колони)
    "brand": ("Марка", ["марка", "brand", "производител", "manufacturer", "vendor"]),
    "model": ("Модел / код", ["модел", "model", "код", "code", "sku", "артикул", "partnumber", "pn", "каталоженномер", "productcode", "референция", "reference"]),
    "name": ("Описание", ["описание", "наименование", "име", "name", "description", "продукт", "product", "title"]),
    "cost": ("Цена (доставна / дилърска)", ["дилърскацена", "дилърска", "цена", "price", "доставнацена", "единичнацена", "netprice", "dealerprice", "цена без ддс", "ценабезддс", "ценаeur", "цена€"]),
    "rrp": ("Препоръчителна цена", ["препоръчителна", "препоръчителнацена", "rrp", "msrp", "крайнацена", "retail", "дребно"]),
    "unit": ("Мярка", ["мярка", "unit", "ед", "единица", "мернаединица"]),
    "category": ("Категория", ["категория", "category", "група", "group"]),
    "stock": ("Наличност", ["наличност", "stock", "availability", "количество", "qty"]),
    "url": ("Линк", ["линк", "url", "link"]),
    "image_url": ("Снимка (URL)", ["снимка", "image", "imageurl", "img", "picture"]),
}


def norm(s):
    return re.sub(r"[\s_\-.,:№#/()€]", "", str(s or "").lower())


def guess_mapping(columns):
    cols = {norm(c): c for c in columns}
    out = {}
    for field, (_, names) in FIELDS.items():
        for n in names:
            n = norm(n)
            hit = cols.get(n) or next((orig for k, orig in cols.items() if n and n in k and orig not in out.values()), None)
            if hit and hit not in out.values():
                out[field] = hit
                break
    return out


def skey(model, name):
    k = (model or "").strip().upper()
    return k if k else "N:" + (name or "").strip().casefold()[:120]


def money_in(v):
    """Цена от файл/сайт: '1 234,50 лв.' -> Decimal('1234.50')."""
    s = str(v or "").replace(" ", " ")
    m = re.search(r"-?\d[\d\s.,]*", s)
    if not m:
        return None
    t = m.group(0).replace(" ", "").rstrip(".,")
    if "," in t and "." in t:
        t = t.replace(",", "") if t.rfind(".") > t.rfind(",") else t.replace(".", "").replace(",", ".")
    elif t.count(",") == 1:
        t = t.replace(",", ".")
    elif t.count(".") > 1:
        a, b = t.rsplit(".", 1)
        t = a.replace(".", "") + "." + b
    try:
        return Decimal(t)
    except Exception:
        return None


def upsert_items(con, company_id, source_id, items, deactivate_missing=True):
    """items: dict(brand, model, name, description, cost, rrp, unit, category, stock, url, image_url, ext_id, currency).
    Връща (нови, обновени)."""
    now = datetime.now().isoformat(timespec="seconds")
    existing = {r["skey"]: r["id"] for r in con.execute("SELECT id, skey FROM catalog_items WHERE source_id=?", (source_id,))}
    seen, new, upd = set(), 0, 0
    for it in items:
        k = skey(it.get("model"), it.get("name"))
        if k in seen or k in ("N:",):
            continue
        seen.add(k)
        vals = {f: (str(it[f]) if it.get(f) is not None else None) for f in
                ("brand", "model", "name", "description", "cost", "rrp", "unit", "category", "stock", "url", "image_url", "ext_id", "currency")}
        vals["unit"] = vals["unit"] or "бр."
        vals["currency"] = vals["currency"] or "EUR"
        if k in existing:
            # празна стойност от източника не изтрива вече известна (напр. марка от предишна синхронизация)
            sets = {f: v for f, v in vals.items() if v not in (None, "")}
            con.execute(f"UPDATE catalog_items SET {', '.join(f'{f}=?' for f in sets)}, active=1, updated_at=? WHERE id=?",
                        [*sets.values(), now, existing[k]])
            upd += 1
        else:
            con.execute(f"INSERT INTO catalog_items(company_id, source_id, skey, {', '.join(vals)}, updated_at) "
                        f"VALUES (?,?,?,{','.join('?' * len(vals))},?)", [company_id, source_id, k, *vals.values(), now])
            new += 1
    if deactivate_missing and seen:
        gone = [i for k, i in existing.items() if k not in seen]
        con.executemany("UPDATE catalog_items SET active=0 WHERE id=?", [(i,) for i in gone])
    return new, upd


# ---------- надценки ----------
def parse_brand_markups(text):
    """'Hikvision=25, Ezviz = 30%' -> {'hikvision': Decimal(25), ...}"""
    out = {}
    for part in re.split(r"[,;\n]+", text or ""):
        if "=" in part:
            b, v = part.split("=", 1)
            m = dec(v.replace("%", ""), "")
            if b.strip() and v.strip():
                out[b.strip().casefold()] = m
    return out


def sale_price(cost, brand, source, default_markup="0"):
    """Продажна цена без ДДС = доставна × (1 + надценка). Надценка: по марка -> на източника -> по подразбиране."""
    c = dec(cost)
    bm = parse_brand_markups((source or {}).get("brand_markups"))
    mk = bm.get((brand or "").strip().casefold())
    if mk is None:
        src_mk = (source or {}).get("markup")
        mk = dec(src_mk) if src_mk not in (None, "") else dec(default_markup)
    return (c * (Decimal(100) + mk) / Decimal(100)).quantize(Decimal("0.01"), ROUND_HALF_UP), mk


def net_cost(item, source):
    """Доставната цена без ДДС (ако източникът е с цени с ДДС)."""
    c = dec(item.get("cost"))
    if source and source.get("prices_with_vat"):
        rate = dec(item.get("vat_rate"), "20") if item.get("vat_rate") else Decimal(20)
        c = (c * Decimal(100) / (Decimal(100) + rate)).quantize(Decimal("0.0001"), ROUND_HALF_UP)
    return c


# ---------- импорт от файл ----------
def read_table(path):
    """Първият лист (или CSV) като (колони, редове). Заглавният ред се търси в първите 30 реда."""
    ext = os.path.splitext(path)[1].lower()
    rows = []
    if ext in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.worksheets[0]
        for r in ws.iter_rows(values_only=True):
            rows.append(["" if c is None else str(c).strip() for c in r])
            if len(rows) > 100000:
                break
    elif ext == ".csv":
        import csv
        import importer
        text = importer._decode(open(path, "rb").read())
        try:
            dialect = csv.Sniffer().sniff(text[:5000], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        rows = [[c.strip() for c in r] for r in csv.reader(text.splitlines(), dialect)]
    elif ext == ".pdf":
        return read_pdf(path)
    else:
        raise RuntimeError("Поддържат се .xlsx, .csv и .pdf файлове.")
    best, best_i = 0, 0
    for i, r in enumerate(rows[:30]):
        score = sum(1 for c in r if c and not money_in(c) and len(c) < 60)
        score += 3 * len(guess_mapping(r))
        if score > best:
            best, best_i = score, i
    if not rows:
        return [], []
    head = [h or f"Колона {j + 1}" for j, h in enumerate(rows[best_i])]
    data = [dict(zip(head, r)) for r in rows[best_i + 1:] if any(c for c in r)]
    return head, data


PDF_IMG_DIR = os.path.join(db.DATA_DIR, "catalog_img", "pdf")


def read_pdf(path):
    """PDF ценова листа -> (колони, редове); резултатът се кешира до файла (разборът на голям PDF отнема ~0.3 с/стр.)."""
    import json
    cache = path + ".json"
    if os.path.exists(cache) and os.path.getmtime(cache) >= os.path.getmtime(path):
        with open(cache, encoding="utf-8") as f:
            head, data = json.load(f)
        return head, data
    import pdf_pricelist
    head, data = pdf_pricelist.parse(path, image_dir=PDF_IMG_DIR, image_url_prefix="/cimg/")
    if not data:
        raise RuntimeError("Не е намерена таблица с цени. PDF-ът трябва да има текст (не сканиран) и заглавен ред "
                           "с колони като „Модел“, „Описание“, „Цена“.")
    with open(cache, "w", encoding="utf-8") as f:
        json.dump([head, data], f, ensure_ascii=False)
    return head, data


def local_image(url):
    """Път до снимка, изрязана от PDF ценова листа (/cimg/<hash>.png), или None."""
    m = re.fullmatch(r"/cimg/([0-9a-f]{24}\.png)", url or "")
    if not m:
        return None
    p = os.path.join(PDF_IMG_DIR, m.group(1))
    return p if os.path.exists(p) else None


def items_from_table(data, mapping, default_brand=""):
    out = []
    for r in data:
        g = lambda f: str(r.get(mapping[f], "") or "").strip() if mapping.get(f) else ""
        name, model = g("name"), g("model")
        cost = money_in(g("cost")) if mapping.get("cost") else None
        if not (name or model) or cost is None:
            continue
        rrp = money_in(g("rrp")) if mapping.get("rrp") else None
        out.append({"brand": g("brand") or default_brand, "model": model, "name": name or model, "cost": cost, "rrp": rrp,
                    "unit": g("unit"), "category": g("category"), "stock": g("stock"), "url": g("url"), "image_url": g("image_url")})
    return out


# ---------- снимки ----------
def cached_image(url, max_bytes=4 * 1024 * 1024):
    """Сваля и кешира снимка за PDF. Връща локален път или None."""
    if url and url.startswith("/cimg/"):
        return local_image(url)
    if not url or not re.match(r"^https?://", url):
        return None
    d = os.path.join(db.DATA_DIR, "catalog_img")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, hashlib.sha1(url.encode()).hexdigest() + ".png")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < 30 * 86400:
        return path
    fail = path + ".fail"  # недостъпна снимка: следващ опит след 1 ден (иначе всеки PDF чака по 6 сек. на снимка)
    if os.path.exists(fail) and time.time() - os.path.getmtime(fail) < 86400:
        return path if os.path.exists(path) else None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (InvoiceApp)"})
        with urllib.request.urlopen(req, timeout=6) as r:
            data = r.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(data))
        im.load()
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.alpha_composite(im)
        bg = bg.convert("RGB")
        bg.thumbnail((300, 300))
        bg.save(path, "PNG", optimize=True)
        return path
    except Exception:
        try:
            open(fail, "w").close()
        except OSError:
            pass
        return path if os.path.exists(path) else None
