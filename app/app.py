import csv
import hmac
import io
import json
import os
import re
import secrets
import subprocess
import shutil
import sqlite3
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, send_file,
                   session, url_for)
from markupsafe import Markup
from werkzeug.security import check_password_hash, generate_password_hash

import db
import importer
import importer_ip
import lookup as eik_lookup
import mailer
import ocr
import stock
from pdf import LOGO_SIZES, TEMPLATES as PDF_TEMPLATES, d_bg, logo_path as pdf_logo_path, money, qty_fmt, render_pdf, uprice
from words import amount_in_words

db.init()
app = Flask(__name__)
app.secret_key = db.secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=int(os.environ.get("MAX_UPLOAD_MB", "200")) * 1024 * 1024,
)
if os.environ.get("BEHIND_PROXY", "1") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

ALLOW_REGISTRATION = os.environ.get("ALLOW_REGISTRATION", "true").lower()  # true | false | first
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")

DOC_TYPES = {"invoice": "Фактура", "proforma": "Проформа", "credit": "Кредитно известие", "debit": "Дебитно известие"}
DOC_TYPES_LC = {"invoice": "фактура", "proforma": "проформа фактура", "credit": "кредитно известие", "debit": "дебитно известие"}
STATUSES = {"unpaid": "Неплатена", "paid": "Платена", "cancelled": "Анулирана"}
ROLES = {"owner": "Собственик", "admin": "Администратор", "user": "Потребител"}
PAYMENTS = ["Банков превод", "В брой", "С карта", "Наложен платеж", "Прихващане"]
PUBLIC_ENDPOINTS = {"login", "register", "static", "health", "public_doc", "public_pdf", "public_logo"}


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


app.jinja_env.globals.update(
    DOC_TYPES=DOC_TYPES, STATUSES=STATUSES, PAYMENTS=PAYMENTS, ROLES=ROLES, PDF_TEMPLATES=PDF_TEMPLATES, LOGO_SIZES=LOGO_SIZES,
    LOGO_CSS={"s": "max-height:40px;max-width:160px", "m": "max-height:56px;max-width:220px", "l": "max-height:80px;max-width:320px", "xl": "max-height:110px;max-width:440px"},
    csrf_field=lambda: Markup(f'<input type="hidden" name="csrf" value="{csrf_token()}">'),
    csrf_token=csrf_token)


def static_v(name):
    """Адрес на статичен файл с версия — след обновяване браузърът зарежда новия без Ctrl+F5."""
    try:
        v = int(os.path.getmtime(os.path.join(app.static_folder, name)))
    except OSError:
        v = 0
    return url_for("static", filename=name, v=v)


app.jinja_env.globals["static_v"] = static_v
app.jinja_env.filters.update(money=money, qty=qty_fmt, dbg=d_bg, dict=dict, uprice=uprice)


def con():
    return db.connect()


def sign(doc_type):
    return Decimal(-1) if doc_type == "credit" else Decimal(1)


# =====================================================================
# Автентикация, фирма, роли, CSRF
# =====================================================================
@app.before_request
def _load_user():
    g.user, g.company_id, g.role, g.companies = None, None, None, []
    if request.method == "POST" and request.endpoint not in ("public_doc",):
        tok = request.form.get("csrf") or request.headers.get("X-CSRF-Token", "")
        if not tok or not hmac.compare_digest(tok, session.get("csrf", "")):
            abort(400, "Невалидна сесия (CSRF). Презаредете страницата.")
    uid = session.get("uid")
    if uid:
        with con() as c:
            u = c.execute("SELECT * FROM users WHERE id=? AND is_active=1", (uid,)).fetchone()
            if u and session.get("pwv") == u["password_hash"][-12:]:
                g.user = dict(u)
                g.companies = [dict(r) for r in c.execute(
                    "SELECT c.id, c.name, m.role FROM memberships m JOIN companies c ON c.id=m.company_id "
                    "WHERE m.user_id=? ORDER BY c.name", (uid,))]
                cur = next((x for x in g.companies if x["id"] == session.get("cid")), None) or (g.companies[0] if g.companies else None)
                if cur:
                    g.company_id, g.role = cur["id"], cur["role"]
                    g.company_name = cur["name"]
                    session["cid"] = cur["id"]
            else:
                session.clear()
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:
        return
    if not g.user:
        return redirect(url_for("login", next=request.full_path if request.method == "GET" else None))
    if not g.company_id and request.endpoint not in ("company_new", "logout", "account", "api_lookup"):
        return redirect(url_for("company_new"))


def role_required(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if g.role not in roles:
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


admin_required = role_required("owner", "admin")


def _throttle_key(username):
    return f"{request.remote_addr}|{(username or '').lower()}"


def _blocked(c, key):
    r = c.execute("SELECT fails, last_at FROM login_attempts WHERE key=?", (key,)).fetchone()
    return bool(r and r["fails"] >= 5 and time.time() - r["last_at"] < 900)


def _login_user(c, user, remember=False):
    session.clear()
    session.permanent = remember
    session["uid"] = user["id"]
    session["pwv"] = user["password_hash"][-12:]  # смяна на паролата прекратява другите сесии
    c.execute("UPDATE users SET last_login=CURRENT_TIMESTAMP WHERE id=?", (user["id"],))


def _safe_next(n):
    return n if n and n.startswith("/") and not n.startswith("//") else url_for("documents")


def _validate_password(pw, pw2):
    if len(pw) < 8:
        return "Паролата трябва да е поне 8 символа."
    if pw != pw2:
        return "Паролите не съвпадат."
    return None


def registration_open(c):
    if ALLOW_REGISTRATION == "true":
        return True
    if ALLOW_REGISTRATION == "first":
        return c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    return c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0  # 'false': само първоначална настройка


@app.get("/health")
def health():
    return "ok"


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("documents"))
    with con() as c:
        reg_open = registration_open(c)
        if c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            return redirect(url_for("register"))
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            key = _throttle_key(username)
            if _blocked(c, key):
                flash("Твърде много неуспешни опити. Опитайте след 15 минути.", "error")
                return render_template("login.html", reg_open=reg_open), 429
            u = c.execute("SELECT * FROM users WHERE username=? AND is_active=1", (username,)).fetchone()
            if u and check_password_hash(u["password_hash"], request.form.get("password", "")):
                c.execute("DELETE FROM login_attempts WHERE key=?", (key,))
                _login_user(c, u, bool(request.form.get("remember")))
                return redirect(_safe_next(request.form.get("next")))
            c.execute("INSERT INTO login_attempts(key, fails, last_at) VALUES (?,1,?) ON CONFLICT(key) DO UPDATE "
                      "SET fails = CASE WHEN ? - last_at > 900 THEN 1 ELSE fails + 1 END, last_at = ?",
                      (key, time.time(), time.time(), time.time()))
            flash("Грешно потребителско име или парола.", "error")
    return render_template("login.html", reg_open=reg_open)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


COMPANY_FORM = ("company_name", "company_eik", "company_vat_no", "company_mol", "company_city", "company_address",
                "company_phone", "company_email")


def _company_from_form(fm):
    vals = {k: fm.get(k, "").strip() for k in COMPANY_FORM}
    vals["vat_registered"] = "1" if fm.get("vat_registered") else "0"
    if vals["vat_registered"] == "0":
        vals["default_vat"] = "0"
    return vals


@app.route("/register", methods=["GET", "POST"])
def register():
    with con() as c:
        if not registration_open(c):
            flash("Регистрацията е изключена. Помолете администратора на фирмата да ви създаде потребител.", "error")
            return redirect(url_for("login"))
        first_user = c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        orphan = c.execute("SELECT c.id FROM companies c WHERE NOT EXISTS (SELECT 1 FROM memberships m WHERE m.company_id=c.id) "
                           "ORDER BY c.id LIMIT 1").fetchone() if first_user else None
        fm = request.form
        if request.method == "POST":
            username = fm.get("username", "").strip()
            pw, pw2 = fm.get("password", ""), fm.get("password2", "")
            comp = _company_from_form(fm)
            err = None
            if not re.fullmatch(r"[A-Za-z0-9_.@\-]{3,64}", username):
                err = "Потребителското име: 3–64 символа (латиница, цифри, . _ - @)."
            elif c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                err = "Това потребителско име е заето."
            elif not comp["company_name"]:
                err = "Въведете име на фирмата."
            else:
                err = _validate_password(pw, pw2)
            if err:
                flash(err, "error")
                return render_template("register.html", f=fm, first_user=first_user, orphan=orphan), 400
            uid = c.execute("INSERT INTO users(username, password_hash, full_name, email) VALUES (?,?,?,?)",
                            (username, generate_password_hash(pw), fm.get("full_name", "").strip(),
                             fm.get("email", "").strip())).lastrowid
            if orphan:  # поемане на данните от предишната (еднофирмена) версия
                cid = orphan["id"]
                db.set_settings(c, cid, {k: v for k, v in comp.items() if v})
            else:
                comp.setdefault("compiled_by", fm.get("full_name", "").strip())
                cid = db.create_company(c, comp)
            c.execute("INSERT INTO memberships VALUES (?,?,'owner')", (uid, cid))
            _login_user(c, c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone(), True)
            session["cid"] = cid
            flash("Добре дошли! Проверете настройките на фирмата (банка, номерация, email).", "ok")
            return redirect(url_for("settings"))
    return render_template("register.html", f={}, first_user=first_user, orphan=orphan)


@app.route("/account", methods=["GET", "POST"])
def account():
    with con() as c:
        if request.method == "POST":
            fm = request.form
            if fm.get("action") == "profile":
                c.execute("UPDATE users SET full_name=?, email=? WHERE id=?",
                          (fm.get("full_name", "").strip(), fm.get("email", "").strip(), g.user["id"]))
                flash("Профилът е обновен.", "ok")
            else:
                if not check_password_hash(g.user["password_hash"], fm.get("old_password", "")):
                    flash("Текущата парола е грешна.", "error")
                elif err := _validate_password(fm.get("password", ""), fm.get("password2", "")):
                    flash(err, "error")
                else:
                    h = generate_password_hash(fm["password"])
                    c.execute("UPDATE users SET password_hash=? WHERE id=?", (h, g.user["id"]))
                    session["pwv"] = h[-12:]
                    flash("Паролата е сменена. Другите сесии са прекратени.", "ok")
            return redirect(url_for("account"))
    return render_template("account.html")


@app.route("/company/new", methods=["GET", "POST"])
def company_new():
    if request.method == "POST":
        comp = _company_from_form(request.form)
        if not comp["company_name"]:
            flash("Въведете име на фирмата.", "error")
            return render_template("company_new.html", f=request.form), 400
        comp["compiled_by"] = g.user.get("full_name") or ""
        with con() as c:
            cid = db.create_company(c, comp)
            c.execute("INSERT INTO memberships VALUES (?,?,'owner')", (g.user["id"], cid))
        session["cid"] = cid
        flash(f"Фирма „{comp['company_name']}“ е създадена.", "ok")
        return redirect(url_for("settings"))
    return render_template("company_new.html", f={})


@app.post("/company/switch")
def company_switch():
    cid = int(request.form.get("cid", 0)) if str(request.form.get("cid", "")).isdigit() else 0
    if any(x["id"] == cid for x in g.companies):
        session["cid"] = cid
    return redirect(url_for("documents"))


