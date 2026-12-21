"""Импорт от Microinvest Invoice Pro / Склад Pro.

Източници:
  * .mdb / .accdb – базата по подразбиране на Microinvest (MS Access), чете се с mdbtools;
  * .xlsx – експорт от Microinvest (лист = таблица, първи ред = заглавия);
  * .zip с .csv файлове или единичен .csv (напр. експорт от MySQL/MSSQL база на Microinvest).

Таблиците и колоните се разпознават по имената им (английски от базата или български от
експорта). Документи се импортират, когато има таблици тип Operations + Documents (модела на Microinvest)."""
import csv
import io
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import Counter, defaultdict
from decimal import Decimal

from db import dec, r2

MAX_ROWS = 300_000
BAK_MSG = ("Това е архив (.bak) на MS SQL Server база — новите версии на Microinvest работят със SQL Server. "
           "Файлът не може да се чете директно: на сървъра пуснете tools/mi_export.sh с този архив "
           "(вижте README → Импорт от .bak) и качете получения microinvest_export.zip.")


# ---------- четене ----------
def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _read_csv_text(text: str):
    sample = text[:5000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        return []
    head = [h.strip() for h in rows[0]]
    return [dict(zip(head, (c.strip() for c in r))) for r in rows[1:MAX_ROWS] if any(c.strip() for c in r)]


def _read_mdb(path):
    if not shutil.which("mdb-tables"):
        raise RuntimeError("Липсва mdbtools (в Docker образа е включен).")
    names = subprocess.run(["mdb-tables", "-1", path], capture_output=True, text=True, check=True, timeout=120).stdout
    tables = {}
    for name in filter(None, (n.strip() for n in names.splitlines())):
        if name.startswith("MSys"):
            continue
        out = subprocess.run(["mdb-export", "-D", "%Y-%m-%d %H:%M:%S", path, name],
                             capture_output=True, check=True, timeout=300).stdout
        rows = list(csv.reader(io.StringIO(out.decode("utf-8", "replace"))))
        if rows:
            head = rows[0]
            tables[name] = [dict(zip(head, r)) for r in rows[1:MAX_ROWS]]
    return tables


def _read_xlsx(path):
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    tables = {}
    for ws in wb.worksheets:
        it = ws.iter_rows(values_only=True)
        head = None
        for row in it:  # първият непразен ред с поне 2 стойности е заглавие
            if row and sum(1 for c in row if c not in (None, "")) >= 2:
                head = [str(c).strip() if c is not None else f"col{i}" for i, c in enumerate(row)]
                break
        if not head:
            continue
        rows = []
        for row in it:
            if len(rows) >= MAX_ROWS:
                break
            vals = ["" if c is None else (c.strftime("%Y-%m-%d") if hasattr(c, "strftime") else str(c)) for c in row]
            if any(v.strip() for v in vals):
                rows.append(dict(zip(head, vals)))
        tables[ws.title] = rows
    return tables


def read_source(path: str) -> dict:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".mdb", ".accdb"):
        return _read_mdb(path)
    if ext in (".xlsx", ".xlsm"):
        return _read_xlsx(path)
    if ext == ".csv":
        return {os.path.splitext(os.path.basename(path))[0]: _read_csv_text(_decode(open(path, "rb").read()))}
    if ext == ".bak":
        raise RuntimeError(BAK_MSG)
    if ext == ".zip":
        tables, inner = {}, []
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                n = info.filename
                if info.is_dir() or n.startswith("__MACOSX"):
                    continue
                low = n.lower()
                if low.endswith(".csv"):
                    if info.file_size > 200 * 1024 * 1024:
                        raise RuntimeError(f"{n} е твърде голям.")
                    tables[os.path.splitext(os.path.basename(n))[0]] = _read_csv_text(_decode(z.read(info)))
                elif low.endswith((".mdb", ".accdb", ".bak", ".xlsx")):
                    inner.append(info)
            if not tables and inner:
                info = inner[0]
                iext = os.path.splitext(info.filename)[1].lower()
                if iext == ".bak":
                    raise RuntimeError(BAK_MSG)
                # архив на Access база / Excel в zip: разархивира се до временен файл
                tmp = tempfile.mkdtemp()
                try:
                    target = os.path.join(tmp, "source" + iext)
                    with z.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    return read_source(target)
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
        if not tables:
            raise RuntimeError("В zip файла няма .csv, .mdb, .accdb или .xlsx файлове.")
        return tables
    raise RuntimeError("Неподдържан файл. Качете .mdb/.accdb, .xlsx, .csv или .zip с .csv файлове.")


