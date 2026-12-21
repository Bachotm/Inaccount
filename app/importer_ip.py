"""Импорт от Microinvest Invoice Pro със SQL Server база (експорт от .bak с tools/mi_export.*).

Структура: Partners (+ PartnerAddresses -> Addresses), Items (+ VatRates, VatTerms), Documents (+ DocumentTypes,
PaymentTypes, Status), DocumentDetails, MyCompany, BankAccounts, System."""
import re
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP

from db import dec

EURO_DATE = "2026-01-01"
Q6 = Decimal("0.000001")


def detect(tables: dict) -> bool:
    d = tables.get("Documents")
    return bool(d is not None and "DocumentDetails" in tables and "Partners" in tables and
                (not d or {"DocNumber", "TypeID"} <= set(d[0])))


def _s(row, col):
    return str(row.get(col, "") or "").strip()


def _idx(tables, name, key):
    return {_s(r, key): r for r in tables.get(name, [])}


def _truthy(v):
    return str(v).strip().lower() in ("1", "true", "-1", "yes")


def _date(v):
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(v or ""))
    return m.group(0) if m else ""


def _snap_rate(r: Decimal) -> Decimal:
    for x in (Decimal(20), Decimal(9), Decimal(0)):
        if abs(r - x) < Decimal("0.6"):
            return x
    return r.quantize(Decimal("0.01"))


class Ctx:
    def __init__(self, tables):
        self.t = tables
        self.status = {k: _s(v, "Name") for k, v in _idx(tables, "Status", "StatusID").items()}
        self.vat_rate = {k: dec(v.get("Rate")) for k, v in _idx(tables, "VatRates", "VatRateID").items()}
        self.vat_term = {k: _s(v, "Description") for k, v in _idx(tables, "VatTerms", "VatTermID").items()}
        self.items = _idx(tables, "Items", "ItemID")
        self.doc_types = {k: _s(v, "Name") for k, v in _idx(tables, "DocumentTypes", "TypeID").items()}
        self.pay_types = {k: _s(v, "Name") for k, v in _idx(tables, "PaymentTypes", "PaymentTypeID").items()}
        addrs = _idx(tables, "Addresses", "AddressID")
        self.addr = {}
        for pa in tables.get("PartnerAddresses", []):
            a = addrs.get(_s(pa, "AddressID"))
            if not a:
                continue
            pid = _s(pa, "PartnerID")
            if pid not in self.addr or _truthy(a.get("IsPrimary")):
                self.addr[pid] = a
        self.details = defaultdict(list)
        for d in tables.get("DocumentDetails", []):
            self.details[_s(d, "DocumentID")].append(d)
        for v in self.details.values():
            v.sort(key=lambda r: int(dec(r.get("DetailID"))))

    def deleted(self, row):
        name = self.status.get(_s(row, "StatusID"), "").lower()
        return any(w in name for w in ("изтр", "delet", "removed"))

    def partner(self, row):
        a = self.addr.get(_s(row, "PartnerID"), {})
        vat = _s(row, "VatId")
        eik = re.sub(r"\s", "", _s(row, "Bulstat"))
        if not eik and vat.upper().startswith("BG"):
            eik = vat[2:]
        return {"name": _s(row, "Name"), "eik": eik, "vat_no": vat,
                "mol": _s(row, "ContactName") or _s(a, "ContactPerson"),
                "city": _s(a, "City"), "address": _s(a, "Address"),
                "email": _s(row, "EMail"), "phone": _s(a, "Phone")}

    def item_rate(self, item):
        return self.vat_rate.get(_s(item, "VatRateID"))


def guess_kind(name: str) -> str:
    n = name.lower()
    if "кредит" in n or "credit" in n:
        return "credit"
    if "дебит" in n or "debit" in n:
        return "debit"
    if "проформ" in n or "proforma" in n:
        return "proforma"
    if "фактура" in n or "invoice" in n:
        return "invoice"
    return "skip"  # протоколи, стокови разписки, оферти...