# ---------- потребители на фирмата ----------
def _eligible_users(c):
    """Потребители от други фирми, в които текущият потребител е собственик/администратор,
    които още не са в текущата фирма."""
    return c.execute(
        "SELECT DISTINCT u.id, u.username, u.full_name FROM users u "
        "JOIN memberships m ON m.user_id = u.id "
        "JOIN memberships mine ON mine.company_id = m.company_id AND mine.user_id = ? AND mine.role IN ('owner','admin') "
        "WHERE u.id NOT IN (SELECT user_id FROM memberships WHERE company_id = ?) "
        "ORDER BY u.username", (g.user["id"], g.company_id)).fetchall()


@app.route("/users", methods=["GET", "POST"])
@admin_required
def users():
    with con() as c:
        if request.method == "POST" and request.form.get("action") == "add_existing":
            fm = request.form
            role = fm.get("role") if fm.get("role") in ("admin", "user") else "user"
            uid = int(fm.get("user_id") or 0)
            u = next((x for x in _eligible_users(c) if x["id"] == uid), None)
            if not u:
                flash("Този потребител не може да бъде добавен.", "error")
            else:
                c.execute("INSERT INTO memberships VALUES (?,?,?)", (uid, g.company_id, role))
                c.execute("UPDATE users SET is_active=1 WHERE id=?", (uid,))
                flash(f"„{u['username']}“ вече има достъп и до {g.company_name} ({ROLES[role]}).", "ok")
            return redirect(url_for("users"))
        if request.method == "POST":
            fm = request.form
            username = fm.get("username", "").strip()
            role = fm.get("role", "user")
            if role not in ("admin", "user"):
                role = "user"
            err = None
            existing = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            if not re.fullmatch(r"[A-Za-z0-9_.@\-]{3,64}", username):
                err = "Потребителското име: 3–64 символа (латиница, цифри, . _ - @)."
            elif existing:
                err = "Потребителското име е заето."
            else:
                err = _validate_password(fm.get("password", ""), fm.get("password2", ""))
            if err:
                flash(err, "error")
            else:
                uid = c.execute("INSERT INTO users(username, password_hash, full_name, email) VALUES (?,?,?,?)",
                                (username, generate_password_hash(fm["password"]), fm.get("full_name", "").strip(),
                                 fm.get("email", "").strip())).lastrowid
                c.execute("INSERT INTO memberships VALUES (?,?,?)", (uid, g.company_id, role))
                flash(f"Потребител „{username}“ е създаден. Предайте му паролата по сигурен канал.", "ok")
                return redirect(url_for("users"))
        rows = c.execute("SELECT u.*, m.role FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.company_id=? "
                         "ORDER BY CASE m.role WHEN 'owner' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END, u.username",
                         (g.company_id,)).fetchall()
        other = {r["user_id"]: r["names"] for r in c.execute(
            "SELECT m.user_id, group_concat(co.name, ', ') AS names FROM memberships m JOIN companies co ON co.id = m.company_id "
            "WHERE m.company_id != ? AND m.company_id IN (SELECT company_id FROM memberships WHERE user_id = ?) "
            "GROUP BY m.user_id", (g.company_id, g.user["id"]))}
        eligible = _eligible_users(c)
    return render_template("users.html", rows=rows, other=other, eligible=eligible,
                           f=request.form if request.method == "POST" else {})


def _can_reset_password(c, uid):
    """Паролата на друг потребител се сменя само ако текущият управлява ВСИЧКИ негови фирми
    (иначе администратор на една фирма би получил достъп до чужда фирма на същия потребител)."""
    if uid == g.user["id"]:
        return True
    mine = {r["company_id"]: r["role"] for r in c.execute("SELECT company_id, role FROM memberships WHERE user_id=?", (g.user["id"],))}
    for r in c.execute("SELECT company_id, role FROM memberships WHERE user_id=?", (uid,)):
        my = mine.get(r["company_id"])
        if my not in ("owner", "admin") or (r["role"] != "user" and my != "owner") or r["role"] == "owner":
            return False
    return True


@app.post("/users/<int:uid>")
@admin_required
def user_update(uid):
    fm = request.form
    with con() as c:
        m = c.execute("SELECT m.role, u.username FROM memberships m JOIN users u ON u.id=m.user_id "
                      "WHERE m.user_id=? AND m.company_id=?", (uid, g.company_id)).fetchone()
        if not m:
            abort(404)
        if m["role"] == "owner" and g.role != "owner":
            abort(403)
        action = fm.get("action")
        if action == "role" and m["role"] != "owner" and fm.get("role") in ("admin", "user"):
            c.execute("UPDATE memberships SET role=? WHERE user_id=? AND company_id=?", (fm["role"], uid, g.company_id))
            flash("Ролята е сменена.", "ok")
        elif action == "password":
            if not _can_reset_password(c, uid):
                flash(f"Не можете да смените паролата на {m['username']}: потребителят има достъп и до фирми, които не управлявате. "
                      "Той може да я смени сам от „Профил“.", "error")
            elif err := _validate_password(fm.get("password", ""), fm.get("password", "")):
                flash(err, "error")
            else:
                c.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(fm["password"]), uid))
                flash(f"Паролата на {m['username']} е сменена.", "ok")
        elif action == "remove" and m["role"] != "owner" and uid != g.user["id"]:
            c.execute("DELETE FROM memberships WHERE user_id=? AND company_id=?", (uid, g.company_id))
            if not c.execute("SELECT 1 FROM memberships WHERE user_id=?", (uid,)).fetchone():
                c.execute("UPDATE users SET is_active=0 WHERE id=?", (uid,))
            flash(f"{m['username']} е премахнат от фирмата.", "ok")
    return redirect(url_for("users"))


# =====================================================================
# Документи
# =====================================================================
def checked_partner(c, pid, eik):
    """Връща id на партньора само ако е на фирмата и ЕИК-ът му съвпада с въведения (или поне един от двата е празен
    и няма въведен друг ЕИК). Така смяна на клиента във формата не презаписва стария партньор и не праща документа на чужд email."""
    if not pid or not str(pid).isdigit():
        return None
    p = c.execute("SELECT id, eik FROM partners WHERE id=? AND company_id=?", (int(pid), g.company_id)).fetchone()
    if not p:
        return None
    old, new = (p["eik"] or "").strip(), (eik or "").strip()
    if old and old != new:
        return None
    if not old and new and c.execute("SELECT 1 FROM partners WHERE company_id=? AND eik=? AND id!=?", (g.company_id, new, p["id"])).fetchone():
        return None
    return p["id"]


def _filters():
    return {k: request.args.get(k, "") for k in ("type", "status", "q", "date_from", "date_to")}


def _doc_query(f, base="SELECT * FROM documents WHERE company_id = ?"):
    sql, args = base, [g.company_id]
    if f["type"]:
        sql += " AND doc_type = ?"; args.append(f["type"])
    if f["status"]:
        sql += " AND status = ?"; args.append(f["status"])
    if f["q"]:
        sql += " AND (number LIKE ? OR fold(p_name) LIKE ? OR p_eik LIKE ?)"; args += [f"%{f['q'].casefold()}%"] * 3
    if f["date_from"]:
        sql += " AND doc_date >= ?"; args.append(f["date_from"])
    if f["date_to"]:
        sql += " AND doc_date <= ?"; args.append(f["date_to"])
    return sql, args


@app.get("/")
def documents():
    f = _filters()
    sql, args = _doc_query(f)
    with con() as c:
        rows = c.execute(sql + " ORDER BY doc_date DESC, CAST(number AS INTEGER) DESC LIMIT 500", args).fetchall()
        all_rows = c.execute(sql.replace("SELECT *", "SELECT doc_type, status, currency, base, vat, total", 1), args).fetchall()
    sums = {}
    for r in all_rows:
        if r["doc_type"] == "proforma" or r["status"] == "cancelled":
            continue
        cs = sums.setdefault(r["currency"] or "EUR", {"base": Decimal(0), "vat": Decimal(0), "total": Decimal(0)})
        for k in cs:
            cs[k] += Decimal(r[k] or 0) * sign(r["doc_type"])
    if not sums:
        sums = {"EUR": {"base": Decimal(0), "vat": Decimal(0), "total": Decimal(0)}}
    return render_template("documents.html", rows=rows, f=f, sums=sums, query=request.query_string.decode(), total_count=len(all_rows))


def _empty_doc(c, doc_type):
    s = db.get_settings(c, g.company_id)
    today = date.today()
    days = int(db.dec(s.get("payment_terms_days"), "0"))
    return {
        "id": None, "doc_type": doc_type, "number": db.next_number(c, g.company_id, doc_type),
        "doc_date": today.isoformat(), "tax_date": today.isoformat(),
        "due_date": (today + timedelta(days=days)).isoformat() if days else "",
        "partner_id": None, "p_name": "", "p_eik": "", "p_vat_no": "", "p_mol": "", "p_city": "", "p_address": "", "p_email": "",
        "payment": PAYMENTS[0], "place": s.get("place", ""), "note": "",
        "vat_reason": "" if s.get("vat_registered") == "1" else s.get("default_vat_reason", ""),
        "ref_doc_id": None, "ref_number": "", "ref_date": "", "status": "unpaid",
        "compiled_by": s.get("compiled_by") or g.user.get("full_name", ""), "received_by": "", "currency": "EUR", "from_offer": "",
        "prices_with_vat": 1 if s.get("prices_with_vat") == "1" else 0,
    }


def _load(c, doc_id):
    d = c.execute("SELECT * FROM documents WHERE id = ? AND company_id = ?", (doc_id, g.company_id)).fetchone()
    if not d:
        abort(404)
    lines = [dict(r) for r in c.execute("SELECT * FROM lines WHERE document_id = ? ORDER BY pos", (doc_id,))]
    return dict(d), lines


def _form_ctx(c, doc, lines):
    s = db.get_settings(c, g.company_id)
    lv = stock.levels(c, g.company_id)
    if doc.get("id"):  # наличното при редакция включва количествата на самия документ
        for r in c.execute("SELECT item_id, qty FROM stock_moves WHERE document_id=?", (doc["id"],)):
            if r["item_id"] in lv:
                lv[r["item_id"]]["qty"] -= db.dec(r["qty"])
    stock_map = {iid: float(v["qty"]) for iid, v in lv.items()}
    for r in c.execute("SELECT id FROM items WHERE company_id=? AND stock_tracked=1", (g.company_id,)):
        stock_map.setdefault(r["id"], 0.0)
    return dict(doc=doc, lines=lines, stock_map=stock_map,
                partners=c.execute("SELECT * FROM partners WHERE company_id=? ORDER BY fold(name)", (g.company_id,)).fetchall(),
                items=c.execute("SELECT * FROM items WHERE company_id=? ORDER BY fold(name)", (g.company_id,)).fetchall(),
                invoices=c.execute("SELECT id, number, doc_date, p_name FROM documents WHERE company_id=? AND doc_type='invoice' "
                                   "ORDER BY id DESC LIMIT 300", (g.company_id,)).fetchall(),
                default_vat=s.get("default_vat", "20") if s.get("vat_registered") == "1" else "0")