# ---------- разпознаване ----------
def norm(s):
    return re.sub(r"[\s_\-.,:№#/()]", "", str(s).lower())


ALIASES = {
    "partners": {
        "id": ["id", "partnerid"], "code": ["code", "код"],
        "name": ["company", "name", "partner", "фирма", "партньор", "наименование", "име", "клиент", "companyname"],
        "eik": ["bulstat", "eik", "uic", "булстат", "еик", "идентификационенномер", "иднномер", "идномер", "еикбулстат"],
        "vat_no": ["taxno", "vatno", "vatnumber", "ддс", "ддсномер", "данъченномер", "иднподддс", "идентификационенномерподддс", "ин"],
        "mol": ["mol", "мол"], "city": ["city", "град", "населеномясто"], "address": ["address", "адрес"],
        "email": ["email", "mail", "имейл", "електроннапоща"], "phone": ["phone", "phone1", "телефон", "тел"],
    },
    "goods": {
        "id": ["id", "goodid"], "code": ["code", "код", "номенклатуренномер"],
        "name": ["name", "goodname", "наименование", "стока", "артикул", "стокауслуга"],
        "unit": ["measure1", "measure", "unit", "мярка", "мернаединица", "мерна"],
        "price": ["priceout2", "priceout", "salesprice", "цена2", "продажнацена", "цена", "price", "цена1"],
        "vat_rate": ["vatrate", "ддсставка", "ставкаддс", "ддс"], "taxgroup": ["taxgroup", "vatgroup", "данъчнагрупа"],
    },
    "operations": {
        "opertype": ["opertype"], "acct": ["acct"], "goodid": ["goodid"], "partnerid": ["partnerid"],
        "qtty": ["qtty", "qty", "quantity"], "priceout": ["priceout"], "vatout": ["vatout"],
        "discount": ["discount"], "date": ["date"], "sign": ["sign"],
    },
    "documents": {
        "acct": ["acct"], "opertype": ["opertype"], "number": ["invoicenumber", "documentnumber", "number"],
        "date": ["invoicedate", "documentdate", "date"], "doctype": ["documenttype", "doctype", "invoicetype"],
        "payment": ["paymenttype", "payment"], "place": ["place"], "note": ["description", "note"],
        "recipient": ["recipient"], "tax_date": ["taxdate", "datetaxevent"],
    },
    "vatgroups": {"id": ["id"], "rate": ["vatvalue", "value", "rate"], "code": ["code"]},
}
TABLE_HINTS = {"partners": ["partners", "партньори", "клиенти", "контрагенти"],
               "goods": ["goods", "стоки", "номенклатура", "артикули", "items"],
               "operations": ["operations", "операции"], "documents": ["documents", "документи", "invoices"],
               "vatgroups": ["vatgroups", "taxgroups"]}
LABELS = {"partners": "партньори", "goods": "стоки", "operations": "операции", "documents": "документи", "vatgroups": "ДДС групи"}
REQUIRED = {"partners": [("name",), ("eik", "vat_no", "mol")], "goods": [("name",), ("unit", "price")],
            "operations": [("opertype",), ("acct",), ("goodid",), ("qtty",), ("priceout",)],
            "documents": [("acct",), ("number",)], "vatgroups": [("id",), ("rate",)]}


def map_columns(columns, entity):
    cols = {norm(c): c for c in columns}
    out = {}
    for field, names in ALIASES[entity].items():
        for n in names:
            if n in cols and cols[n] not in out.values():
                out[field] = cols[n]
                break
    return out


