"""Лек склад: наличности от движения, средна доставна цена, синхронизация с документите.

Движения (stock_moves.qty е със знак):
  delivery  +  доставка от доставчик (с доставна цена)
  sale      -  фактура / дебитно известие не движат; фактурата изписва
  return    +  кредитно известие (връщане)
  adjust    ±  ревизия
Документи се отразяват само ако датата им е >= настройката stock_start на фирмата."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from db import dec, get_settings, set_settings

Q4 = Decimal("0.0001")


def levels(con, company_id, item_ids=None) -> dict:
    """item_id -> {qty, avg_cost, value}"""
    sql = "SELECT item_id, qty, unit_cost, kind FROM stock_moves WHERE company_id = ?"
    args = [company_id]
    if item_ids:
        sql += f" AND item_id IN ({','.join('?' * len(item_ids))})"
        args += list(item_ids)
    acc = {}
    for r in con.execute(sql, args):
        a = acc.setdefault(r["item_id"], {"qty": Decimal(0), "in_qty": Decimal(0), "in_val": Decimal(0)})
        q = dec(r["qty"])
        a["qty"] += q
        cost = dec(r["unit_cost"])
        if q > 0 and r["kind"] in ("delivery", "adjust") and cost > 0:
            a["in_qty"] += q
            a["in_val"] += q * cost
    out = {}
    for iid, a in acc.items():
        avg = (a["in_val"] / a["in_qty"]).quantize(Q4, ROUND_HALF_UP) if a["in_qty"] else Decimal(0)
        out[iid] = {"qty": a["qty"], "avg_cost": avg, "value": (a["qty"] * avg).quantize(Decimal("0.01"), ROUND_HALF_UP)}
    return out


def level(con, company_id, item_id):
    return levels(con, company_id, [item_id]).get(item_id, {"qty": Decimal(0), "avg_cost": Decimal(0), "value": Decimal(0)})


def ensure_start(con, company_id, when=None):
    """Първата складова операция определя от коя дата документите движат склада."""
    s = get_settings(con, company_id)
    if not s.get("stock_start"):
        set_settings(con, company_id, {"stock_start": when or date.today().isoformat()})


def sync_document(con, company_id, doc_id):
    """Пресъздава движенията на документа според текущото му състояние."""
    con.execute("DELETE FROM stock_moves WHERE document_id = ? AND company_id = ?", (doc_id, company_id))
    d = con.execute("SELECT * FROM documents WHERE id = ? AND company_id = ?", (doc_id, company_id)).fetchone()
    if not d or d["status"] == "cancelled" or d["doc_type"] not in ("invoice", "credit"):
        return
    start = get_settings(con, company_id).get("stock_start")
    if not start or (d["doc_date"] or "") < start:
        return
    kind, sgn = ("sale", Decimal(-1)) if d["doc_type"] == "invoice" else ("return", Decimal(1))
    rows = con.execute(
        "SELECT l.item_id, l.qty FROM lines l JOIN items i ON i.id = l.item_id "
        "WHERE l.document_id = ? AND i.company_id = ? AND i.stock_tracked = 1", (doc_id, company_id)).fetchall()
    for r in rows:
        q = abs(dec(r["qty"]))
        if not q:
            continue
        cost = level(con, company_id, r["item_id"])["avg_cost"]
        con.execute("INSERT INTO stock_moves(company_id, item_id, move_date, qty, unit_cost, kind, document_id) "
                    "VALUES (?,?,?,?,?,?,?)", (company_id, r["item_id"], d["doc_date"], str(q * sgn), str(cost), kind, doc_id))


def match_item(con, company_id, item_id, name):
    """Намира артикула на ред: по id (от формата) или по точно име."""
    if item_id:
        r = con.execute("SELECT id FROM items WHERE id = ? AND company_id = ?", (item_id, company_id)).fetchone()
        if r:
            return r["id"]
    if name:
        key = name.strip().casefold()
        for r in con.execute("SELECT id, name FROM items WHERE company_id = ? AND fold(name) = ?", (company_id, key)):
            return r["id"]
    return None


def shortages(con, company_id, doc_id, lines):
    """Редове на фактура с количество над наличното (без движенията на самия документ)."""
    ids = [l["item_id"] for l in lines if l.get("item_id")]
    if not ids:
        return []
    tracked = {r["id"]: r["name"] for r in con.execute(
        f"SELECT id, name FROM items WHERE company_id = ? AND stock_tracked = 1 AND id IN ({','.join('?' * len(ids))})",
        (company_id, *ids))}
    lv = levels(con, company_id, list(tracked))
    own = {}
    if doc_id:
        for r in con.execute("SELECT item_id, qty FROM stock_moves WHERE document_id = ?", (doc_id,)):
            own[r["item_id"]] = own.get(r["item_id"], Decimal(0)) + dec(r["qty"])
    need = {}
    for l in lines:
        if l.get("item_id") in tracked:
            need[l["item_id"]] = need.get(l["item_id"], Decimal(0)) + abs(dec(l["qty"]))
    out = []
    for iid, q in need.items():
        avail = lv.get(iid, {"qty": Decimal(0)})["qty"] - own.get(iid, Decimal(0))
        if q > avail:
            out.append((tracked[iid], avail, q))
    return out