@app.get("/doc/new")
def doc_new():
    doc_type = request.args.get("type", "invoice")
    if doc_type not in DOC_TYPES:
        abort(400)
    with con() as c:
        doc, lines = _empty_doc(c, doc_type), []
        src = request.args.get("from")
        if src:
            sdoc, lines = _load(c, int(src))
            for k in ("partner_id", "p_name", "p_eik", "p_vat_no", "p_mol", "p_city", "p_address", "p_email",
                      "payment", "place", "vat_reason", "note", "received_by", "prices_with_vat"):
                doc[k] = sdoc[k]
            if doc_type in ("credit", "debit"):
                doc.update(ref_doc_id=sdoc["id"], ref_number=sdoc["number"], ref_date=sdoc["doc_date"])
        oid = request.args.get("offer")
        if oid and not src:
            o = c.execute("SELECT * FROM offers WHERE id=? AND company_id=?", (oid, g.company_id)).fetchone()
            if o:
                doc.update(partner_id=o["partner_id"], **{k: o[k] or "" for k in ("p_name", "p_eik", "p_vat_no", "p_mol", "p_city", "p_address", "p_email")},
                           note=f"По оферта № {int(o['number']):04d}", prices_with_vat=0, from_offer=o["id"])
                gd = db.dec(o["discount"])
                for l in c.execute("SELECT * FROM offer_lines WHERE offer_id=? AND kind='item' AND COALESCE(optional,0)=0 ORDER BY pos", (o["id"],)):
                    d = Decimal(100) - (Decimal(100) - db.dec(l["discount"])) * (Decimal(100) - gd) / Decimal(100)
                    name = " ".join(x for x in (l["brand"], l["model"]) if x)
                    name = f"{name} – {l['name']}" if name and l["name"] and l["name"] != l["model"] else (name or l["name"])
                    lines.append({"name": name, "unit": l["unit"] or "бр.", "qty": l["qty"], "price": l["price"],
                                  "discount": str(d.quantize(Decimal("0.01")).normalize()), "vat_rate": l["vat_rate"]})
        pid = request.args.get("partner")
        if pid and not src and not oid:
            p = c.execute("SELECT * FROM partners WHERE id=? AND company_id=?", (pid, g.company_id)).fetchone()
            if p:
                doc.update(partner_id=p["id"], **{f"p_{k}": p[k] or "" for k in ("name", "eik", "vat_no", "mol", "city", "address", "email")})
        return render_template("doc_form.html", **_form_ctx(c, doc, lines))


@app.get("/doc/<int:doc_id>/edit")
def doc_edit(doc_id):
    with con() as c:
        doc, lines = _load(c, doc_id)
        return render_template("doc_form.html", **_form_ctx(c, doc, lines))


DOC_FIELDS = ("doc_date", "tax_date", "due_date", "p_name", "p_eik", "p_vat_no", "p_mol", "p_city", "p_address", "p_email",
              "payment", "place", "vat_reason", "note", "ref_number", "ref_date", "compiled_by", "received_by")


@app.post("/doc/save")
def doc_save():
    fm = request.form
    doc_id = int(fm["id"]) if fm.get("id") else None
    doc_type = fm.get("doc_type", "invoice")
    if doc_type not in DOC_TYPES:
        abort(400)
    raw = []
    items_in = fm.getlist("l_item") or [""] * len(fm.getlist("l_name"))
    for name, unit, qty, price, disc, vat, item in zip(fm.getlist("l_name"), fm.getlist("l_unit"), fm.getlist("l_qty"),
                                                       fm.getlist("l_price"), fm.getlist("l_disc"), fm.getlist("l_vat"), items_in):
        if name.strip():
            raw.append({"name": name.strip(), "unit": unit.strip(), "qty": qty, "price": price, "discount": disc,
                        "vat_rate": vat, "item_id": int(item) if item.isdigit() else None})
    with_vat = bool(fm.get("prices_with_vat"))
    lines, totals, base, vat, total = db.calc_lines(raw, with_vat)
    number = (fm.get("number") or "").strip()
    if number.isdigit():
        number = number.zfill(10)

    errors = []
    if not raw:
        errors.append("Добавете поне един ред.")
    if not fm.get("p_name", "").strip():
        errors.append("Липсва получател.")
    if not number.isdigit() or len(number) != 10:
        errors.append("Номерът трябва да е до 10 цифри.")
    for i, r in enumerate(raw, 1):
        for k, lbl in (("qty", "количество"), ("price", "цена"), ("discount", "отстъпка"), ("vat_rate", "ДДС")):
            if not db.is_num(r[k]):
                errors.append(f"Ред {i} („{r['name']}“): „{r[k]}“ не е валидно число ({lbl}).")
    if any(t["rate"] == 0 for t in totals) and not fm.get("vat_reason", "").strip() and doc_type != "proforma":
        errors.append("При 0% ДДС е нужно основание за неначисляване.")

    with con() as c:
        if doc_id:
            _load(c, doc_id)  # проверка за собственост
        if not errors and db.number_taken(c, g.company_id, doc_type, number, doc_id):
            errors.append(f"Номер {number} вече е използван в тази поредица.")
        if errors:
            for e in errors:
                flash(e, "error")
            doc = {k: fm.get(k, "") for k in _empty_doc(c, doc_type)}
            doc.update(id=doc_id, doc_type=doc_type, number=number, prices_with_vat=1 if with_vat else 0)
            return render_template("doc_form.html", **_form_ctx(c, doc, raw)), 400

        vals = {k: fm.get(k, "").strip() for k in DOC_FIELDS}
        partner_id = checked_partner(c, fm.get("partner_id"), vals["p_eik"])
        ref_doc_id = fm.get("ref_doc_id") or None
        if ref_doc_id and not c.execute("SELECT 1 FROM documents WHERE id=? AND company_id=?", (ref_doc_id, g.company_id)).fetchone():
            ref_doc_id = None
        vals.update(doc_type=doc_type, number=number, partner_id=partner_id, ref_doc_id=ref_doc_id,
                    base=str(base), vat=str(vat), total=str(total),
                    currency=fm.get("currency") if fm.get("currency") in ("EUR", "BGN") else "EUR",
                    prices_with_vat=1 if with_vat else 0)

        if fm.get("save_partner") and vals["p_name"]:
            pv = (vals["p_name"], vals["p_eik"], vals["p_vat_no"], vals["p_mol"], vals["p_city"], vals["p_address"], vals["p_email"])
            pset = "name=?, eik=?, vat_no=?, mol=?, city=?, address=?, email=COALESCE(NULLIF(?, ''), email)"
            if vals["partner_id"]:
                c.execute(f"UPDATE partners SET {pset} WHERE id=? AND company_id=?", (*pv, vals["partner_id"], g.company_id))
            else:
                ex = c.execute("SELECT id FROM partners WHERE company_id=? AND eik != '' AND eik = ?", (g.company_id, vals["p_eik"])).fetchone()
                if ex:
                    vals["partner_id"] = ex["id"]
                    c.execute(f"UPDATE partners SET {pset} WHERE id=?", (*pv, ex["id"]))
                else:
                    vals["partner_id"] = c.execute(
                        "INSERT INTO partners(company_id, name, eik, vat_no, mol, city, address, email) VALUES (?,?,?,?,?,?,?,?)",
                        (g.company_id, *pv)).lastrowid

        cols = list(vals)
        if doc_id:
            c.execute(f"UPDATE documents SET {', '.join(f'{k}=?' for k in cols)} WHERE id=? AND company_id=?",
                      [vals[k] for k in cols] + [doc_id, g.company_id])
            c.execute("DELETE FROM lines WHERE document_id=?", (doc_id,))
        else:
            vals.update(company_id=g.company_id, created_by=g.user["id"])
            cols = list(vals)
            doc_id = c.execute(f"INSERT INTO documents ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                               [vals[k] for k in cols]).lastrowid
        for ln in lines:
            ln["item_id"] = stock.match_item(c, g.company_id, ln.get("item_id"), ln["name"])
        short = stock.shortages(c, g.company_id, doc_id, lines) if doc_type == "invoice" else []
        for i, ln in enumerate(lines):
            c.execute("INSERT INTO lines(document_id, pos, name, unit, qty, price, discount, vat_rate, amount, item_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (doc_id, i, ln["name"], ln["unit"], str(ln["qty"]), str(ln["price_entered"]), str(ln["discount"]),
                       str(ln["vat_rate"]), str(ln["amount"]), ln["item_id"]))
        stock.sync_document(c, g.company_id, doc_id)
    if fm.get("from_offer", "").isdigit():
        with con() as c:
            c.execute("UPDATE offers SET doc_id=?, status=CASE WHEN status IN ('draft','sent') THEN 'accepted' ELSE status END "
                      "WHERE id=? AND company_id=?", (doc_id, int(fm["from_offer"]), g.company_id))
    flash(f"{DOC_TYPES[doc_type]} № {number} е записан(а).", "ok")
    if doc_type != "proforma":
        with con() as c:
            later = c.execute("SELECT number, doc_date FROM documents WHERE company_id=? AND doc_type!='proforma' AND status!='cancelled' "
                              "AND CAST(number AS INTEGER)<? AND doc_date>? ORDER BY doc_date DESC LIMIT 1",
                              (g.company_id, int(number), vals["doc_date"])).fetchone()
        if later:
            flash(f"Внимание: датата {d_bg(vals['doc_date'])} е по-ранна от тази на предходен документ № {later['number']} "
                  f"({d_bg(later['doc_date'])}). Проверете дали е вярна.", "error")
    for name, avail, need in short:
        flash(f"Внимание: „{name}“ — наличност {qty_fmt(avail)}, фактурирани {qty_fmt(need)}. Складът минава в минус.", "error")
    return redirect(url_for("doc_view", doc_id=doc_id))


def public_url(token):
    path = url_for("public_doc", token=token)
    return (PUBLIC_URL + path) if PUBLIC_URL else url_for("public_doc", token=token, _external=True)


def _ensure_token(c, doc):
    if not doc.get("public_token"):
        doc["public_token"] = secrets.token_urlsafe(18)
        c.execute("UPDATE documents SET public_token=? WHERE id=?", (doc["public_token"], doc["id"]))
    return doc["public_token"]


@app.get("/doc/<int:doc_id>")
def doc_view(doc_id):
    with con() as c:
        doc, lines = _load(c, doc_id)
        related = c.execute("SELECT id, doc_type, number, doc_date, total FROM documents WHERE ref_doc_id=? AND company_id=?",
                            (doc_id, g.company_id)).fetchall()
        mails = c.execute("SELECT * FROM email_log WHERE document_id=? AND company_id=? ORDER BY id DESC LIMIT 20",
                          (doc_id, g.company_id)).fetchall()
        smtp_ok = mailer.smtp_ready(db.get_settings(c, g.company_id))
    lines, totals, base, vat, total = db.calc_lines(lines, bool(doc.get("prices_with_vat")))
    return render_template("doc_view.html", doc=doc, lines=lines, totals=totals, base=base, vat=vat, total=total,
                           words=amount_in_words(total, doc.get("currency") or "EUR"), related=related, mails=mails, smtp_ok=smtp_ok,
                           share_url=public_url(doc["public_token"]) if doc.get("public_token") else None)


def _pdf_bytes(c, doc, lines, company_id, copy=False):
    s = db.get_settings(c, company_id)
    return render_pdf(doc, lines, s, ("ОРИГИНАЛ", "КОПИЕ") if copy else ("ОРИГИНАЛ",))


def _pdf_name(doc):
    return f"{DOC_TYPES[doc['doc_type']]}_{doc['number']}.pdf".replace(" ", "_")


@app.get("/doc/<int:doc_id>/pdf")
def doc_pdf(doc_id):
    with con() as c:
        doc, lines = _load(c, doc_id)
        data = _pdf_bytes(c, doc, lines, g.company_id, bool(request.args.get("copy")))
    return send_file(io.BytesIO(data), mimetype="application/pdf", download_name=_pdf_name(doc),
                     as_attachment=bool(request.args.get("download")))


@app.post("/doc/<int:doc_id>/status")
def doc_status(doc_id):
    st = request.form.get("status")
    if st in STATUSES:
        with con() as c:
            _load(c, doc_id)
            c.execute("UPDATE documents SET status=? WHERE id=? AND company_id=?", (st, doc_id, g.company_id))
            stock.sync_document(c, g.company_id, doc_id)
        flash(f"Статус: {STATUSES[st]}", "ok")
    return redirect(url_for("doc_view", doc_id=doc_id))


