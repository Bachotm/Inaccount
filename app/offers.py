"""Каталог (ценови листи) и оферти. Регистрира маршрутите си в приложението чрез init(app_module)."""
import io
import os
import re
import secrets
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from flask import Response, abort, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for

import catalog
import db
import mailer
from db import dec, r2

OFFER_STATUSES = {"draft": "Чернова", "sent": "Изпратена", "accepted": "Приета", "rejected": "Отказана"}
LINE_KINDS = ("item", "section", "note")
PAGE = 100


# =====================================================================
# Изчисления
# =====================================================================
def calc_offer(lines, discount="0"):
    """Сума по редове (без „по избор“), обща отстъпка, основа и ДДС по ставки, себестойност и марж."""
    gd = dec(discount)
    out_lines, by_rate = [], {}
    subtotal = cost_total = optional_total = Decimal(0)
    for ln in lines:
        l = dict(ln)
        if l.get("kind", "item") != "item":
            out_lines.append(l)
            continue
        qty, price, d = dec(l.get("qty")), dec(l.get("price")), dec(l.get("discount"))
        rate = dec(l.get("vat_rate"), "20")
        amount = r2(qty * price * (Decimal(100) - d) / Decimal(100))
        l.update(qty=qty, price=price, discount=d, vat_rate=rate, amount=amount, cost=dec(l.get("cost")))
        out_lines.append(l)
        if l.get("optional"):
            optional_total += amount
            continue
        subtotal += amount
        cost_total += qty * l["cost"]
        by_rate[rate] = by_rate.get(rate, Decimal(0)) + amount
    totals, base, vat = [], Decimal(0), Decimal(0)
    for rate in sorted(by_rate, reverse=True):
        b = r2(by_rate[rate] * (Decimal(100) - gd) / Decimal(100))
        v = r2(b * rate / Decimal(100))
        totals.append({"rate": rate, "base": b, "vat": v})
        base += b
        vat += v
    margin = base - cost_total if cost_total else None
    return {"lines": out_lines, "subtotal": r2(subtotal), "discount": gd, "discount_amount": r2(subtotal - base),
            "totals": totals, "base": r2(base), "vat": r2(vat), "total": r2(base + vat), "optional_total": r2(optional_total),
            "cost_total": r2(cost_total), "margin": r2(margin) if margin is not None else None,
            "margin_pct": (margin / base * 100).quantize(Decimal("0.1")) if margin is not None and base else None}


def offer_no(n):
    return f"{int(n):04d}"