def build_documents(ctx: Ctx, kind_map=None, bgn_before_euro=True):
    kind_map = kind_map or {}
    partners = _idx(ctx.t, "Partners", "PartnerID")
    out = []
    rows = sorted(ctx.t.get("Documents", []), key=lambda r: -int(dec(r.get("DocumentID"))))  # последната версия първа
    for d in rows:
        number = re.sub(r"\D", "", _s(d, "DocNumber"))
        if not number or not int(number):
            continue
        type_name = ctx.doc_types.get(_s(d, "TypeID"), f"Тип {_s(d, 'TypeID')}")
        details = ctx.details.get(_s(d, "DocumentID"), [])
        if not details:
            continue
        doc_sum, doc_total, doc_vat = dec(d.get("DocumentSum")), dec(d.get("DocumentTotal")), dec(d.get("DocumentVAT"))
        row_sum = sum((dec(x.get("RowSum")) for x in details), Decimal(0))
        gross_rows = bool(doc_vat) and abs(row_sum - doc_total) < abs(row_sum - doc_sum)
        lines, reasons = [], set()
        for x in details:
            item = ctx.items.get(_s(x, "ItemID"), {})
            qty = dec(x.get("Qtty"))
            rs, rv = dec(x.get("RowSum")), dec(x.get("RowVAT"))
            net = rs - rv if gross_rows else rs
            if qty and (rs or rv):
                price = (net / qty).quantize(Q6, ROUND_HALF_UP)
            else:
                price = dec(x.get("SalePrice"))
            rate = ctx.vat_rate.get(_s(x, "VatRateID"))
            if rate is None and net:
                rate = _snap_rate(abs(rv / net * 100))
            if rate is None:
                rate = ctx.item_rate(item) or Decimal(0)
            if rate == 0 and ctx.vat_term.get(_s(item, "VatTermID")):
                reasons.add(ctx.vat_term[_s(item, "VatTermID")])
            lines.append({"name": _s(item, "Name") or f"Артикул {_s(x, 'ItemID')}",
                          "unit": _s(x, "Measure") or _s(item, "Measure") or "бр.",
                          "qty": qty, "price": price.normalize() if price == price.to_integral() else price,
                          "discount": Decimal(0), "vat_rate": rate})
        date = _date(d.get("Date"))
        prow = partners.get(_s(d, "PartnerID"))
        out.append({
            "kind": type_name, "type": kind_map.get(type_name, guess_kind(type_name)),
            "status_name": ctx.status.get(_s(d, "StatusID"), ""), "deleted": ctx.deleted(d),
            "number": number.zfill(10)[-10:], "date": date,
            "tax_date": _date(d.get("DealDate")) or date, "due_date": _date(d.get("EndDate")),
            "payment": ctx.pay_types.get(_s(d, "PaymentTypeID"), ""),
            "place": _s(d, "DealPlace"), "note": _s(d, "DealDescription"),
            "compiled_by": _s(d, "Publisher"), "received_by": _s(d, "Recipient"),
            "ref_number": re.sub(r"\D", "", _s(d, "SrcDocNumber")).zfill(10) if _s(d, "SrcDocNumber") else "",
            "ref_date": _date(d.get("SrcDocDate")),
            "partner": ctx.partner(prow) if prow else None, "recipient": _s(d, "Recipient"),
            "lines": lines, "vat_reason": "; ".join(sorted(reasons)),
            "currency": "BGN" if bgn_before_euro and date and date < EURO_DATE else "EUR",
            "src_total": doc_total, "total": doc_total or row_sum,
        })
    return out