@app.post("/doc/<int:doc_id>/delete")
@admin_required
def doc_delete(doc_id):
    with con() as c:
        doc, _ = _load(c, doc_id)
        c.execute("DELETE FROM documents WHERE id=? AND company_id=?", (doc_id, g.company_id))
    flash(f"{DOC_TYPES[doc['doc_type']]} № {doc['number']} е изтрит(а).", "ok")
    return redirect(url_for("documents"))


@app.post("/doc/<int:doc_id>/share")
def doc_share(doc_id):
    with con() as c:
        doc, _ = _load(c, doc_id)
        if request.form.get("action") == "revoke":
            c.execute("UPDATE documents SET public_token=NULL, viewed_at=NULL, view_count=0 WHERE id=?", (doc_id,))
            flash("Публичният линк е спрян. Старият адрес вече не работи.", "ok")
        else:
            _ensure_token(c, doc)
            flash("Публичният линк е създаден.", "ok")
    return redirect(url_for("doc_view", doc_id=doc_id))


EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def _emails(s):
    out = [e.strip() for e in re.split(r"[,;\s]+", s or "") if e.strip()]
    bad = [e for e in out if not EMAIL_RE.match(e)]
    return out, bad


def _mail_values(doc, s, link):
    return {"вид": DOC_TYPES_LC[doc["doc_type"]], "Вид": DOC_TYPES[doc["doc_type"]], "номер": doc["number"],
            "дата": d_bg(doc["doc_date"]), "сума": money(doc["total"] or 0), "валута": doc.get("currency") or "EUR", "падеж": d_bg(doc["due_date"]) or "—",
            "фирма": s.get("company_name", ""), "клиент": doc["p_name"], "линк": link or "", "iban": s.get("iban", "")}


@app.route("/doc/<int:doc_id>/send", methods=["GET", "POST"])
def doc_send(doc_id):
    with con() as c:
        doc, lines = _load(c, doc_id)
        s = db.get_settings(c, g.company_id)
        if not mailer.smtp_ready(s):
            flash("Първо настройте SMTP в Настройки → Email.", "error")
            return redirect(url_for("settings") + "#email" if g.role in ("owner", "admin") else url_for("doc_view", doc_id=doc_id))
        if request.method == "GET":
            to = doc.get("p_email") or ""
            if not to and doc["partner_id"]:
                p = c.execute("SELECT email FROM partners WHERE id=? AND company_id=?", (doc["partner_id"], g.company_id)).fetchone()
                to = p["email"] if p and p["email"] else ""
            link = public_url(doc["public_token"]) if doc.get("public_token") else "{линк}"
            vals = _mail_values(doc, s, link)
            f = {"to": to, "cc": "", "subject": mailer.fill(s["email_subject"], vals),
                 "body": mailer.fill(s["email_body"], vals), "attach": "1", "save_email": "1"}
            return render_template("doc_send.html", doc=doc, f=f)

        fm = request.form
        to, bad_to = _emails(fm.get("to"))
        cc, bad_cc = _emails(fm.get("cc"))
        if not to or bad_to or bad_cc:
            flash("Невалиден email адрес: " + ", ".join(bad_to + bad_cc) if bad_to or bad_cc else "Въведете получател.", "error")
            return render_template("doc_send.html", doc=doc, f=fm), 400
        body, subject = fm.get("body", ""), fm.get("subject", "").strip() or f"{DOC_TYPES[doc['doc_type']]} {doc['number']}"
        if "{линк}" in body or "{линк}" in subject:
            link = public_url(_ensure_token(c, doc))
            body, subject = body.replace("{линк}", link), subject.replace("{линк}", link)
        attachments = []
        if fm.get("attach"):
            attachments.append((_pdf_name(doc), _pdf_bytes(c, doc, lines, g.company_id), "application", "pdf"))
        try:
            mailer.send(s, to, subject, body, cc=cc, attachments=attachments,
                        reply_to=s.get("company_email") or None)
            status, err = "sent", None
        except Exception as e:
            status, err = "error", f"{type(e).__name__}: {e}"
        c.execute("INSERT INTO email_log(company_id, document_id, user_id, recipients, subject, status, error) VALUES (?,?,?,?,?,?,?)",
                  (g.company_id, doc_id, g.user["id"], ", ".join(to + cc), subject, status, err))
        if status == "sent":
            c.execute("UPDATE documents SET sent_at=CURRENT_TIMESTAMP WHERE id=?", (doc_id,))
            if fm.get("save_email") and doc["partner_id"]:
                c.execute("UPDATE partners SET email=? WHERE id=? AND company_id=? AND COALESCE(email,'')=''",
                          (to[0], doc["partner_id"], g.company_id))
            if not doc.get("p_email"):
                c.execute("UPDATE documents SET p_email=? WHERE id=?", (to[0], doc_id))
            flash(f"Изпратено до {', '.join(to + cc)}.", "ok")
            return redirect(url_for("doc_view", doc_id=doc_id))
        flash(f"Грешка при изпращане: {err}", "error")
        return render_template("doc_send.html", doc=doc, f=fm), 502


# ---------- публичен достъп до документ ----------
def _public_load(token):
    if not token or len(token) < 16:
        abort(404)
    with con() as c:
        d = c.execute("SELECT * FROM documents WHERE public_token=?", (token,)).fetchone()
        if not d:
            abort(404)
        lines = [dict(r) for r in c.execute("SELECT * FROM lines WHERE document_id=? ORDER BY pos", (d["id"],))]
        s = db.get_settings(c, d["company_id"])
    return dict(d), lines, s


@app.get("/i/<token>")
def public_doc(token):
    doc, lines, s = _public_load(token)
    if not g.user or g.company_id != doc["company_id"]:  # броим само външните прегледи
        with con() as c:
            c.execute("UPDATE documents SET view_count=COALESCE(view_count,0)+1, viewed_at=COALESCE(viewed_at, CURRENT_TIMESTAMP) WHERE id=?", (doc["id"],))
    lines, totals, base, vat, total = db.calc_lines(lines, bool(doc.get("prices_with_vat")))
    resp = app.make_response(render_template("public_doc.html", doc=doc, lines=lines, s=s, totals=totals, base=base,
                                             vat=vat, total=total, words=amount_in_words(total, doc.get("currency") or "EUR"), token=token))
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/i/<token>/logo.png")
def public_logo(token):
    _, _, s = _public_load(token)
    p = pdf_logo_path(s)
    if not p:
        abort(404)
    return send_file(p, mimetype="image/png", max_age=3600)


@app.get("/i/<token>/pdf")
def public_pdf(token):
    doc, lines, s = _public_load(token)
    data = render_pdf(doc, lines, s, ("ОРИГИНАЛ",))
    resp = send_file(io.BytesIO(data), mimetype="application/pdf", download_name=_pdf_name(doc),
                     as_attachment=bool(request.args.get("download")))
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


# =====================================================================
# Партньори, стоки
# =====================================================================
P_FIELDS = ("name", "eik", "vat_no", "mol", "city", "address", "email", "phone", "note")


@app.get("/partners")
def partners():
    q = request.args.get("q", "")
    with con() as c:
        rows = c.execute("SELECT p.*, (SELECT COUNT(*) FROM documents d WHERE d.partner_id=p.id AND d.company_id=p.company_id) AS docs "
                         "FROM partners p WHERE company_id=? AND (fold(name) LIKE ? OR eik LIKE ?) ORDER BY fold(name)",
                         (g.company_id, f"%{q.casefold()}%", f"%{q}%")).fetchall()
    return render_template("partners.html", rows=rows, q=q)


@app.route("/partners/<pid>", methods=["GET", "POST"])
def partner_edit(pid):
    with con() as c:
        if request.method == "POST":
            vals = [request.form.get(k, "").strip() for k in P_FIELDS]
            dup = c.execute("SELECT id, name FROM partners WHERE company_id=? AND eik=? AND id!=?",
                            (g.company_id, vals[1], pid if pid != "new" else 0)).fetchone() if vals[1] else None
            if vals[0] and vals[1].isdigit() and len(vals[1]) in (9, 13) and not db.eik_valid(vals[1]) and not dup:
                flash(f"Внимание: ЕИК {vals[1]} не минава контролната проверка — вероятно има сгрешена цифра.", "error")
            if not vals[0]:
                flash("Името е задължително.", "error")
            elif dup:
                flash(f"Вече има партньор с ЕИК {vals[1]}: „{dup['name']}“. Редактирайте него, вместо да създавате втори.", "error")
            elif pid == "new":
                c.execute(f"INSERT INTO partners (company_id, {', '.join(P_FIELDS)}) VALUES (?, {', '.join('?' * len(P_FIELDS))})",
                          [g.company_id] + vals)
                flash("Партньорът е добавен.", "ok")
                return redirect(url_for("partners"))
            else:
                c.execute(f"UPDATE partners SET {', '.join(f'{k}=?' for k in P_FIELDS)} WHERE id=? AND company_id=?",
                          vals + [pid, g.company_id])
                flash("Партньорът е обновен.", "ok")
                return redirect(url_for("partners"))
        p = dict(zip(P_FIELDS, vals)) if request.method == "POST" else dict.fromkeys(P_FIELDS, "") if pid == "new" else \
            c.execute("SELECT * FROM partners WHERE id=? AND company_id=?", (pid, g.company_id)).fetchone()
        if p is None:
            abort(404)
    return render_template("partner_form.html", p=p, pid=pid)


@app.post("/partners/<int:pid>/delete")
def partner_delete(pid):
    with con() as c:
        c.execute("DELETE FROM partners WHERE id=? AND company_id=?", (pid, g.company_id))
    flash("Партньорът е изтрит (издадените документи пазят данните си).", "ok")
    return redirect(url_for("partners"))


I_FIELDS = ("code", "name", "unit", "price", "vat_rate", "stock_tracked", "min_qty")


@app.get("/items")
def items():
    q = request.args.get("q", "")
    with con() as c:
        rows = c.execute("SELECT * FROM items WHERE company_id=? AND (fold(name) LIKE ? OR fold(code) LIKE ?) ORDER BY fold(name)",
                         (g.company_id, f"%{q.casefold()}%", f"%{q.casefold()}%")).fetchall()
        lv = stock.levels(c, g.company_id)
    return render_template("items.html", rows=rows, q=q, lv=lv)


@app.route("/items/<iid>", methods=["GET", "POST"])
def item_edit(iid):
    with con() as c:
        if request.method == "POST":
            vals = [request.form.get(k, "").strip() for k in I_FIELDS]
            vals[3] = str(db.dec(vals[3]))
            vals[4] = str(db.dec(vals[4], "20"))
            vals[5] = 1 if request.form.get("stock_tracked") else 0
            vals[6] = str(db.dec(vals[6])) if vals[6] else ""
            bad = [request.form.get(k) for k in ("price", "vat_rate", "min_qty") if not db.is_num(request.form.get(k, ""))]
            if bad:
                flash(f"„{bad[0]}“ не е валидно число.", "error")
            elif not vals[1]:
                flash("Наименованието е задължително.", "error")
            else:
                if iid == "new":
                    c.execute("INSERT INTO items (company_id, code, name, unit, price, vat_rate, stock_tracked, min_qty) VALUES (?,?,?,?,?,?,?,?)", [g.company_id] + vals)
                else:
                    c.execute(f"UPDATE items SET {', '.join(f'{k}=?' for k in I_FIELDS)} WHERE id=? AND company_id=?",
                              vals + [iid, g.company_id])
                flash("Записано.", "ok")
                return redirect(url_for("items"))
        it = {"code": "", "name": "", "unit": "бр.", "price": "0", "stock_tracked": 0, "min_qty": "",
              "vat_rate": db.get_settings(c, g.company_id).get("default_vat", "20")} \
            if iid == "new" else c.execute("SELECT * FROM items WHERE id=? AND company_id=?", (iid, g.company_id)).fetchone()
        if it is None:
            abort(404)
    return render_template("item_form.html", it=it, iid=iid)