def _score(name, columns, entity):
    m = map_columns(columns, entity)
    if not all(any(f in m for f in group) for group in REQUIRED[entity]):
        return 0, m
    s = len(m) + (10 if norm(name) in TABLE_HINTS[entity] else 0)
    if entity == "goods" and "eik" in map_columns(columns, "partners"):
        s -= 20
    if entity == "partners" and norm(name) in ("users", "objects", "потребители", "обекти"):
        s -= 20
    return s, m


def analyze(tables: dict, choice: dict | None = None) -> dict:
    import importer_ip
    if importer_ip.detect(tables) and not choice:
        return importer_ip.analyze(tables)
    choice = choice or {}
    info = {"tables": [{"name": n, "columns": list(rows[0].keys()) if rows else [], "count": len(rows)} for n, rows in tables.items()]}
    for entity in ("partners", "goods", "operations", "documents", "vatgroups"):
        best = (0, None, {})
        for n, rows in tables.items():
            if not rows:
                continue
            sc, m = _score(n, rows[0].keys(), entity)
            if sc > best[0]:
                best = (sc, n, m)
        name = choice.get(entity) if choice.get(entity) in tables else best[1]
        if choice.get(entity) == "":
            name = None
        if name and tables.get(name):
            m = map_columns(tables[name][0].keys(), entity)
            missing = [" / ".join(grp) for grp in REQUIRED[entity] if not any(f in m for f in grp)]
            info[entity] = {"table": name, "map": m, "count": len(tables[name]), "sample": tables[name][:3],
                            "missing": missing}
        else:
            info[entity] = None
    info["warnings"] = [f"Таблица „{info[e]['table']}“ не става за {LABELS[e]}: липсват колони {', '.join(info[e]['missing'])}."
                        for e in LABELS if info[e] and info[e]["missing"]]
    for e in LABELS:  # неподходяща таблица = все едно не е избрана
        if info[e] and info[e]["missing"]:
            info[e] = None

    info["can_docs"] = bool(info["operations"] and info["documents"])
    if info["can_docs"]:
        try:
            docs = _build_documents(tables, info, {})
        except Exception as e:
            info["can_docs"] = False
            info["warnings"].append(f"Документите не могат да се сглобят от избраните таблици ({type(e).__name__}: {e}).")
            return info
        kinds = Counter()
        samples = {}
        for d in docs:
            kinds[d["kind"]] += 1
            samples.setdefault(d["kind"], d)
        info["doc_kinds"] = [{"key": k, "count": c, "sample_number": samples[k]["number"],
                              "sample_total": str(samples[k]["total"]),
                              "guess": _guess_kind(k, samples[k])} for k, c in kinds.most_common()]
        info["doc_count"] = len(docs)
    return info


def _guess_kind(key, sample):
    k = str(key).lower()
    if "кредит" in k or "credit" in k or sample["total"] < 0:
        return "credit"
    if "дебит" in k or "debit" in k:
        return "debit"
    if "проформ" in k or "proforma" in k:
        return "proforma"
    return "invoice"


# ---------- изграждане ----------
def _rate_from(price, vat):
    price, vat = dec(price), dec(vat)
    if not price:
        return Decimal(0)
    pct = abs(vat / price * 100)
    for r in (Decimal(20), Decimal(9), Decimal(0)):
        if abs(pct - r) < Decimal("0.6"):
            return r
    return r2(pct)