def analyze(tables) -> dict:
    ctx = Ctx(tables)
    info = {"schema": "invoicepro", "warnings": [],
            "tables": [{"name": n, "columns": list(r[0].keys()) if r else [], "count": len(r)} for n, r in tables.items()]}
    plist = [ctx.partner(r) for r in tables.get("Partners", []) if not ctx.deleted(r) and _s(r, "Name")]
    info["partners"] = {"table": "Partners + Addresses", "count": len(plist), "sample": plist[:3],
                        "map": {k: k for k in ("name", "eik", "vat_no", "mol", "city", "address", "email")}}
    glist = [{"code": _s(r, "Code"), "name": _s(r, "Name"), "unit": _s(r, "Measure"), "price": _s(r, "SalePrice"),
              "vat_rate": str(ctx.item_rate(r) if ctx.item_rate(r) is not None else "")}
             for r in tables.get("Items", []) if not ctx.deleted(r) and _s(r, "Name")]
    info["goods"] = {"table": "Items + VatRates", "count": len(glist), "sample": glist[:3],
                     "map": {k: k for k in ("code", "name", "unit", "price", "vat_rate")}}
    info["documents"] = {"table": "Documents + DocumentDetails", "count": len(tables.get("Documents", [])), "sample": [],
                         "map": {}}
    info["operations"] = info["vatgroups"] = None
    docs = build_documents(ctx)
    kinds, samples = Counter(), {}
    for d in docs:
        kinds[d["kind"]] += 1
        samples.setdefault(d["kind"], d)
    info["doc_kinds"] = [{"key": k, "count": c, "sample_number": samples[k]["number"], "sample_date": samples[k]["date"],
                          "sample_total": str(samples[k]["total"]), "guess": guess_kind(k)} for k, c in kinds.most_common()]
    info["doc_statuses"] = sorted(Counter(d["status_name"] or "—" for d in docs).items())
    info["deleted_docs"] = sum(1 for d in docs if d["deleted"])
    info["doc_count"] = len(docs)
    info["can_docs"] = bool(docs)
    info["has_bgn"] = any(d["date"] and d["date"] < EURO_DATE for d in docs)
    sysrow = (tables.get("System") or [{}])[0]
    info["euro_converted"] = _truthy(sysrow.get("IsDatabaseConvertedInEuro", ""))
    info["my_company"] = _company(tables)
    return info