def init(A):
    app = A.app
    con, admin_required = A.con, A.admin_required
    app.jinja_env.globals.update(OFFER_STATUSES=OFFER_STATUSES, offer_no=offer_no)
    A.PUBLIC_ENDPOINTS.update({"public_offer", "public_offer_pdf", "public_offer_xlsx", "public_offer_respond", "public_offer_logo", "catalog_pdf_image"})

    # =================================================================
    # Каталог
    # =================================================================
    def _sources(c):
        return [dict(r) for r in c.execute(
            "SELECT s.*, (SELECT COUNT(*) FROM catalog_items i WHERE i.source_id=s.id AND i.active=1) AS n "
            "FROM catalog_sources s WHERE company_id=? ORDER BY s.id", (g.company_id,))]

    def _source(c, sid):
        s = c.execute("SELECT * FROM catalog_sources WHERE id=? AND company_id=?", (sid, g.company_id)).fetchone()
        if not s:
            abort(404)
        return dict(s)

    def _running(s):
        return bool(s.get("running_since")) and time.time() - s["running_since"] < 1800

    @app.get("/catalog")
    def catalog_list():
        f = {k: request.args.get(k, "") for k in ("q", "brand", "source", "stock")}
        pg = request.args.get("page", "1")
        page = max(1, int(pg)) if pg.isdigit() else 1
        with con() as c:
            sources = _sources(c)
            sql, args = "FROM catalog_items i JOIN catalog_sources s ON s.id=i.source_id WHERE i.company_id=? AND i.active=1", [g.company_id]
            if f["q"]:
                for w in f["q"].casefold().split():
                    sql += " AND (fold(i.model) LIKE ? OR fold(i.name) LIKE ? OR fold(i.brand) LIKE ?)"
                    args += [f"%{w}%"] * 3
            if f["brand"]:
                sql += " AND i.brand=?"; args.append(f["brand"])
            if f["source"]:
                sql += " AND i.source_id=?"; args.append(f["source"])
            if f["stock"]:
                sql += " AND fold(i.stock) LIKE '%в наличност%'"
            total = c.execute("SELECT COUNT(*) " + sql, args).fetchone()[0]
            rows = [dict(r) for r in c.execute(f"SELECT i.*, s.name AS source_name, s.markup, s.brand_markups, s.prices_with_vat {sql} "
                                               f"ORDER BY i.brand, i.model LIMIT {PAGE} OFFSET {(page - 1) * PAGE}", args)]
            brands = [r[0] for r in c.execute("SELECT DISTINCT brand FROM catalog_items WHERE company_id=? AND active=1 AND COALESCE(brand,'')!='' "
                                              "ORDER BY brand", (g.company_id,))]
            default_mk = db.get_settings(c, g.company_id).get("offer_markup", "0")
        for r in rows:
            src = {"markup": r["markup"], "brand_markups": r["brand_markups"], "prices_with_vat": r["prices_with_vat"]}
            r["net_cost"] = catalog.net_cost(r, src)
            r["sale"], r["mk"] = catalog.sale_price(r["net_cost"], r["brand"], src, default_mk)
        for s in sources:
            s["running_since"] = s["running_since"] if _running(s) else None
        running = any(s["running_since"] for s in sources)
        return render_template("catalog.html", rows=rows, f=f, sources=sources, brands=brands, total=total, page=page,
                               pages=(total + PAGE - 1) // PAGE, running=running)

    @app.route("/catalog/source/<sid>", methods=["GET", "POST"])
    @admin_required
    def catalog_source(sid):
        with con() as c:
            if sid == "new":
                kind = request.values.get("kind", "odoo")
                s = {"id": None, "kind": kind, "name": "", "base_url": "",
                     "login": "", "categories": "", "prices_with_vat": 0, "markup": "", "brand_markups": "", "password_enc": ""}
            else:
                s = _source(c, int(sid))
            if request.method == "POST":
                fm = request.form
                vals = {k: fm.get(k, "").strip() for k in ("name", "base_url", "login", "categories", "markup", "brand_markups")}
                vals["prices_with_vat"] = 1 if fm.get("prices_with_vat") else 0
                vals["markup"] = str(dec(vals["markup"])) if vals["markup"] else ""
                if fm.get("password"):
                    vals["password_enc"] = mailer.encrypt(fm["password"])
                if not vals["name"]:
                    flash("Въведете име на ценовата листа.", "error")
                    return render_template("catalog_source.html", s={**s, **vals}), 400
                if s["kind"] == "odoo" and not re.match(r"^https?://", vals["base_url"]):
                    flash("Адресът трябва да започва с https://", "error")
                    return render_template("catalog_source.html", s={**s, **vals}), 400
                if s["id"]:
                    c.execute(f"UPDATE catalog_sources SET {', '.join(f'{k}=?' for k in vals)} WHERE id=? AND company_id=?",
                              [*vals.values(), s["id"], g.company_id])
                else:
                    vals.update(company_id=g.company_id, kind=s["kind"])
                    s["id"] = c.execute(f"INSERT INTO catalog_sources ({', '.join(vals)}) VALUES ({','.join('?' * len(vals))})",
                                        list(vals.values())).lastrowid
                flash("Записано.", "ok")
                return redirect(url_for("catalog_source", sid=s["id"]))
        return render_template("catalog_source.html", s=s)

    @app.post("/catalog/source/<int:sid>/delete")
    @admin_required
    def catalog_source_delete(sid):
        with con() as c:
            _source(c, sid)
            c.execute("DELETE FROM catalog_sources WHERE id=? AND company_id=?", (sid, g.company_id))
        flash("Ценовата листа и артикулите ѝ са изтрити (направените оферти не се променят).", "ok")
        return redirect(url_for("catalog_list"))

    @app.post("/catalog/source/<int:sid>/test")
    @admin_required
    def catalog_source_test(sid):
        import odoo_shop
        with con() as c:
            s = _source(c, sid)
        try:
            r = odoo_shop.test_connection(s["base_url"], s["login"], mailer.decrypt(s["password_enc"] or ""))
            if r["priced"]:
                smp = r["sample"][0]
                flash(f"✓ Връзката работи: вход {'успешен' if r['logged_in'] else 'не е потвърден'}, "
                      f"{r['priced']} от {r['products']} продукта на 1-ва страница са с цени (напр. {smp['model'] or smp['name']} — "
                      f"{smp['price']} {smp['currency']}). Марки във филтъра: {', '.join(r['brands']) or 'няма'}.", "ok")
            else:
                flash(f"Връзката работи, но продуктите са без цени ({r['products']} на страница). Проверете потребителя и паролата.", "error")
        except Exception as e:
            flash(f"Грешка: {e}", "error")
        return redirect(url_for("catalog_source", sid=sid))

    @app.post("/catalog/source/<int:sid>/sync")
    @admin_required
    def catalog_source_sync(sid):
        import catalog_sync
        with con() as c:
            s = _source(c, sid)
            if _running(s):
                flash("Синхронизацията вече тече.", "error")
                return redirect(url_for("catalog_list"))
            c.execute("UPDATE catalog_sources SET running_since=?, last_status=? WHERE id=?", (time.time(), "Стартиране…", sid))
        threading.Thread(target=catalog_sync.run, args=(sid,), daemon=True).start()
        flash("Синхронизацията започна — отнема няколко минути. Страницата се обновява сама.", "ok")
        return redirect(url_for("catalog_list"))

    # ---------- импорт от файл ----------
    def _cat_dir():
        d = os.path.join(db.DATA_DIR, "imports", str(g.company_id))
        os.makedirs(d, exist_ok=True)
        return d

    @app.route("/catalog/import", methods=["GET", "POST"])
    @admin_required
    def catalog_import():
        with con() as c:
            sources = [s for s in _sources(c) if s["kind"] == "file"]
        if request.method == "POST" and "file" in request.files:
            f = request.files["file"]
            ext = os.path.splitext(f.filename or "")[1].lower()
            if ext not in (".xlsx", ".xlsm", ".csv", ".pdf"):
                flash("Изберете .xlsx, .csv или .pdf файл.", "error")
                return redirect(url_for("catalog_import"))
            tok = uuid.uuid4().hex
            dest = os.path.join(_cat_dir(), f"cat_{tok}{ext}")
            f.save(dest)
            if ext == ".pdf":  # разборът е бавен — веднъж тук, после от кеша
                try:
                    catalog.read_table(dest)
                except Exception as e:
                    for p_ in (dest, dest + ".json"):
                        if os.path.exists(p_):
                            os.remove(p_)
                    flash(f"PDF-ът не може да бъде прочетен: {e}", "error")
                    return redirect(url_for("catalog_import"))
            return redirect(url_for("catalog_import_map", token=tok, source=request.form.get("source", "")))
        return render_template("catalog_import.html", sources=sources)

    def _cat_path(token):
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            abort(404)
        for fn in os.listdir(_cat_dir()):
            if fn.startswith(f"cat_{token}.") and not fn.endswith(".json"):
                return os.path.join(_cat_dir(), fn)
        abort(404)

    @app.route("/catalog/import/<token>", methods=["GET", "POST"])
    @admin_required
    def catalog_import_map(token):
        path = _cat_path(token)
        try:
            head, data = catalog.read_table(path)
        except Exception as e:
            flash(f"Файлът не може да бъде прочетен: {e}", "error")
            return redirect(url_for("catalog_import"))
        with con() as c:
            sources = [s for s in _sources(c) if s["kind"] == "file"]
        mapping = catalog.guess_mapping(head)
        if request.method == "POST" and request.form.get("go"):
            fm = request.form
            mapping = {k: fm.get(f"m_{k}") for k in catalog.FIELDS if fm.get(f"m_{k}") in head}
            if not mapping.get("cost") or not (mapping.get("model") or mapping.get("name")):
                flash("Изберете поне колони за цена и модел или описание.", "error")
            else:
                items = catalog.items_from_table(data, mapping, fm.get("default_brand", "").strip())
                cur = fm.get("currency", "EUR")
                for it in items:
                    it["currency"] = cur
                with con() as c:
                    sid = fm.get("source_id")
                    if sid and sid.isdigit() and any(s["id"] == int(sid) for s in sources):
                        sid = int(sid)
                        c.execute("UPDATE catalog_sources SET prices_with_vat=?, markup=COALESCE(NULLIF(?, ''), markup) WHERE id=?",
                                  (1 if fm.get("prices_with_vat") else 0, fm.get("markup", "").strip(), sid))
                    else:
                        sid = c.execute("INSERT INTO catalog_sources(company_id, name, kind, prices_with_vat, markup) VALUES (?,?,?,?,?)",
                                        (g.company_id, fm.get("new_name", "").strip() or os.path.basename(path), "file",
                                         1 if fm.get("prices_with_vat") else 0, fm.get("markup", "").strip())).lastrowid
                    new, upd = catalog.upsert_items(c, g.company_id, sid, items, deactivate_missing=bool(fm.get("replace")))
                    c.execute("UPDATE catalog_sources SET last_sync=?, last_status=?, last_count=? WHERE id=?",
                              (datetime.now().isoformat(timespec="seconds"), f"Импорт от файл: {new} нови, {upd} обновени", new + upd, sid))
                for p_ in (path, path + ".json"):
                    if os.path.exists(p_):
                        os.remove(p_)
                flash(f"Импортирани {len(items)} артикула ({new} нови, {upd} обновени). Пропуснати без цена: {len(data) - len(items)}.", "ok")
                return redirect(url_for("catalog_list", source=sid))
        pc = mapping.get("cost")
        vals = [str(r.get(pc, "")).lower() for r in data[:200]] if pc else []
        cur_guess = "BGN" if sum(("лв" in v or "bgn" in v) for v in vals) > len(vals) / 2 else "EUR"
        return render_template("catalog_import_map.html", head=head, sample=data[:8], count=len(data), mapping=mapping, cur_guess=cur_guess,
                               FIELDS=catalog.FIELDS, sources=sources, token=token, preselect=request.args.get("source", ""))

    @app.get("/cimg/<name>")
    def catalog_pdf_image(name):
        """Снимки, изрязани от PDF ценови листи (публични — ползват се и в публичната оферта)."""
        p = catalog.local_image("/cimg/" + name)
        if not p:
            abort(404)
        return send_file(p, mimetype="image/png", max_age=30 * 86400)

    @app.get("/api/catalog")
    def api_catalog():
        q = request.args.get("q", "").strip()
        if len(q) < 2:
            return jsonify([])
        with con() as c:
            sql = ("SELECT i.*, s.name AS source_name, s.markup, s.brand_markups, s.prices_with_vat FROM catalog_items i "
                   "JOIN catalog_sources s ON s.id=i.source_id WHERE i.company_id=? AND i.active=1")
            args = [g.company_id]
            for w in q.casefold().split()[:5]:
                sql += " AND (fold(i.model) LIKE ? OR fold(i.name) LIKE ? OR fold(i.brand) LIKE ?)"
                args += [f"%{w}%"] * 3
            rows = c.execute(sql + " ORDER BY CASE WHEN fold(i.model)=? THEN 0 WHEN fold(i.model) LIKE ? THEN 1 ELSE 2 END, i.model LIMIT 25",
                             args + [q.casefold(), q.casefold() + "%"]).fetchall()
            s = db.get_settings(c, g.company_id)
        out = []
        for r in rows:
            r = dict(r)
            src = {"markup": r["markup"], "brand_markups": r["brand_markups"], "prices_with_vat": r["prices_with_vat"]}
            cost = catalog.net_cost(r, src)
            sale, mk = catalog.sale_price(cost, r["brand"], src, s.get("offer_markup", "0"))
            out.append({"id": r["id"], "brand": r["brand"] or "", "model": r["model"] or "", "name": r["name"] or "", "unit": r["unit"] or "бр.",
                        "cost": str(cost), "price": str(sale), "markup": str(mk), "stock": r["stock"] or "", "image_url": r["image_url"] or "",
                        "source": r["source_name"], "updated": (r["updated_at"] or "")[:10]})
        return jsonify(out)

    # =================================================================
    # Оферти
    # =================================================================
    def _offer_filters():
        return {k: request.args.get(k, "") for k in ("q", "status", "date_from", "date_to")}

    @app.get("/offers")
    def offers_list():
        f = _offer_filters()
        sql, args = "SELECT * FROM offers WHERE company_id=?", [g.company_id]
        if f["q"]:
            sql += " AND (CAST(number AS TEXT) LIKE ? OR fold(p_name) LIKE ? OR fold(title) LIKE ? OR p_eik LIKE ?)"
            args += [f"%{f['q'].lstrip('0')}%", f"%{f['q'].casefold()}%", f"%{f['q'].casefold()}%", f"%{f['q']}%"]
        if f["status"] == "expired":
            sql += " AND status IN ('draft','sent') AND valid_until < ?"; args.append(date.today().isoformat())
        elif f["status"]:
            sql += " AND status=?"; args.append(f["status"])
        if f["date_from"]:
            sql += " AND offer_date>=?"; args.append(f["date_from"])
        if f["date_to"]:
            sql += " AND offer_date<=?"; args.append(f["date_to"])
        with con() as c:
            rows = c.execute(sql + " ORDER BY number DESC LIMIT 500", args).fetchall()
            all_rows = c.execute(sql.replace("SELECT *", "SELECT status, base", 1), args).fetchall()
        stats = {k: Decimal(0) for k in OFFER_STATUSES}
        for r in all_rows:
            stats[r["status"]] = stats.get(r["status"], Decimal(0)) + dec(r["base"])
        return render_template("offers.html", rows=rows, f=f, stats=stats, today=date.today().isoformat())

    def _next_offer_number(c):
        s = db.get_settings(c, g.company_id)
        last = c.execute("SELECT MAX(number) FROM offers WHERE company_id=?", (g.company_id,)).fetchone()[0] or 0
        return max(int(dec(s.get("next_offer"), "1")), last + 1)

    def _empty_offer(c):
        s = db.get_settings(c, g.company_id)
        days = int(dec(s.get("offer_valid_days"), "30"))
        return {"id": None, "number": _next_offer_number(c), "title": "", "offer_date": date.today().isoformat(),
                "valid_until": (date.today() + timedelta(days=days)).isoformat() if days else "",
                "partner_id": None, "p_name": "", "p_eik": "", "p_vat_no": "", "p_mol": "", "p_city": "", "p_address": "", "p_email": "", "p_phone": "",
                "intro": s.get("offer_intro", ""), "terms": s.get("offer_terms", ""), "note": "", "currency": "EUR", "discount": "0",
                "show_images": 0, "show_vat_prices": 0, "status": "draft", "prepared_by": g.user.get("full_name") or g.user["username"]}

    def _offer_load(c, oid):
        o = c.execute("SELECT * FROM offers WHERE id=? AND company_id=?", (oid, g.company_id)).fetchone()
        if not o:
            abort(404)
        lines = [dict(r) for r in c.execute("SELECT * FROM offer_lines WHERE offer_id=? ORDER BY pos", (oid,))]
        return dict(o), lines

    def _offer_form(c, o, lines):
        s = db.get_settings(c, g.company_id)
        partners = c.execute("SELECT * FROM partners WHERE company_id=? ORDER BY fold(name)", (g.company_id,)).fetchall()
        has_catalog = c.execute("SELECT 1 FROM catalog_items WHERE company_id=? AND active=1 LIMIT 1", (g.company_id,)).fetchone() is not None
        dv = s.get("default_vat", "20") if s.get("vat_registered") == "1" else "0"
        lv = A.stock.levels(c, g.company_id)
        items = [{"id": r["id"], "code": r["code"] or "", "name": r["name"], "unit": r["unit"] or "бр.", "price": r["price"], "vat_rate": r["vat_rate"],
                  "cost": str(lv[r["id"]]["avg_cost"]) if r["id"] in lv and lv[r["id"]]["avg_cost"] else ""}
                 for r in c.execute("SELECT * FROM items WHERE company_id=? ORDER BY fold(name)", (g.company_id,))]
        return render_template("offer_form.html", o=o, lines=lines, partners=partners, has_catalog=has_catalog, default_vat=dv, items=items)

    @app.get("/offers/new")
    def offer_new():
        with con() as c:
            o = _empty_offer(c)
            pid = request.args.get("partner")
            if pid:
                p = c.execute("SELECT * FROM partners WHERE id=? AND company_id=?", (pid, g.company_id)).fetchone()
                if p:
                    o.update(partner_id=p["id"], **{f"p_{k}": p[k] or "" for k in ("name", "eik", "vat_no", "mol", "city", "address", "email", "phone")})
            return _offer_form(c, o, [])

    @app.get("/offers/<int:oid>/edit")
    def offer_edit(oid):
        with con() as c:
            o, lines = _offer_load(c, oid)
            return _offer_form(c, o, lines)

    OFFER_FIELDS = ("title", "offer_date", "valid_until", "p_name", "p_eik", "p_vat_no", "p_mol", "p_city", "p_address", "p_email", "p_phone",
                    "intro", "terms", "note", "prepared_by")

    @app.post("/offers/save")
    def offer_save():
        fm = request.form
        oid = int(fm["id"]) if fm.get("id") else None
        raw = []
        cols = ("kind", "brand", "model", "name", "unit", "qty", "price", "discount", "vat", "cost", "optional", "catalog", "image")
        lists = {k: fm.getlist(f"l_{k}") for k in cols}
        for i in range(len(lists["kind"])):
            v = {k: (lists[k][i] if i < len(lists[k]) else "") for k in cols}
            kind = v["kind"] if v["kind"] in LINE_KINDS else "item"
            if kind == "item" and not (v["name"].strip() or v["model"].strip()):
                continue
            if kind != "item" and not v["name"].strip():
                continue
            raw.append({"kind": kind, "brand": v["brand"].strip(), "model": v["model"].strip(), "name": v["name"].strip(),
                        "unit": v["unit"].strip() or "бр.", "qty": v["qty"], "price": v["price"], "discount": v["discount"],
                        "vat_rate": v["vat"], "cost": v["cost"], "optional": 1 if v["optional"] == "1" else 0,
                        "catalog_item_id": int(v["catalog"]) if v["catalog"].isdigit() else None, "image_url": v["image"].strip()})
        res = calc_offer(raw, fm.get("discount", "0"))
        vals = {k: fm.get(k, "").strip() for k in OFFER_FIELDS}
        vals.update(discount=str(dec(fm.get("discount"))), show_images=1 if fm.get("show_images") else 0,
                    show_vat_prices=1 if fm.get("show_vat_prices") else 0, base=str(res["base"]), vat=str(res["vat"]),
                    total=str(res["total"]), cost_total=str(res["cost_total"]))
        errors = []
        if not vals["p_name"]:
            errors.append("Липсва клиент.")
        if not any(l["kind"] == "item" for l in raw):
            errors.append("Добавете поне една позиция.")
        if not vals["offer_date"]:
            errors.append("Липсва дата.")
        for l in raw:
            bad = [l[k] for k in ("qty", "price", "discount", "vat_rate", "cost") if l["kind"] == "item" and not db.is_num(l[k])]
            if bad:
                errors.append(f"„{l['model'] or l['name']}“: „{bad[0]}“ не е валидно число.")
        if not db.is_num(fm.get("discount", "")):
            errors.append("Общата отстъпка не е валидно число.")
        with con() as c:
            if oid:
                _offer_load(c, oid)
            number = int(dec(fm.get("number"), "0"))
            if number <= 0:
                errors.append("Невалиден номер.")
            elif c.execute("SELECT 1 FROM offers WHERE company_id=? AND number=? AND id IS NOT ?", (g.company_id, number, oid)).fetchone():
                errors.append(f"Оферта № {offer_no(number)} вече съществува.")
            if errors:
                for e in errors:
                    flash(e, "error")
                o = dict(_empty_offer(c), **vals, id=oid, number=number or fm.get("number"))
                return _offer_form(c, o, raw), 400
            pid = A.checked_partner(c, fm.get("partner_id"), vals["p_eik"])
            if fm.get("save_partner"):
                pv = (vals["p_name"], vals["p_eik"], vals["p_vat_no"], vals["p_mol"], vals["p_city"], vals["p_address"], vals["p_email"], vals["p_phone"])
                pset = ("name=?, eik=?, vat_no=?, mol=?, city=?, address=?, email=COALESCE(NULLIF(?, ''), email), "
                        "phone=COALESCE(NULLIF(?, ''), phone)")
                if pid:
                    c.execute(f"UPDATE partners SET {pset} WHERE id=? AND company_id=?", (*pv, pid, g.company_id))
                else:
                    ex = c.execute("SELECT id FROM partners WHERE company_id=? AND eik!='' AND eik=?", (g.company_id, vals["p_eik"])).fetchone() \
                        if vals["p_eik"] else None
                    pid = ex["id"] if ex else c.execute("INSERT INTO partners(company_id, name, eik, vat_no, mol, city, address, email, phone) "
                                                        "VALUES (?,?,?,?,?,?,?,?,?)", (g.company_id, *pv)).lastrowid
            vals.update(partner_id=pid, number=number)
            if oid:
                c.execute(f"UPDATE offers SET {', '.join(f'{k}=?' for k in vals)} WHERE id=? AND company_id=?", [*vals.values(), oid, g.company_id])
                c.execute("DELETE FROM offer_lines WHERE offer_id=?", (oid,))
            else:
                vals.update(company_id=g.company_id, created_by=g.user["id"], status="draft")
                oid = c.execute(f"INSERT INTO offers ({', '.join(vals)}) VALUES ({','.join('?' * len(vals))})", list(vals.values())).lastrowid
            for i, l in enumerate(res["lines"]):
                c.execute("INSERT INTO offer_lines(offer_id, pos, kind, brand, model, name, unit, qty, price, discount, vat_rate, amount, cost, "
                          "optional, catalog_item_id, image_url) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (oid, i, l["kind"], l.get("brand"), l.get("model"), l.get("name"), l.get("unit"),
                           *(str(l[k]) if l["kind"] == "item" else None for k in ("qty", "price", "discount", "vat_rate", "amount", "cost")),
                           l.get("optional", 0), l.get("catalog_item_id"), l.get("image_url")))
        flash(f"Оферта № {offer_no(number)} е записана.", "ok")
        return redirect(url_for("offer_view", oid=oid))

    def _offer_public_url(token):
        path = url_for("public_offer", token=token)
        return (A.PUBLIC_URL + path) if A.PUBLIC_URL else url_for("public_offer", token=token, _external=True)

    @app.get("/offers/<int:oid>")
    def offer_view(oid):
        with con() as c:
            o, lines = _offer_load(c, oid)
            mails = c.execute("SELECT * FROM email_log WHERE company_id=? AND subject LIKE ? ORDER BY id DESC LIMIT 10",
                              (g.company_id, f"%{offer_no(o['number'])}%")).fetchall()
            smtp_ok = mailer.smtp_ready(db.get_settings(c, g.company_id))
            doc = c.execute("SELECT id, doc_type, number FROM documents WHERE id=? AND company_id=?", (o["doc_id"], g.company_id)).fetchone() \
                if o.get("doc_id") else None
        res = calc_offer(lines, o["discount"])
        return render_template("offer_view.html", o=o, res=res, smtp_ok=smtp_ok, mails=mails, doc=doc, today=date.today().isoformat(),
                               share_url=_offer_public_url(o["public_token"]) if o.get("public_token") else None)

    @app.post("/offers/<int:oid>/status")
    def offer_status(oid):
        st = request.form.get("status")
        if st in OFFER_STATUSES:
            with con() as c:
                _offer_load(c, oid)
                c.execute("UPDATE offers SET status=? WHERE id=? AND company_id=?", (st, oid, g.company_id))
            flash(f"Статус: {OFFER_STATUSES[st]}", "ok")
        return redirect(url_for("offer_view", oid=oid))

    @app.post("/offers/<int:oid>/duplicate")
    def offer_duplicate(oid):
        with con() as c:
            o, lines = _offer_load(c, oid)
            fresh = _empty_offer(c)
            keep = {k: o[k] for k in ("title", "partner_id", "p_name", "p_eik", "p_vat_no", "p_mol", "p_city", "p_address", "p_email", "p_phone",
                                      "intro", "terms", "note", "currency", "discount", "show_images", "show_vat_prices", "base", "vat", "total", "cost_total")}
            keep.update(company_id=g.company_id, number=fresh["number"], offer_date=fresh["offer_date"], valid_until=fresh["valid_until"],
                        status="draft", prepared_by=fresh["prepared_by"], created_by=g.user["id"])
            nid = c.execute(f"INSERT INTO offers ({', '.join(keep)}) VALUES ({','.join('?' * len(keep))})", list(keep.values())).lastrowid
            for l in lines:
                l = {k: v for k, v in l.items() if k != "id"}
                l["offer_id"] = nid
                c.execute(f"INSERT INTO offer_lines ({', '.join(l)}) VALUES ({','.join('?' * len(l))})", list(l.values()))
        flash(f"Създадено копие — оферта № {offer_no(fresh['number'])}.", "ok")
        return redirect(url_for("offer_edit", oid=nid))

    @app.post("/offers/<int:oid>/delete")
    @admin_required
    def offer_delete(oid):
        with con() as c:
            o, _ = _offer_load(c, oid)
            c.execute("DELETE FROM offers WHERE id=? AND company_id=?", (oid, g.company_id))
        flash(f"Оферта № {offer_no(o['number'])} е изтрита.", "ok")
        return redirect(url_for("offers_list"))

    @app.post("/offers/<int:oid>/share")
    def offer_share(oid):
        with con() as c:
            o, _ = _offer_load(c, oid)
            if request.form.get("action") == "revoke":
                c.execute("UPDATE offers SET public_token=NULL WHERE id=?", (oid,))
                flash("Публичният линк е спрян.", "ok")
            else:
                if not o.get("public_token"):
                    c.execute("UPDATE offers SET public_token=? WHERE id=?", (secrets.token_urlsafe(18), oid))
                flash("Публичният линк е създаден.", "ok")
        return redirect(url_for("offer_view", oid=oid))

    @app.get("/offers/<int:oid>/to/<doc_type>")
    def offer_to_doc(oid, doc_type):
        if doc_type not in ("proforma", "invoice"):
            abort(400)
        with con() as c:
            _offer_load(c, oid)
        return redirect(url_for("doc_new", type=doc_type, offer=oid))

    # ---------- файлове ----------
    def _file_name(o, ext):
        return f"Oferta_{offer_no(o['number'])}{('_' + re.sub(r'[^\w]+', '_', o['p_name'] or ''))[:40] if o.get('p_name') else ''}.{ext}"

    def _render(c, o, lines, company_id, kind):
        import offer_export
        s = db.get_settings(c, company_id)
        res = calc_offer(lines, o["discount"])
        return offer_export.pdf(o, res, s) if kind == "pdf" else offer_export.xlsx(o, res, s)

    @app.get("/offers/<int:oid>/pdf")
    def offer_pdf(oid):
        with con() as c:
            o, lines = _offer_load(c, oid)
            data = _render(c, o, lines, g.company_id, "pdf")
        return send_file(io.BytesIO(data), mimetype="application/pdf", download_name=_file_name(o, "pdf"),
                         as_attachment=bool(request.args.get("download")))

    @app.get("/offers/<int:oid>/xlsx")
    def offer_xlsx(oid):
        with con() as c:
            o, lines = _offer_load(c, oid)
            data = _render(c, o, lines, g.company_id, "xlsx")
        return send_file(io.BytesIO(data), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         download_name=_file_name(o, "xlsx"), as_attachment=True)

    # ---------- email ----------
    @app.route("/offers/<int:oid>/send", methods=["GET", "POST"])
    def offer_send(oid):
        with con() as c:
            o, lines = _offer_load(c, oid)
            s = db.get_settings(c, g.company_id)
            back = url_for("offer_view", oid=oid)
            title = f"Оферта № {offer_no(o['number'])}"
            if not mailer.smtp_ready(s):
                flash("Първо настройте SMTP в Настройки → Email.", "error")
                return redirect(back)
            if request.method == "GET":
                to = o.get("p_email") or ""
                if not to and o["partner_id"]:
                    p = c.execute("SELECT email FROM partners WHERE id=? AND company_id=?", (o["partner_id"], g.company_id)).fetchone()
                    to = p["email"] if p and p["email"] else ""
                body = (f"Здравейте,\n\nИзпращаме Ви оферта № {offer_no(o['number'])}{(' — ' + o['title']) if o['title'] else ''} "
                        f"на стойност {A.money(o['total'] or 0)} {o['currency'] or 'EUR'} с ДДС"
                        f"{(', валидна до ' + A.d_bg(o['valid_until'])) if o['valid_until'] else ''}.\n\n"
                        f"Можете да я разгледате и потвърдите онлайн тук:\n{{линк}}\n\nПоздрави,\n{o['prepared_by'] or ''}\n{s.get('company_name', '')}")
                f = {"to": to, "subject": f"{title} от {s.get('company_name', '')}", "body": body, "attach": "1", "save_email": "1"}
                return render_template("doc_send.html", doc=o, f=f, send_title=f"Изпращане: {title}", back_url=back)
            fm = request.form
            to, bad_to = A._emails(fm.get("to"))
            cc, bad_cc = A._emails(fm.get("cc"))
            if not to or bad_to or bad_cc:
                flash("Невалиден email адрес: " + ", ".join(bad_to + bad_cc) if bad_to or bad_cc else "Въведете получател.", "error")
                return render_template("doc_send.html", doc=o, f=fm, send_title=f"Изпращане: {title}", back_url=back), 400
            body, subject = fm.get("body", ""), fm.get("subject", "").strip() or title
            if "{линк}" in body or "{линк}" in subject:
                if not o.get("public_token"):
                    o["public_token"] = secrets.token_urlsafe(18)
                    c.execute("UPDATE offers SET public_token=? WHERE id=?", (o["public_token"], oid))
                link = _offer_public_url(o["public_token"])
                body, subject = body.replace("{линк}", link), subject.replace("{линк}", link)
            atts = []
            if fm.get("attach"):
                atts.append((_file_name(o, "pdf"), _render(c, o, lines, g.company_id, "pdf"), "application", "pdf"))
            if fm.get("attach_xlsx"):
                atts.append((_file_name(o, "xlsx"), _render(c, o, lines, g.company_id, "xlsx"), "application",
                             "vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
            try:
                mailer.send(s, to, subject, body, cc=cc, attachments=atts, reply_to=g.user.get("email") or s.get("company_email") or None)
                status, err = "sent", None
            except Exception as e:
                status, err = "error", f"{type(e).__name__}: {e}"
            c.execute("INSERT INTO email_log(company_id, document_id, user_id, recipients, subject, status, error) VALUES (?,?,?,?,?,?,?)",
                      (g.company_id, None, g.user["id"], ", ".join(to + cc), subject, status, err))
            if status == "sent":
                c.execute("UPDATE offers SET sent_at=CURRENT_TIMESTAMP, status=CASE WHEN status='draft' THEN 'sent' ELSE status END, "
                          "p_email=COALESCE(NULLIF(p_email,''), ?) WHERE id=?", (to[0], oid))
                if fm.get("save_email") and o["partner_id"]:
                    c.execute("UPDATE partners SET email=? WHERE id=? AND company_id=? AND COALESCE(email,'')=''", (to[0], o["partner_id"], g.company_id))
                flash(f"Изпратено до {', '.join(to + cc)}.", "ok")
                return redirect(back)
            flash(f"Грешка при изпращане: {err}", "error")
            return render_template("doc_send.html", doc=o, f=fm, send_title=f"Изпращане: {title}", back_url=back), 502

    # ---------- публична страница ----------
    def _public(token):
        if not token or len(token) < 16:
            abort(404)
        with con() as c:
            o = c.execute("SELECT * FROM offers WHERE public_token=?", (token,)).fetchone()
            if not o:
                abort(404)
            lines = [dict(r) for r in c.execute("SELECT * FROM offer_lines WHERE offer_id=? ORDER BY pos", (o["id"],))]
            s = db.get_settings(c, o["company_id"])
        return dict(o), lines, s

    @app.get("/o/<token>")
    def public_offer(token):
        o, lines, s = _public(token)
        if not g.user or g.company_id != o["company_id"]:
            with con() as c:
                c.execute("UPDATE offers SET view_count=COALESCE(view_count,0)+1, viewed_at=COALESCE(viewed_at, CURRENT_TIMESTAMP) WHERE id=?", (o["id"],))
        res = calc_offer(lines, o["discount"])
        expired = bool(o["valid_until"]) and o["valid_until"] < date.today().isoformat() and o["status"] in ("draft", "sent")
        resp = app.make_response(render_template("public_offer.html", o=o, res=res, s=s, token=token, expired=expired))
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @app.get("/o/<token>/logo.png")
    def public_offer_logo(token):
        _, _, s = _public(token)
        p = A.pdf_logo_path(s)
        if not p:
            abort(404)
        return send_file(p, mimetype="image/png", max_age=3600)

    @app.get("/o/<token>/pdf")
    def public_offer_pdf(token):
        import offer_export
        o, lines, s = _public(token)
        data = offer_export.pdf(o, calc_offer(lines, o["discount"]), s)
        return send_file(io.BytesIO(data), mimetype="application/pdf", download_name=_file_name(o, "pdf"),
                         as_attachment=bool(request.args.get("download")))

    @app.get("/o/<token>/xlsx")
    def public_offer_xlsx(token):
        import offer_export
        o, lines, s = _public(token)
        data = offer_export.xlsx(o, calc_offer(lines, o["discount"]), s)
        return send_file(io.BytesIO(data), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         download_name=_file_name(o, "xlsx"), as_attachment=True)

    @app.post("/o/<token>/respond")
    def public_offer_respond(token):
        o, _, s = _public(token)
        action = request.form.get("action")
        name = request.form.get("name", "").strip()[:120]
        note = request.form.get("note", "").strip()[:2000]
        if action not in ("accept", "reject") or o["status"] in ("accepted", "rejected"):
            return redirect(url_for("public_offer", token=token))
        if action == "accept" and not name:
            flash("Моля, въведете име, за да потвърдите.", "error")
            return redirect(url_for("public_offer", token=token) + "#respond")
        if o["valid_until"] and o["valid_until"] < date.today().isoformat() and action == "accept":
            flash("Офертата е с изтекла валидност — свържете се с нас за актуализирана.", "error")
            return redirect(url_for("public_offer", token=token))
        st = "accepted" if action == "accept" else "rejected"
        with con() as c:
            c.execute("UPDATE offers SET status=?, responded_at=CURRENT_TIMESTAMP, response_name=?, response_note=? WHERE id=?",
                      (st, name, note, o["id"]))
        notify_to = s.get("company_email") or s.get("smtp_from")
        if mailer.smtp_ready(s) and notify_to:
            try:
                mailer.send(s, [notify_to], f"Оферта № {offer_no(o['number'])} е {'ПРИЕТА' if st == 'accepted' else 'отказана'} — {o['p_name']}",
                            f"Клиент: {o['p_name']}\nОтговор: {OFFER_STATUSES[st]}\nИме: {name or '—'}\nКоментар: {note or '—'}\n"
                            f"Стойност: {A.money(o['total'] or 0)} {o['currency'] or 'EUR'} с ДДС")
            except Exception:
                pass
        flash("Благодарим! Офертата е потвърдена — ще се свържем с Вас." if st == "accepted" else "Благодарим за отговора.", "ok")
        return redirect(url_for("public_offer", token=token))