@app.post("/items/<int:iid>/delete")
def item_delete(iid):
    with con() as c:
        if c.execute("SELECT 1 FROM stock_moves WHERE item_id=? AND company_id=? LIMIT 1", (iid, g.company_id)).fetchone():
            flash("Артикулът има складови движения (доставки, продажби, ревизии) и не може да бъде изтрит — "
                  "изтриването би променило наличностите и историята. Махнете отметката „следи се в склада“ или го преименувайте.", "error")
            return redirect(url_for("items"))
        c.execute("DELETE FROM items WHERE id=? AND company_id=?", (iid, g.company_id))
    flash("Изтрито.", "ok")
    return redirect(url_for("items"))


# =====================================================================
# Склад
# =====================================================================
MOVE_KINDS = {"delivery": "Доставка", "sale": "Продажба", "return": "Връщане", "adjust": "Ревизия"}
app.jinja_env.globals.update(MOVE_KINDS=MOVE_KINDS)


@app.get("/stock")
def stock_list():
    q = request.args.get("q", "")
    with con() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM items WHERE company_id=? AND stock_tracked=1 AND (fold(name) LIKE ? OR fold(code) LIKE ?) ORDER BY fold(name)",
            (g.company_id, f"%{q.casefold()}%", f"%{q.casefold()}%"))]
        lv = stock.levels(c, g.company_id)
        untracked = c.execute("SELECT COUNT(*) FROM items WHERE company_id=? AND stock_tracked=0", (g.company_id,)).fetchone()[0]
        start = db.get_settings(c, g.company_id).get("stock_start")
    total = Decimal(0)
    for r in rows:
        r.update(lv.get(r["id"], {"qty": Decimal(0), "avg_cost": Decimal(0), "value": Decimal(0)}))
        r["low"] = bool(r.get("min_qty")) and r["qty"] < db.dec(r["min_qty"])
        total += r["value"]
    return render_template("stock.html", rows=rows, q=q, total=total, untracked=untracked, start=start)


@app.get("/stock.csv")
def stock_csv():
    with con() as c:
        rows = c.execute("SELECT * FROM items WHERE company_id=? AND stock_tracked=1 ORDER BY fold(name)", (g.company_id,)).fetchall()
        lv = stock.levels(c, g.company_id)
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Код", "Артикул", "Мярка", "Наличност", "Средна доставна цена", "Стойност", "Продажна цена"])
    for r in rows:
        l = lv.get(r["id"], {"qty": Decimal(0), "avg_cost": Decimal(0), "value": Decimal(0)})
        w.writerow([r["code"], r["name"], r["unit"], *(str(x).replace(".", ",") for x in (l["qty"], l["avg_cost"], l["value"], r["price"]))])
    return Response("﻿" + out.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename=nalichnosti_{date.today().isoformat()}.csv"})


@app.get("/stock/item/<int:iid>")
def stock_item(iid):
    with con() as c:
        it = c.execute("SELECT * FROM items WHERE id=? AND company_id=?", (iid, g.company_id)).fetchone()
        if not it:
            abort(404)
        moves = [dict(r) for r in c.execute(
            "SELECT m.*, d.doc_type, d.number AS doc_number, d.p_name, v.doc_number AS dlv_number, v.supplier_name "
            "FROM stock_moves m LEFT JOIN documents d ON d.id = m.document_id LEFT JOIN deliveries v ON v.id = m.delivery_id "
            "WHERE m.company_id=? AND m.item_id=? ORDER BY m.move_date, m.id", (g.company_id, iid))]
        lv = stock.level(c, g.company_id, iid)
    run = Decimal(0)
    for m in moves:
        run += db.dec(m["qty"])
        m["balance"] = run
    return render_template("stock_item.html", it=it, moves=list(reversed(moves)), lv=lv)


@app.get("/stock/deliveries")
def deliveries():
    with con() as c:
        rows = c.execute("SELECT v.*, (SELECT COUNT(*) FROM stock_moves m WHERE m.delivery_id=v.id) AS n FROM deliveries v "
                         "WHERE company_id=? ORDER BY doc_date DESC, id DESC LIMIT 500", (g.company_id,)).fetchall()
    return render_template("deliveries.html", rows=rows)


@app.route("/stock/delivery/new", methods=["GET", "POST"])
def delivery_new():
    with con() as c:
        items_all = c.execute("SELECT * FROM items WHERE company_id=? ORDER BY fold(name)", (g.company_id,)).fetchall()
        partners = c.execute("SELECT * FROM partners WHERE company_id=? ORDER BY fold(name)", (g.company_id,)).fetchall()
        if request.method == "GET":
            return render_template("delivery_form.html", f={"doc_date": date.today().isoformat()}, lines=[],
                                   items=items_all, partners=partners)
        fm = request.form
        raw = []
        for name, unit, qty, cost, iid in zip(fm.getlist("l_name"), fm.getlist("l_unit"), fm.getlist("l_qty"),
                                              fm.getlist("l_cost"), fm.getlist("l_item")):
            if name.strip() and db.dec(qty) > 0:
                raw.append({"name": name.strip(), "unit": unit.strip() or "бр.", "qty": db.dec(qty), "cost": db.dec(cost),
                            "item_id": int(iid) if iid.isdigit() else None})
        supplier = fm.get("supplier_name", "").strip()
        if not raw or not supplier or not fm.get("doc_date"):
            flash("Попълнете доставчик, дата и поне един ред с количество.", "error")
            return render_template("delivery_form.html", f=fm, lines=raw, items=items_all, partners=partners), 400
        sid = fm.get("supplier_id") or None
        if sid and not c.execute("SELECT 1 FROM partners WHERE id=? AND company_id=?", (sid, g.company_id)).fetchone():
            sid = None
        eik = fm.get("supplier_eik", "").strip()
        if not sid and fm.get("save_partner"):
            ex = c.execute("SELECT id FROM partners WHERE company_id=? AND eik != '' AND eik=?", (g.company_id, eik)).fetchone() if eik else None
            sid = ex["id"] if ex else c.execute("INSERT INTO partners(company_id, name, eik, vat_no, city, address, mol) VALUES (?,?,?,?,?,?,?)",
                                                (g.company_id, supplier, eik, fm.get("supplier_vat", ""), fm.get("supplier_city", ""),
                                                 fm.get("supplier_address", ""), fm.get("supplier_mol", ""))).lastrowid
        total = sum((l["qty"] * l["cost"] for l in raw), Decimal(0))
        did = c.execute("INSERT INTO deliveries(company_id, doc_number, doc_date, supplier_id, supplier_name, supplier_eik, note, total, created_by) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (g.company_id, fm.get("doc_number", "").strip(), fm["doc_date"], sid, supplier, eik,
                                                       fm.get("note", "").strip(), str(db.r2(total)), g.user["id"])).lastrowid
        s = db.get_settings(c, g.company_id)
        created = 0
        for l in raw:
            iid = stock.match_item(c, g.company_id, l["item_id"], l["name"])
            if iid:
                c.execute("UPDATE items SET stock_tracked=1 WHERE id=?", (iid,))
            else:
                iid = c.execute("INSERT INTO items(company_id, name, unit, price, vat_rate, stock_tracked) VALUES (?,?,?,?,?,1)",
                                (g.company_id, l["name"], l["unit"], "0",
                                 s.get("default_vat", "20") if s.get("vat_registered") == "1" else "0")).lastrowid
                created += 1
            c.execute("INSERT INTO stock_moves(company_id, item_id, move_date, qty, unit_cost, kind, delivery_id, created_by) "
                      "VALUES (?,?,?,?,?,'delivery',?,?)", (g.company_id, iid, fm["doc_date"], str(l["qty"]), str(l["cost"]), did, g.user["id"]))
        stock.ensure_start(c, g.company_id, fm["doc_date"])
    flash("Доставката е записана." + (f" Създадени нови артикули: {created} — задайте им продажна цена." if created else ""), "ok")
    return redirect(url_for("delivery_view", did=did))


@app.get("/stock/delivery/<int:did>")
def delivery_view(did):
    with con() as c:
        d = c.execute("SELECT * FROM deliveries WHERE id=? AND company_id=?", (did, g.company_id)).fetchone()
        if not d:
            abort(404)
        lines = c.execute("SELECT m.*, i.name, i.unit, i.code FROM stock_moves m JOIN items i ON i.id=m.item_id "
                          "WHERE m.delivery_id=? AND m.company_id=? ORDER BY m.id", (did, g.company_id)).fetchall()
    return render_template("delivery_view.html", d=d, lines=lines)


@app.post("/stock/delivery/<int:did>/delete")
@admin_required
def delivery_delete(did):
    with con() as c:
        c.execute("DELETE FROM deliveries WHERE id=? AND company_id=?", (did, g.company_id))
    flash("Доставката е изтрита и наличностите са коригирани.", "ok")
    return redirect(url_for("deliveries"))


@app.route("/stock/revision", methods=["GET", "POST"])
def stock_revision():
    with con() as c:
        if request.method == "POST":
            fm = request.form
            if fm.get("action") == "add_item":
                iid = fm.get("item_id")
                c.execute("UPDATE items SET stock_tracked=1 WHERE id=? AND company_id=?", (iid, g.company_id))
                return redirect(url_for("stock_revision"))
            when = fm.get("rev_date") or date.today().isoformat()
            note = fm.get("note", "").strip() or "Ревизия"
            lv = stock.levels(c, g.company_id)
            n = 0
            for r in c.execute("SELECT id FROM items WHERE company_id=? AND stock_tracked=1", (g.company_id,)).fetchall():
                raw = fm.get(f"cnt_{r['id']}", "").strip()
                if raw == "":
                    continue
                cur = lv.get(r["id"], {"qty": Decimal(0), "avg_cost": Decimal(0)})
                diff = db.dec(raw) - cur["qty"]
                if not diff:
                    continue
                cost = db.dec(fm.get(f"cost_{r['id']}")) or cur["avg_cost"]
                c.execute("INSERT INTO stock_moves(company_id, item_id, move_date, qty, unit_cost, kind, note, created_by) "
                          "VALUES (?,?,?,?,?,'adjust',?,?)", (g.company_id, r["id"], when, str(diff), str(cost), note, g.user["id"]))
                n += 1
            stock.ensure_start(c, g.company_id, when)
            flash(f"Ревизията е записана: {n} корекции." if n else "Няма разлики спрямо наличностите.", "ok")
            return redirect(url_for("stock_list"))
        rows = [dict(r) for r in c.execute("SELECT * FROM items WHERE company_id=? AND stock_tracked=1 ORDER BY fold(name)", (g.company_id,))]
        lv = stock.levels(c, g.company_id)
        for r in rows:
            r.update(lv.get(r["id"], {"qty": Decimal(0), "avg_cost": Decimal(0), "value": Decimal(0)}))
        others = c.execute("SELECT id, name, code FROM items WHERE company_id=? AND stock_tracked=0 ORDER BY fold(name)", (g.company_id,)).fetchall()
    return render_template("revision.html", rows=rows, others=others, today=date.today().isoformat())