def _date(v):
    v = (v or "").strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", v)
    if m:
        return m.group(0)
    m = re.match(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", v)
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", v)
    return v[:10]


def _index(tables, info, entity, key="id"):
    i = info.get(entity)
    if not i or key not in i["map"]:
        return {}
    col = i["map"][key]
    return {str(r.get(col, "")).strip(): r for r in tables[i["table"]]}


def _partner_values(row, m):
    g = lambda f: str(row.get(m[f], "")).strip() if f in m else ""
    vat = g("vat_no")
    eik = re.sub(r"\s", "", g("eik"))
    if not eik and vat.upper().startswith("BG"):
        eik = vat[2:]
    return {"name": g("name"), "eik": eik, "vat_no": vat, "mol": g("mol"), "city": g("city"),
            "address": g("address"), "email": g("email"), "phone": g("phone")}


def _build_documents(tables, info, kind_map):
    om, dm = info["operations"]["map"], info["documents"]["map"]
    goods = _index(tables, info, "goods")
    gm = info["goods"]["map"] if info.get("goods") else {}
    partners = _index(tables, info, "partners")
    pm = info["partners"]["map"] if info.get("partners") else {}

    ops = defaultdict(list)
    for r in tables[info["operations"]["table"]]:
        key = (str(r.get(om["opertype"], "")).strip(), str(r.get(om["acct"], "")).strip())
        ops[key].append(r)

    docs = []
    for d in tables[info["documents"]["table"]]:
        number = re.sub(r"\D", "", str(d.get(dm["number"], "")))
        if not number or not int(number):
            continue
        acct = str(d.get(dm["acct"], "")).strip()
        ot = str(d.get(dm.get("opertype", ""), "")).strip() if "opertype" in dm else None
        rows = ops.get((ot, acct)) if ot is not None else next((v for (o, a), v in ops.items() if a == acct), None)
        if not rows:
            continue
        kind = str(d.get(dm["doctype"], "")).strip() if "doctype" in dm else f"OperType {ot}"
        lines = []
        for r in rows:
            g = goods.get(str(r.get(om["goodid"], "")).strip(), {})
            qty = dec(r.get(om["qtty"]))  # Sign в Microinvest е складово движение, не знак на документа
            price = dec(r.get(om["priceout"]))
            lines.append({
                "name": str(g.get(gm.get("name"), "") or f"Артикул {r.get(om['goodid'])}").strip(),
                "unit": str(g.get(gm.get("unit"), "") or "бр.").strip(),
                "qty": qty, "price": price, "discount": Decimal(0),
                "vat_rate": _rate_from(price, r.get(om["vatout"])) if "vatout" in om else Decimal(20),
            })
        prow = partners.get(str(rows[0].get(om.get("partnerid", ""), "")).strip(), {}) if "partnerid" in om else {}
        total = sum((l["qty"] * l["price"] for l in lines), Decimal(0))
        date = _date(d.get(dm["date"], "") if "date" in dm else rows[0].get(om.get("date", ""), ""))
        docs.append({
            "kind": kind, "type": kind_map.get(kind, "invoice"), "number": number.zfill(10)[-10:],
            "date": date or _date(rows[0].get(om.get("date", ""), "")),
            "tax_date": _date(d.get(dm["tax_date"], "")) if "tax_date" in dm else "",
            "payment": str(d.get(dm["payment"], "")).strip() if "payment" in dm else "",
            "place": str(d.get(dm["place"], "")).strip() if "place" in dm else "",
            "note": str(d.get(dm["note"], "")).strip() if "note" in dm else "",
            "partner": _partner_values(prow, pm) if prow else None,
            "recipient": str(d.get(dm["recipient"], "")).strip() if "recipient" in dm else "",
            "lines": lines, "total": total,
        })
    return docs


PAYMENT_CODES = {"1": "В брой", "2": "Банков превод", "3": "С карта", "4": "Наложен платеж"}


def run_import(con, company_id, tables, info, opts, calc_lines):
    stats = Counter()
    # индекси в Python: SQLite lower() не работи с кирилица
    by_eik, by_name = {}, {}
    for r in con.execute("SELECT id, eik, name FROM partners WHERE company_id=?", (company_id,)):
        if r["eik"]:
            by_eik.setdefault(r["eik"], r["id"])
        by_name.setdefault((r["name"] or "").strip().casefold(), r["id"])

    def find_partner(pv):
        return (pv["eik"] and by_eik.get(pv["eik"])) or by_name.get(pv["name"].strip().casefold())

    def remember_partner(pv, pid):
        if pv["eik"]:
            by_eik[pv["eik"]] = pid
        by_name[pv["name"].strip().casefold()] = pid

    if opts.get("partners") and info.get("partners"):
        m = info["partners"]["map"]
        for r in tables[info["partners"]["table"]]:
            pv = _partner_values(r, m)
            if not pv["name"]:
                continue
            if find_partner(pv):
                stats["partners_skipped"] += 1
                continue
            pid = con.execute("INSERT INTO partners(company_id, name, eik, vat_no, mol, city, address, email, phone) "
                              "VALUES (?,?,?,?,?,?,?,?,?)", (company_id, *pv.values())).lastrowid
            remember_partner(pv, pid)
            stats["partners"] += 1

    if opts.get("goods") and info.get("goods"):
        m = info["goods"]["map"]
        vat_by_group = {}
        if info.get("vatgroups") and "taxgroup" in m:
            vm = info["vatgroups"]["map"]
            vat_by_group = {str(r.get(vm["id"], "")).strip(): dec(r.get(vm["rate"])) for r in tables[info["vatgroups"]["table"]]}
        default_vat = dec(opts.get("default_vat", "20"))
        item_names, item_codes = set(), set()
        for r in con.execute("SELECT name, code FROM items WHERE company_id=?", (company_id,)):
            item_names.add((r["name"] or "").strip().casefold())
            if r["code"]:
                item_codes.add(r["code"])
        for r in tables[info["goods"]["table"]]:
            g = lambda f: str(r.get(m[f], "")).strip() if f in m else ""
            name = g("name")
            if not name:
                continue
            code = g("code")
            if name.casefold() in item_names or (code and code in item_codes):
                stats["goods_skipped"] += 1
                continue
            rate = dec(g("vat_rate"), str(default_vat)) if "vat_rate" in m else vat_by_group.get(g("taxgroup"), default_vat)
            con.execute("INSERT INTO items(company_id, code, name, unit, price, vat_rate) VALUES (?,?,?,?,?,?)",
                        (company_id, code, name, g("unit") or "бр.", str(dec(g("price"))), str(rate)))
            item_names.add(name.casefold())
            if code:
                item_codes.add(code)
            stats["goods"] += 1

    if opts.get("documents") and info.get("can_docs"):
        kind_map = opts.get("kind_map", {})
        for d in _build_documents(tables, info, kind_map):
            if d["type"] == "skip":
                stats["docs_skipped_type"] += 1
                continue
            types = ("proforma",) if d["type"] == "proforma" else ("invoice", "credit", "debit")
            if con.execute(f"SELECT 1 FROM documents WHERE company_id=? AND number=? AND doc_type IN ({','.join('?' * len(types))})",
                           (company_id, d["number"], *types)).fetchone():
                stats["docs_skipped_dup"] += 1
                continue
            raw = []
            for l in d["lines"]:
                l = dict(l)
                if d["type"] == "credit":  # в нашия модел кредитното е с положителни количества
                    l["qty"] = abs(l["qty"])
                raw.append(l)
            lines, totals, base, vat, total = calc_lines(raw)
            pv = d["partner"] or {"name": d["recipient"] or "—", "eik": "", "vat_no": "", "mol": "", "city": "", "address": "", "email": "", "phone": ""}
            pid = find_partner(pv) if pv["name"] != "—" else None
            payment = PAYMENT_CODES.get(d["payment"], d["payment"]) or "Банков превод"
            vat_reason = "" if vat or not any(t["rate"] == 0 for t in totals) else opts.get("vat_reason", "")
            doc_id = con.execute(
                "INSERT INTO documents(company_id, doc_type, number, doc_date, tax_date, partner_id, p_name, p_eik, p_vat_no,"
                " p_mol, p_city, p_address, p_email, payment, place, vat_reason, note, status, base, vat, total, created_by)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (company_id, d["type"], d["number"], d["date"], d["tax_date"] or d["date"], pid, pv["name"], pv["eik"],
                 pv["vat_no"], pv["mol"], pv["city"], pv["address"], pv["email"], payment, d["place"], vat_reason,
                 (d["note"] + " [импорт Microinvest]").strip(), opts.get("status", "paid"),
                 str(base), str(vat), str(total), opts.get("user_id"))).lastrowid
            for i, ln in enumerate(lines):
                con.execute("INSERT INTO lines(document_id, pos, name, unit, qty, price, discount, vat_rate, amount) VALUES (?,?,?,?,?,?,?,?,?)",
                            (doc_id, i, ln["name"], ln["unit"], str(ln["qty"]), str(ln["price"]), str(ln["discount"]),
                             str(ln["vat_rate"]), str(ln["amount"])))
            stats[f"docs_{d['type']}"] += 1
    return dict(stats)