def run_import(con, company_id, tables, opts, calc_lines, settings_get, settings_set):
    ctx = Ctx(tables)
    stats = Counter()
    by_eik, by_name = {}, {}
    for r in con.execute("SELECT id, eik, name FROM partners WHERE company_id=?", (company_id,)):
        if r["eik"]:
            by_eik.setdefault(r["eik"], r["id"])
        by_name.setdefault((r["name"] or "").strip().casefold(), r["id"])

    def find(pv):
        return (pv["eik"] and by_eik.get(pv["eik"])) or by_name.get(pv["name"].strip().casefold())

    def add_partner(pv):
        pid = con.execute("INSERT INTO partners(company_id, name, eik, vat_no, mol, city, address, email, phone) "
                          "VALUES (?,?,?,?,?,?,?,?,?)", (company_id, pv["name"], pv["eik"], pv["vat_no"], pv["mol"],
                                                        pv["city"], pv["address"], pv["email"], pv["phone"])).lastrowid
        if pv["eik"]:
            by_eik[pv["eik"]] = pid
        by_name[pv["name"].strip().casefold()] = pid
        return pid

    if opts.get("company"):
        my = _company(tables)
        cur = settings_get()
        fill = {k: v for k, v in my.items() if v and not (cur.get(k) or "").strip()}
        if fill:
            settings_set(fill)
            stats["company_fields"] = len(fill)

    if opts.get("partners"):
        rows = sorted(tables.get("Partners", []), key=lambda r: -int(dec(r.get("PartnerID"))))  # последната версия
        for r in rows:
            if ctx.deleted(r) or not _s(r, "Name"):
                continue
            pv = ctx.partner(r)
            if find(pv):
                stats["partners_skipped"] += 1
            else:
                add_partner(pv)
                stats["partners"] += 1

    if opts.get("goods"):
        names, codes = set(), set()
        for r in con.execute("SELECT name, code FROM items WHERE company_id=?", (company_id,)):
            names.add((r["name"] or "").strip().casefold())
            if r["code"]:
                codes.add(r["code"])
        rows = sorted(tables.get("Items", []), key=lambda r: -int(dec(r.get("ItemID"))))
        for r in rows:
            name, code = _s(r, "Name"), _s(r, "Code")
            if ctx.deleted(r) or not name:
                continue
            if name.casefold() in names or (code and code in codes):
                stats["goods_skipped"] += 1
                continue
            rate = ctx.item_rate(r)
            con.execute("INSERT INTO items(company_id, code, name, unit, price, vat_rate) VALUES (?,?,?,?,?,?)",
                        (company_id, code, name, _s(r, "Measure") or "бр.", str(dec(r.get("SalePrice"))),
                         str(rate if rate is not None else dec(opts.get("default_vat", "20")))))
            names.add(name.casefold())
            if code:
                codes.add(code)
            stats["goods"] += 1

    if opts.get("documents"):
        status_map = opts.get("status_map", {})
        docs = build_documents(ctx, opts.get("kind_map", {}), opts.get("bgn", True))
        by_number = {}
        for d in docs:
            if d["type"] == "skip":
                stats["docs_skipped_type"] += 1
                continue
            st = status_map.get(d["status_name"] or "—", "skip" if d["deleted"] else opts.get("status", "paid"))
            if st == "skip":
                stats["docs_skipped_status"] += 1
                continue
            types = ("proforma",) if d["type"] == "proforma" else ("invoice", "credit", "debit")
            key = ("p" if d["type"] == "proforma" else "i", d["number"])
            if key in by_number or con.execute(
                    f"SELECT 1 FROM documents WHERE company_id=? AND number=? AND doc_type IN ({','.join('?' * len(types))})",
                    (company_id, d["number"], *types)).fetchone():
                stats["docs_skipped_dup"] += 1
                continue
            raw = [dict(l, qty=abs(l["qty"])) if d["type"] == "credit" else l for l in d["lines"]]
            lines, totals, base, vat, total = calc_lines(raw)
            if d["src_total"] and abs(abs(total) - abs(d["src_total"])) > Decimal("0.05"):
                stats["docs_total_diff"] += 1
            pv = d["partner"] or {"name": d["recipient"] or "—", "eik": "", "vat_no": "", "mol": "", "city": "",
                                  "address": "", "email": "", "phone": ""}
            pid = None
            if pv["name"] != "—":
                pid = find(pv) or (add_partner(pv) if opts.get("partners") else None)
            vat_reason = ""
            if any(t["rate"] == 0 for t in totals) and d["type"] != "proforma":
                vat_reason = d["vat_reason"] or opts.get("vat_reason", "")
            doc_id = con.execute(
                "INSERT INTO documents(company_id, doc_type, number, doc_date, tax_date, due_date, partner_id, p_name, p_eik,"
                " p_vat_no, p_mol, p_city, p_address, p_email, payment, place, vat_reason, note, ref_number, ref_date,"
                " status, compiled_by, received_by, base, vat, total, currency, created_by)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (company_id, d["type"], d["number"], d["date"], d["tax_date"], d["due_date"], pid, pv["name"], pv["eik"],
                 pv["vat_no"], pv["mol"], pv["city"], pv["address"], pv["email"], d["payment"] or "Банков превод",
                 d["place"], vat_reason, d["note"], d["ref_number"], d["ref_date"], st, d["compiled_by"], d["received_by"],
                 str(base), str(vat), str(total), d["currency"], opts.get("user_id"))).lastrowid
            by_number[key] = doc_id
            for i, ln in enumerate(lines):
                con.execute("INSERT INTO lines(document_id, pos, name, unit, qty, price, discount, vat_rate, amount) VALUES (?,?,?,?,?,?,?,?,?)",
                            (doc_id, i, ln["name"], ln["unit"], str(ln["qty"]), str(ln["price"]), str(ln["discount"]),
                             str(ln["vat_rate"]), str(ln["amount"])))
            stats[f"docs_{d['type']}"] += 1
            if d["currency"] == "BGN":
                stats["docs_bgn"] += 1
        # връзка кредитно/дебитно -> фактура по номер
        con.execute("""UPDATE documents SET ref_doc_id = (SELECT i.id FROM documents i WHERE i.company_id = documents.company_id
                         AND i.doc_type = 'invoice' AND i.number = documents.ref_number)
                       WHERE company_id = ? AND doc_type IN ('credit','debit') AND ref_doc_id IS NULL AND COALESCE(ref_number,'') != ''""",
                    (company_id,))
    return dict(stats)


def _company(tables):
    my = (tables.get("MyCompany") or [{}])[0]
    out = {"company_name": _s(my, "Name"), "company_eik": _s(my, "Bulstat"), "company_vat_no": _s(my, "VatId"),
           "company_mol": _s(my, "ContactName"), "company_city": _s(my, "City"), "company_address": _s(my, "Address"),
           "company_phone": _s(my, "Phone"), "company_email": _s(my, "Email")} if my else {}
    bank = (tables.get("BankAccounts") or [{}])[0]
    if bank:
        out.update({"iban": _s(bank, "BankAcct"), "bic": _s(bank, "BankCode"), "bank_name": _s(bank, "BankName")})
    return out