@app.post("/items/track")
def items_track():
    ids = [int(x) for x in request.form.getlist("ids") if x.isdigit()]
    val = 1 if request.form.get("track") == "1" else 0
    if ids:
        with con() as c:
            c.executemany("UPDATE items SET stock_tracked=? WHERE id=? AND company_id=?", [(val, i, g.company_id) for i in ids])
        flash(f"{len(ids)} артикула {'се следят в склада' if val else 'вече не се следят в склада'}.", "ok")
    return redirect(url_for("items", q=request.form.get("q", "")))


# =====================================================================
# Разходи (входящи фактури)
# =====================================================================
EXP_KINDS = {"invoice": "Фактура", "credit": "Кредитно известие", "debit": "Дебитно известие", "receipt": "Касов бон", "other": "Друг"}
EXP_FIELDS = ("doc_kind", "number", "doc_date", "due_date", "supplier_name", "supplier_eik", "supplier_vat", "base", "vat", "total",
              "currency", "category", "payment", "status", "note")
UPLOAD_EXT = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
app.jinja_env.globals.update(EXP_KINDS=EXP_KINDS)


def _exp_dir():
    d = os.path.join(db.DATA_DIR, "expenses", str(g.company_id))
    os.makedirs(d, exist_ok=True)
    return d


def _save_expense_files(c, exp_id, files):
    """Записва качените файлове; връща (брой, пътя на първия, mime на първия, грешки)."""
    saved, first, errors = 0, (None, None), []
    for f in files:
        if not f or not f.filename:
            continue
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in UPLOAD_EXT:
            errors.append(f"{f.filename}: неподдържан формат (PDF, JPG, PNG, WEBP)")
            continue
        name = uuid.uuid4().hex + ext
        full = os.path.join(_exp_dir(), name)
        f.save(full)
        size = os.path.getsize(full)
        if size > 25 * 1024 * 1024:
            os.remove(full)
            errors.append(f"{f.filename}: над 25 MB")
            continue
        if ext != ".pdf":
            try:
                from PIL import Image as PILImage
                with PILImage.open(full) as im:
                    im.verify()
            except Exception:
                os.remove(full)
                errors.append(f"{f.filename}: не е валидно изображение")
                continue
        if ext == ".pdf" and shutil.which("pdftoppm"):  # картинка на 1-ва страница за преглед (и на телефон)
            try:
                subprocess.run(["pdftoppm", "-r", "110", "-f", "1", "-l", "1", "-png", "-singlefile", full, full + ".preview"],
                               capture_output=True, timeout=60)
            except Exception:
                pass
        rel = os.path.join("expenses", str(g.company_id), name)
        c.execute("INSERT INTO expense_files(expense_id, company_id, path, filename, mime, size) VALUES (?,?,?,?,?,?)",
                  (exp_id, g.company_id, rel, os.path.basename(f.filename)[:120], UPLOAD_EXT[ext], size))
        if not first[0]:
            first = (full, UPLOAD_EXT[ext])
        saved += 1
    return saved, first[0], first[1], errors


def _exp_load(c, exp_id):
    e = c.execute("SELECT * FROM expenses WHERE id=? AND company_id=?", (exp_id, g.company_id)).fetchone()
    if not e:
        abort(404)
    files = [dict(f, has_preview=os.path.exists(os.path.join(db.DATA_DIR, f["path"]) + ".preview.png"))
             for f in c.execute("SELECT * FROM expense_files WHERE expense_id=? ORDER BY id", (exp_id,))]
    e = dict(e)
    e["lines"] = [dict(r) for r in c.execute("SELECT * FROM expense_lines WHERE expense_id=? ORDER BY pos", (exp_id,))]
    return e, files


def _exp_filters():
    return {k: request.args.get(k, "") for k in ("q", "status", "category", "date_from", "date_to", "review")}


def _exp_query(f):
    sql, args = "SELECT e.*, (SELECT COUNT(*) FROM expense_files x WHERE x.expense_id=e.id) AS nfiles FROM expenses e WHERE company_id=?", [g.company_id]
    if f["q"]:
        sql += " AND (fold(supplier_name) LIKE ? OR number LIKE ? OR supplier_eik LIKE ? OR fold(note) LIKE ?)"
        args += [f"%{f['q'].casefold()}%", f"%{f['q']}%", f"%{f['q']}%", f"%{f['q'].casefold()}%"]
    for k, col in (("status", "status"), ("category", "category")):
        if f[k]:
            sql += f" AND {col}=?"; args.append(f[k])
    if f["date_from"]:
        sql += " AND doc_date>=?"; args.append(f["date_from"])
    if f["date_to"]:
        sql += " AND doc_date<=?"; args.append(f["date_to"])
    if f["review"]:
        sql += " AND needs_review=1"
    return sql + " ORDER BY doc_date DESC, id DESC", args


@app.get("/expenses")
def expenses():
    f = _exp_filters()
    sql, args = _exp_query(f)
    with con() as c:
        rows = c.execute(sql + " LIMIT 1000", args).fetchall()
        all_rows = c.execute(sql, args).fetchall() if len(rows) == 1000 else rows
        cats = [r[0] for r in c.execute("SELECT DISTINCT category FROM expenses WHERE company_id=? AND COALESCE(category,'')!='' ORDER BY 1", (g.company_id,))]
        review = c.execute("SELECT COUNT(*) FROM expenses WHERE company_id=? AND needs_review=1", (g.company_id,)).fetchone()[0]
    sums = {}
    for r in all_rows:
        sgn = Decimal(-1) if r["doc_kind"] == "credit" else Decimal(1)
        cs = sums.setdefault(r["currency"] or "EUR", {"base": Decimal(0), "vat": Decimal(0), "total": Decimal(0)})
        for k in cs:
            cs[k] += db.dec(r[k]) * sgn
    return render_template("expenses.html", rows=rows, f=f, sums=sums, cats=cats, review=review, total_count=len(all_rows),
                           query=request.query_string.decode(), ocr_ok=ocr.available())


@app.route("/expenses/new", methods=["GET", "POST"])
def expense_new():
    if request.method == "GET":
        if request.args.get("manual"):
            with con() as c:
                return render_template("expense_form.html", **_exp_ctx(c, {"doc_kind": "invoice", "doc_date": date.today().isoformat(),
                                                                         "currency": "EUR", "status": "unpaid"}, []))
        return render_template("expense_upload.html", ocr_ok=ocr.available())
    files = request.files.getlist("files")
    with con() as c:
        s = db.get_settings(c, g.company_id)
        exp_id = c.execute("INSERT INTO expenses(company_id, doc_date, currency, status, needs_review, created_by) VALUES (?,?,?,?,1,?)",
                           (g.company_id, date.today().isoformat(), "EUR", "unpaid", g.user["id"])).lastrowid
        n, first, mime, errors = _save_expense_files(c, exp_id, files)
        for e in errors:
            flash(e, "error")
        if not n:
            c.execute("DELETE FROM expenses WHERE id=?", (exp_id,))
            flash("Не е качен файл. Изберете снимка или PDF, или въведете ръчно.", "error")
            return redirect(url_for("expense_new"))
        found = []
        if request.form.get("ocr") and first:
            text = ocr.extract_text(first, mime)
            p = ocr.parse(text, s.get("company_eik", ""), s.get("company_name", ""))
            found = p.get("found", [])
            vals = {k: p[k] for k in ("doc_kind", "number", "doc_date", "due_date", "supplier_eik", "supplier_vat", "supplier_name",
                                      "base", "vat", "total", "currency") if p.get(k)}
            if vals.get("supplier_eik"):
                partner = c.execute("SELECT * FROM partners WHERE company_id=? AND eik=?", (g.company_id, vals["supplier_eik"])).fetchone()
                if partner:
                    vals.update(supplier_name=partner["name"], supplier_vat=partner["vat_no"] or vals.get("supplier_vat", ""))
                    c.execute("UPDATE expenses SET supplier_id=? WHERE id=?", (partner["id"], exp_id))
                elif request.form.get("lookup"):
                    lk = eik_lookup.lookup(vals["supplier_eik"])
                    if lk.get("ok"):
                        vals["supplier_name"] = lk["name"]
                        vals["supplier_vat"] = lk.get("vat_no") or vals.get("supplier_vat", "")
            vals["ocr_text"] = text[:20000]
            rows = ocr.parse_lines(text, p.get("base"))
            default_rate = s.get("default_vat", "20") if s.get("vat_registered") == "1" else "0"
            for i, r in enumerate(rows):
                c.execute("INSERT INTO expense_lines(expense_id, pos, name, unit, qty, price, discount, vat_rate, amount, item_id) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?)", (exp_id, i, r["name"], r["unit"], str(r["qty"]),
                                                          # отстъпката се влага в цената, за да е стойност = кол. × цена
                                                          str((r["amount"] / r["qty"]).quantize(Decimal("0.0001")) if r["discount"] else r["price"]), "0",
                                                          str(r["vat_rate"] if r["vat_rate"] is not None else default_rate), str(r["amount"]),
                                                          stock.match_item(c, g.company_id, None, r["name"])))
            if rows:
                found.append(f"{len(rows)} реда")
            if vals:
                c.execute(f"UPDATE expenses SET {', '.join(f'{k}=?' for k in vals)} WHERE id=?", [*vals.values(), exp_id])
            if p.get("warning"):
                flash(p["warning"], "error")
    if found:
        flash("Разпознато: " + ", ".join(found) + ". Проверете данните и запишете.", "ok")
    elif request.form.get("ocr"):
        flash("Не успях да разпозная данни от файла — попълнете ги ръчно.", "error")
    return redirect(url_for("expense_edit", exp_id=exp_id))


def _exp_ctx(c, e, files):
    e.setdefault("lines", [])
    items = c.execute("SELECT id, name, unit FROM items WHERE company_id=? ORDER BY fold(name)", (g.company_id,)).fetchall()
    dlv = c.execute("SELECT id, doc_date FROM deliveries WHERE id=? AND company_id=?", (e.get("delivery_id"), g.company_id)).fetchone() \
        if e.get("delivery_id") else None
    cats = [r[0] for r in c.execute("SELECT DISTINCT category FROM expenses WHERE company_id=? AND COALESCE(category,'')!='' ORDER BY 1", (g.company_id,))]
    partners = c.execute("SELECT id, name, eik, vat_no FROM partners WHERE company_id=? ORDER BY fold(name)", (g.company_id,)).fetchall()
    s = db.get_settings(c, g.company_id)
    dv = s.get("default_vat", "20") if s.get("vat_registered") == "1" else "0"
    return dict(e=e, files=files, cats=cats, partners=partners, items=items, delivery=dlv, default_vat=dv)


@app.get("/expenses/<int:exp_id>")
def expense_edit(exp_id):
    with con() as c:
        e, files = _exp_load(c, exp_id)
        return render_template("expense_form.html", **_exp_ctx(c, e, files))


@app.post("/expenses/save")
def expense_save():
    fm = request.form
    exp_id = int(fm["id"]) if fm.get("id") else None
    vals = {k: fm.get(k, "").strip() for k in EXP_FIELDS}
    for k in ("base", "vat", "total"):
        vals[k] = str(db.r2(db.dec(vals[k])))
    if vals["doc_kind"] not in EXP_KINDS:
        vals["doc_kind"] = "other"
    if vals["status"] not in ("paid", "unpaid"):
        vals["status"] = "unpaid"
    if vals["currency"] not in ("EUR", "BGN"):
        vals["currency"] = "EUR"
    if not vals["supplier_name"] or not vals["doc_date"]:
        flash("Попълнете доставчик и дата.", "error")
        with con() as c:
            files = _exp_load(c, exp_id)[1] if exp_id else []
            return render_template("expense_form.html", **_exp_ctx(c, dict(vals, id=exp_id), files)), 400
    with con() as c:
        if exp_id:
            _exp_load(c, exp_id)
        sid = fm.get("supplier_id") or None
        if sid and not c.execute("SELECT 1 FROM partners WHERE id=? AND company_id=?", (sid, g.company_id)).fetchone():
            sid = None
        if not sid and fm.get("save_partner") and vals["supplier_name"]:
            ex = c.execute("SELECT id FROM partners WHERE company_id=? AND eik!='' AND eik=?", (g.company_id, vals["supplier_eik"])).fetchone() \
                if vals["supplier_eik"] else None
            sid = ex["id"] if ex else c.execute("INSERT INTO partners(company_id, name, eik, vat_no) VALUES (?,?,?,?)",
                                                (g.company_id, vals["supplier_name"], vals["supplier_eik"], vals["supplier_vat"])).lastrowid
        vals.update(supplier_id=sid, needs_review=0)
        if exp_id:
            c.execute(f"UPDATE expenses SET {', '.join(f'{k}=?' for k in vals)} WHERE id=? AND company_id=?", [*vals.values(), exp_id, g.company_id])
        else:
            vals.update(company_id=g.company_id, created_by=g.user["id"])
            exp_id = c.execute(f"INSERT INTO expenses ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})", list(vals.values())).lastrowid
        c.execute("DELETE FROM expense_lines WHERE expense_id=?", (exp_id,))
        pos = 0
        for name, unit, qty, price, vr, iid in zip(fm.getlist("x_name"), fm.getlist("x_unit"), fm.getlist("x_qty"),
                                                   fm.getlist("x_price"), fm.getlist("x_vat"), fm.getlist("x_item")):
            if not name.strip():
                continue
            q, pr = db.dec(qty), db.dec(price)
            c.execute("INSERT INTO expense_lines(expense_id, pos, name, unit, qty, price, vat_rate, amount, item_id) VALUES (?,?,?,?,?,?,?,?,?)",
                      (exp_id, pos, name.strip(), unit.strip() or "бр.", str(q), str(pr), str(db.dec(vr)), str(db.r2(q * pr)),
                       stock.match_item(c, g.company_id, int(iid) if iid.isdigit() else None, name)))
            pos += 1
        n, _, _, errors = _save_expense_files(c, exp_id, request.files.getlist("files"))
        for e in errors:
            flash(e, "error")
    flash("Разходът е записан." + (f" Добавени файлове: {n}." if n else ""), "ok")
    return redirect(url_for("expenses") if fm.get("back") else url_for("expense_edit", exp_id=exp_id))


@app.get("/expenses/<int:exp_id>/file/<int:fid>")
def expense_file(exp_id, fid):
    with con() as c:
        _exp_load(c, exp_id)
        f = c.execute("SELECT * FROM expense_files WHERE id=? AND expense_id=? AND company_id=?", (fid, exp_id, g.company_id)).fetchone()
    if not f:
        abort(404)
    full = os.path.join(db.DATA_DIR, f["path"])
    if request.args.get("preview"):
        prev = full + ".preview.png"
        if not os.path.exists(prev):
            abort(404)
        return send_file(prev, mimetype="image/png")
    if not os.path.exists(full):
        abort(404)
    return send_file(full, mimetype=f["mime"], download_name=f["filename"], as_attachment=bool(request.args.get("download")))


@app.post("/expenses/<int:exp_id>/file/<int:fid>/delete")
def expense_file_delete(exp_id, fid):
    with con() as c:
        _exp_load(c, exp_id)
        f = c.execute("SELECT * FROM expense_files WHERE id=? AND expense_id=? AND company_id=?", (fid, exp_id, g.company_id)).fetchone()
        if f:
            c.execute("DELETE FROM expense_files WHERE id=?", (fid,))
            for suffix in ("", ".preview.png"):
                try:
                    os.remove(os.path.join(db.DATA_DIR, f["path"]) + suffix)
                except OSError:
                    pass
    flash("Файлът е премахнат.", "ok")
    return redirect(url_for("expense_edit", exp_id=exp_id))


@app.post("/expenses/<int:exp_id>/status")
def expense_status(exp_id):
    st = request.form.get("status")
    if st in ("paid", "unpaid"):
        with con() as c:
            c.execute("UPDATE expenses SET status=? WHERE id=? AND company_id=?", (st, exp_id, g.company_id))
    return redirect(request.referrer or url_for("expenses"))


@app.post("/expenses/<int:exp_id>/delete")
@admin_required
def expense_delete(exp_id):
    with con() as c:
        _, files = _exp_load(c, exp_id)
        c.execute("DELETE FROM expenses WHERE id=? AND company_id=?", (exp_id, g.company_id))
    for f in files:
        for suffix in ("", ".preview.png"):
            try:
                os.remove(os.path.join(db.DATA_DIR, f["path"]) + suffix)
            except OSError:
                pass
    flash("Разходът е изтрит.", "ok")
    return redirect(url_for("expenses"))


@app.post("/expenses/<int:exp_id>/to-stock")
def expense_to_stock(exp_id):
    with con() as c:
        e, _ = _exp_load(c, exp_id)
        if e.get("delivery_id") and c.execute("SELECT 1 FROM deliveries WHERE id=?", (e["delivery_id"],)).fetchone():
            flash("Този разход вече е заприходен.", "error")
            return redirect(url_for("delivery_view", did=e["delivery_id"]))
        lines = [l for l in e["lines"] if db.dec(l["qty"]) > 0]
        if not lines:
            flash("Няма редове с количество за заприхождаване.", "error")
            return redirect(url_for("expense_edit", exp_id=exp_id))
        when = e["doc_date"] or date.today().isoformat()
        total = sum((db.dec(l["qty"]) * db.dec(l["price"]) for l in lines), Decimal(0))
        did = c.execute("INSERT INTO deliveries(company_id, doc_number, doc_date, supplier_id, supplier_name, supplier_eik, note, total, created_by) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (g.company_id, e["number"], when, e["supplier_id"], e["supplier_name"], e["supplier_eik"],
                                                       f"От разход #{exp_id}", str(db.r2(total)), g.user["id"])).lastrowid
        s = db.get_settings(c, g.company_id)
        created = 0
        for l in lines:
            iid = stock.match_item(c, g.company_id, l["item_id"], l["name"])
            if iid:
                c.execute("UPDATE items SET stock_tracked=1 WHERE id=?", (iid,))
            else:
                iid = c.execute("INSERT INTO items(company_id, name, unit, price, vat_rate, stock_tracked) VALUES (?,?,?,?,?,1)",
                                (g.company_id, l["name"], l["unit"] or "бр.", "0",
                                 l["vat_rate"] or (s.get("default_vat", "20") if s.get("vat_registered") == "1" else "0"))).lastrowid
                created += 1
            c.execute("UPDATE expense_lines SET item_id=? WHERE id=?", (iid, l["id"]))
            # отстъпката е вече в цената на реда (стойност / количество)
            cost = db.dec(l["amount"]) / db.dec(l["qty"]) if db.dec(l["amount"]) else db.dec(l["price"])
            c.execute("INSERT INTO stock_moves(company_id, item_id, move_date, qty, unit_cost, kind, delivery_id, created_by) "
                      "VALUES (?,?,?,?,?,'delivery',?,?)", (g.company_id, iid, when, l["qty"], str(cost.quantize(Decimal("0.0001"))), did, g.user["id"]))
        c.execute("UPDATE expenses SET delivery_id=? WHERE id=?", (did, exp_id))
        stock.ensure_start(c, g.company_id, when)
    flash(f"Заприходени {len(lines)} артикула." + (f" Нови артикули: {created} — задайте им продажна цена." if created else ""), "ok")
    return redirect(url_for("delivery_view", did=did))


@app.get("/expenses.csv")
def expenses_csv():
    sql, args = _exp_query(_exp_filters())
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Дата", "Вид", "Номер", "Доставчик", "ЕИК", "ДДС №", "Данъчна основа", "ДДС", "Общо", "Валута", "Категория", "Статус", "Падеж", "Бележка"])
    with con() as c:
        for r in c.execute(sql, args):
            sg = Decimal(-1) if r["doc_kind"] == "credit" else Decimal(1)
            w.writerow([d_bg(r["doc_date"]), EXP_KINDS.get(r["doc_kind"], ""), r["number"], r["supplier_name"], r["supplier_eik"],
                        r["supplier_vat"], *[str(db.dec(r[k]) * sg).replace(".", ",") for k in ("base", "vat", "total")],
                        r["currency"], r["category"], "Платена" if r["status"] == "paid" else "Неплатена", d_bg(r["due_date"]), r["note"]])
    return Response("﻿" + out.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=razhodi.csv"})


@app.get("/expenses.zip")
def expenses_zip():
    """Всички файлове на разходите по текущия филтър — за счетоводителя."""
    import zipfile
    sql, args = _exp_query(_exp_filters())
    buf = io.BytesIO()
    n = 0
    with con() as c, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for r in c.execute(sql, args).fetchall():
            files = c.execute("SELECT * FROM expense_files WHERE expense_id=? ORDER BY id", (r["id"],)).fetchall()
            for i, f in enumerate(files, 1):
                full = os.path.join(db.DATA_DIR, f["path"])
                if not os.path.exists(full):
                    continue
                ext = os.path.splitext(f["path"])[1]
                base = re.sub(r"[^\w.\-]+", "_", f"{r['doc_date'] or ''}_{r['supplier_name'] or ''}_{r['number'] or r['id']}")[:120]
                z.write(full, f"{base}{'_' + str(i) if len(files) > 1 else ''}{ext}")
                n += 1
    if not n:
        flash("Няма файлове за избрания период.", "error")
        return redirect(url_for("expenses", **_exp_filters()))
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"razhodi_{date.today().isoformat()}.zip")


# =====================================================================
# Настройки, email
# =====================================================================
@app.route("/settings", methods=["GET", "POST"])
@admin_required
def settings():
    with con() as c:
        if request.method == "POST":
            vals = {}
            for k in db.SETTINGS_FIELDS:
                default = "0" if k in ("vat_registered", "smtp_bcc_self", "prices_with_vat") else ""
                vals[k] = request.form.get(k, default).strip() if k not in ("email_body", "offer_intro", "offer_terms") else request.form.get(k, "").replace("\r", "")
            if not vals["company_name"]:
                flash("Името на фирмата е задължително.", "error")
                return redirect(url_for("settings"))
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", vals.get("pdf_accent", "")):
                vals["pdf_accent"] = "#1f5fae"
            if vals.get("pdf_template") not in PDF_TEMPLATES:
                vals["pdf_template"] = "classic"
            if vals.get("logo_size") not in LOGO_SIZES:
                vals["logo_size"] = "m"
            pw = request.form.get("smtp_password", "")
            if pw:
                vals["smtp_password"] = mailer.encrypt(pw)
            if request.form.get("smtp_password_clear"):
                vals["smtp_password"] = ""
            db.set_settings(c, g.company_id, vals)
            flash("Настройките са записани.", "ok")
            return redirect(url_for("settings") + (request.form.get("anchor") or ""))
        s = db.get_settings(c, g.company_id)
    return render_template("settings.html", s=s, has_pw=bool(s.get("smtp_password")))


@app.post("/settings/logo")
@admin_required
def settings_logo():
    from PIL import Image as PILImage, UnidentifiedImageError
    with con() as c:
        if request.form.get("action") == "delete":
            old = pdf_logo_path(db.get_settings(c, g.company_id))
            if old:
                os.remove(old)
            db.set_settings(c, g.company_id, {"logo": ""})
            flash("Логото е премахнато.", "ok")
            return redirect(url_for("settings") + "#pdf")
        f = request.files.get("logo")
        if not f or not f.filename:
            flash("Изберете файл с лого.", "error")
            return redirect(url_for("settings") + "#pdf")
        try:
            im = PILImage.open(f.stream)
            im.load()
        except (UnidentifiedImageError, OSError):
            flash("Файлът не е изображение (PNG, JPG, WEBP, GIF).", "error")
            return redirect(url_for("settings") + "#pdf")
        if im.width * im.height > 40_000_000:
            flash("Изображението е твърде голямо.", "error")
            return redirect(url_for("settings") + "#pdf")
        im = im.convert("RGBA")
        bbox = im.getbbox()  # изрязване на празните прозрачни полета
        if bbox:
            im = im.crop(bbox)
        im.thumbnail((800, 400))
        os.makedirs(os.path.join(db.DATA_DIR, "logos"), exist_ok=True)
        rel = f"logos/{g.company_id}.png"
        im.save(os.path.join(db.DATA_DIR, rel), "PNG", optimize=True)
        db.set_settings(c, g.company_id, {"logo": f"{rel}?v={int(time.time())}"})
    flash("Логото е качено.", "ok")
    return redirect(url_for("settings") + "#pdf")


@app.get("/logo.png")
def company_logo():
    with con() as c:
        p = pdf_logo_path(db.get_settings(c, g.company_id))
    if not p:
        abort(404)
    return send_file(p, mimetype="image/png", max_age=300)


@app.get("/settings/pdf-preview")
@admin_required
def pdf_preview():
    from pdf import SAMPLE_DOC, SAMPLE_LINES
    with con() as c:
        s = db.get_settings(c, g.company_id)
    for k in ("pdf_template", "pdf_accent", "pdf_footer", "logo_size"):  # преглед с незаписан избор
        if request.args.get(k) is not None:
            s[k] = request.args[k]
    data = render_pdf(dict(SAMPLE_DOC, compiled_by=s.get("compiled_by", "")), SAMPLE_LINES, s)
    return send_file(io.BytesIO(data), mimetype="application/pdf", download_name="primer.pdf")


@app.post("/settings/smtp-test")
@admin_required
def smtp_test():
    to = request.form.get("to", "").strip() or g.user.get("email")
    if not to or not EMAIL_RE.match(to):
        flash("Въведете email за тест (или го добавете в профила си).", "error")
        return redirect(url_for("settings") + "#email")
    with con() as c:
        s = db.get_settings(c, g.company_id)
    try:
        mailer.send(s, [to], f"Тест на SMTP – {s.get('company_name')}",
                    "Това е тестово съобщение от системата за фактуриране. SMTP настройките работят.")
        flash(f"Тестовото писмо е изпратено до {to}.", "ok")
    except Exception as e:
        flash(f"SMTP грешка: {type(e).__name__}: {e}", "error")
    return redirect(url_for("settings") + "#email")


# =====================================================================
# Търсене по ЕИК
# =====================================================================
@app.get("/api/lookup")
def api_lookup():
    eik = re.sub(r"\D", "", request.args.get("eik", ""))
    p = None
    if eik and request.args.get("local") and not request.args.get("remote"):
        with con() as c:
            p = c.execute("SELECT * FROM partners WHERE company_id=? AND eik=? LIMIT 1", (g.company_id, eik)).fetchone()
    if p:
        return jsonify({"ok": True, "source": "Партньори", "partner_id": p["id"],
                        **{k: p[k] or "" for k in ("name", "eik", "vat_no", "mol", "city", "address", "email")}})
    return jsonify(eik_lookup.lookup(eik, use_cache=not request.args.get("fresh")))


@app.get("/api/register-lookup")
def api_register_lookup():
    # за регистрационната форма (без вход): само отдалечено търсене, с лимит в сесията
    n = session.get("lk", 0)
    if n > 20:
        return jsonify({"ok": False, "error": "Твърде много заявки."}), 429
    session["lk"] = n + 1
    return jsonify(eik_lookup.lookup(request.args.get("eik", "")))


PUBLIC_ENDPOINTS.add("api_register_lookup")


# =====================================================================
# Импорт от Microinvest
# =====================================================================
def _import_dir():
    d = os.path.join(db.DATA_DIR, "imports", str(g.company_id))
    os.makedirs(d, exist_ok=True)
    return d


def _import_path(token):
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        abort(404)
    for f in os.listdir(_import_dir()):
        if f.startswith(token + "."):
            return os.path.join(_import_dir(), f)
    abort(404)


@app.route("/import", methods=["GET", "POST"])
@admin_required
def import_upload():
    if request.method == "POST":
        f = request.files.get("file")
        ext = os.path.splitext(f.filename or "")[1].lower() if f else ""
        if not f or ext not in (".mdb", ".accdb", ".xlsx", ".xlsm", ".csv", ".zip", ".bak"):
            flash("Изберете .mdb / .accdb / .xlsx / .csv или .zip файл.", "error")
            return redirect(url_for("import_upload"))
        token = uuid.uuid4().hex
        # почистване на стари качвания (> 1 ден)
        for old in os.listdir(_import_dir()):
            p = os.path.join(_import_dir(), old)
            if time.time() - os.path.getmtime(p) > 86400:
                os.remove(p)
        f.save(os.path.join(_import_dir(), token + ext))
        return redirect(url_for("import_preview", token=token))
    return render_template("import_upload.html")


@app.route("/import/<token>", methods=["GET", "POST"])
@admin_required
def import_preview(token):
    path = _import_path(token)
    try:
        tables = importer.read_source(path)
    except Exception as e:
        os.remove(path)
        flash(f"Файлът не може да бъде прочетен: {e}", "error")
        return redirect(url_for("import_upload"))
    choice = {k: request.values.get(f"t_{k}") for k in ("partners", "goods", "operations", "documents", "vatgroups")
              if f"t_{k}" in request.values}
    info = importer.analyze(tables, choice)
    if request.method == "POST" and request.form.get("go"):
        fm = request.form
        with con() as c:
            s = db.get_settings(c, g.company_id)
            kind_map = {k["key"]: fm.get(f"kind_{i}", "skip") for i, k in enumerate(info.get("doc_kinds", []))}
            opts = {"partners": bool(fm.get("do_partners")), "goods": bool(fm.get("do_goods")),
                    "documents": bool(fm.get("do_documents")), "status": fm.get("status", "paid"),
                    "kind_map": kind_map,
                    "default_vat": s.get("default_vat", "20") if s.get("vat_registered") == "1" else "0",
                    "vat_reason": s.get("default_vat_reason", ""), "user_id": g.user["id"]}
            try:
                if info.get("schema") == "invoicepro":
                    opts.update(company=bool(fm.get("do_company")), bgn=bool(fm.get("bgn")),
                                status_map={name: fm.get(f"st_{i}", "paid") for i, (name, _) in enumerate(info["doc_statuses"])})
                    stats = importer_ip.run_import(c, g.company_id, tables, opts, db.calc_lines,
                                                   lambda: db.get_settings(c, g.company_id),
                                                   lambda vals: db.set_settings(c, g.company_id, vals))
                else:
                    stats = importer.run_import(c, g.company_id, tables, info, opts, db.calc_lines)
            except Exception as e:
                c.rollback()
                app.logger.exception("import failed")
                flash(f"Импортът е прекратен, нищо не е записано: {type(e).__name__}: {e}", "error")
                return redirect(url_for("import_preview", token=token))
        os.remove(path)
        return render_template("import_done.html", stats=stats)
    return render_template("import_preview.html", info=info, token=token, choice=choice)


# =====================================================================
# Експорт и архив
# =====================================================================
@app.get("/export.csv")
def export_csv():
    f = _filters()
    sql, args = _doc_query(f, "SELECT * FROM documents WHERE company_id = ? AND doc_type != 'proforma'")
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Вид", "Номер", "Дата", "Дата дан. събитие", "Получател", "ЕИК", "ДДС №", "Данъчна основа", "ДДС", "Общо", "Валута", "Статус", "Към документ"])
    with con() as c:
        for r in c.execute(sql + " ORDER BY CAST(number AS INTEGER)", args):
            sg = sign(r["doc_type"])
            w.writerow([DOC_TYPES[r["doc_type"]], r["number"], d_bg(r["doc_date"]), d_bg(r["tax_date"]), r["p_name"],
                        r["p_eik"], r["p_vat_no"],
                        *[str(Decimal(r[k] or 0) * sg).replace(".", ",") for k in ("base", "vat", "total")],
                        r["currency"] or "EUR", STATUSES.get(r["status"], r["status"]), r["ref_number"] or ""])
    return Response("﻿" + out.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=dnevnik_prodajbi.csv"})


@app.get("/backup")
@admin_required
def backup():
    """JSON архив само на текущата фирма (без SMTP паролата). Файловете на разходите са в data/expenses/ —
    за тях ползвайте Разходи → ZIP или копие на папката data."""
    out = {"format": "invoice-company-backup", "version": 2, "exported_at": datetime.now().isoformat(timespec="seconds")}
    with con() as c:
        out["settings"] = {k: v for k, v in db.get_settings(c, g.company_id).items() if k != "smtp_password"}
        out["partners"] = [dict(r) for r in c.execute("SELECT * FROM partners WHERE company_id=?", (g.company_id,))]
        out["items"] = [dict(r) for r in c.execute("SELECT * FROM items WHERE company_id=?", (g.company_id,))]
        docs = [dict(r) for r in c.execute("SELECT * FROM documents WHERE company_id=?", (g.company_id,))]
        for d in docs:
            d["lines"] = [dict(r) for r in c.execute("SELECT * FROM lines WHERE document_id=? ORDER BY pos", (d["id"],))]
        out["documents"] = docs
        out["deliveries"] = [dict(r) for r in c.execute("SELECT * FROM deliveries WHERE company_id=?", (g.company_id,))]
        out["stock_moves"] = [dict(r) for r in c.execute("SELECT * FROM stock_moves WHERE company_id=?", (g.company_id,))]
        exps = [dict(r) for r in c.execute("SELECT * FROM expenses WHERE company_id=?", (g.company_id,))]
        for e in exps:
            e["files"] = [dict(r) for r in c.execute("SELECT filename, mime, size, path FROM expense_files WHERE expense_id=?", (e["id"],))]
        out["expenses"] = exps
        out["catalog_sources"] = [{k: v for k, v in dict(r).items() if k != "password_enc"}
                                  for r in c.execute("SELECT * FROM catalog_sources WHERE company_id=?", (g.company_id,))]
        offs = [dict(r) for r in c.execute("SELECT * FROM offers WHERE company_id=?", (g.company_id,))]
        for o in offs:
            o["lines"] = [dict(r) for r in c.execute("SELECT * FROM offer_lines WHERE offer_id=? ORDER BY pos", (o["id"],))]
        out["offers"] = offs
    data = json.dumps(out, ensure_ascii=False, indent=1).encode()
    return send_file(io.BytesIO(data), mimetype="application/json", as_attachment=True,
                     download_name=f"backup_{out['settings'].get('company_eik') or g.company_id}_{date.today().isoformat()}.json")


# =====================================================================
# Каталог и оферти (offers.py)
# =====================================================================
import sys as _sys  # noqa: E402
import offers as _offers  # noqa: E402
_offers.init(_sys.modules[__name__])


@app.errorhandler(403)
def forbidden(e):
    return render_template("error.html", code=403, msg="Нямате права за това действие."), 403


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, msg="Страницата не е намерена."), 404


@app.errorhandler(400)
def bad_request(e):
    return render_template("error.html", code=400, msg=getattr(e, "description", "Невалидна заявка.")), 400


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=bool(os.environ.get("DEBUG")))
