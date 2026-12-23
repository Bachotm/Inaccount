import os
import re
import secrets
import sqlite3
from decimal import Decimal, ROUND_HALF_UP

DATA_DIR = os.environ.get("DATA_DIR") or os.path.dirname(os.path.abspath(
    os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "..", "data", "invoice.db"))))
DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "invoice.db"))

SCHEMA_VERSION = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS company_settings (
  company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  key TEXT NOT NULL, value TEXT, PRIMARY KEY (company_id, key)
);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, password_hash TEXT NOT NULL,
  full_name TEXT, email TEXT, is_active INTEGER DEFAULT 1,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP, last_login TEXT
);
CREATE TABLE IF NOT EXISTS memberships (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  role TEXT NOT NULL DEFAULT 'user',           -- owner | admin | user
  PRIMARY KEY (user_id, company_id)
);
CREATE TABLE IF NOT EXISTS login_attempts (key TEXT PRIMARY KEY, fails INTEGER, last_at REAL);
CREATE TABLE IF NOT EXISTS partners (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  name TEXT NOT NULL, eik TEXT, vat_no TEXT, mol TEXT,
  city TEXT, address TEXT, email TEXT, phone TEXT, note TEXT
);
CREATE INDEX IF NOT EXISTS ix_partners_company ON partners(company_id, name);
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  code TEXT, name TEXT NOT NULL, unit TEXT DEFAULT 'бр.', price TEXT DEFAULT '0', vat_rate TEXT DEFAULT '20',
  stock_tracked INTEGER DEFAULT 0, min_qty TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_items_company ON items(company_id, name);
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  doc_type TEXT NOT NULL,            -- invoice | proforma | credit | debit
  number TEXT NOT NULL,
  doc_date TEXT NOT NULL, tax_date TEXT, due_date TEXT,
  partner_id INTEGER,
  p_name TEXT, p_eik TEXT, p_vat_no TEXT, p_mol TEXT, p_city TEXT, p_address TEXT, p_email TEXT,
  payment TEXT, place TEXT, vat_reason TEXT, note TEXT,
  ref_doc_id INTEGER, ref_number TEXT, ref_date TEXT,
  status TEXT DEFAULT 'unpaid',      -- unpaid | paid | cancelled
  compiled_by TEXT, received_by TEXT,
  base TEXT, vat TEXT, total TEXT, currency TEXT DEFAULT 'EUR', prices_with_vat INTEGER DEFAULT 0,
  public_token TEXT UNIQUE, viewed_at TEXT, view_count INTEGER DEFAULT 0, sent_at TEXT,
  created_by INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(company_id, doc_type, number)
);
CREATE INDEX IF NOT EXISTS ix_documents_company ON documents(company_id, doc_date);
CREATE TABLE IF NOT EXISTS lines (
  id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  pos INTEGER, name TEXT, unit TEXT, qty TEXT, price TEXT, discount TEXT, vat_rate TEXT, amount TEXT, item_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_lines_doc ON lines(document_id);
CREATE TABLE IF NOT EXISTS email_log (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL, user_id INTEGER,
  recipients TEXT, subject TEXT, status TEXT, error TEXT, sent_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS lookup_cache (eik TEXT PRIMARY KEY, data TEXT, fetched_at REAL);
CREATE TABLE IF NOT EXISTS deliveries (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  doc_number TEXT, doc_date TEXT NOT NULL, supplier_id INTEGER, supplier_name TEXT, supplier_eik TEXT,
  note TEXT, total TEXT, created_by INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS stock_moves (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  move_date TEXT NOT NULL, qty TEXT NOT NULL, unit_cost TEXT DEFAULT '0',
  kind TEXT NOT NULL,                 -- delivery | sale | return | adjust
  document_id INTEGER REFERENCES documents(id) ON DELETE CASCADE,
  delivery_id INTEGER REFERENCES deliveries(id) ON DELETE CASCADE,
  note TEXT, created_by INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_moves_item ON stock_moves(company_id, item_id);
CREATE INDEX IF NOT EXISTS ix_moves_doc ON stock_moves(document_id);
CREATE TABLE IF NOT EXISTS expenses (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  doc_kind TEXT DEFAULT 'invoice',          -- invoice | credit | debit | receipt | other
  number TEXT, doc_date TEXT, due_date TEXT,
  supplier_id INTEGER, supplier_name TEXT, supplier_eik TEXT, supplier_vat TEXT,
  base TEXT DEFAULT '0', vat TEXT DEFAULT '0', total TEXT DEFAULT '0', currency TEXT DEFAULT 'EUR',
  category TEXT, payment TEXT, status TEXT DEFAULT 'unpaid', note TEXT,
  needs_review INTEGER DEFAULT 0, ocr_text TEXT,
  created_by INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_expenses_company ON expenses(company_id, doc_date);
CREATE TABLE IF NOT EXISTS expense_lines (
  id INTEGER PRIMARY KEY, expense_id INTEGER NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
  pos INTEGER, name TEXT, unit TEXT, qty TEXT, price TEXT, discount TEXT DEFAULT '0', vat_rate TEXT, amount TEXT, item_id INTEGER
);
CREATE TABLE IF NOT EXISTS catalog_sources (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'file',          -- file | odoo (B2B магазин на Odoo)
  base_url TEXT, login TEXT, password_enc TEXT, categories TEXT, prices_with_vat INTEGER DEFAULT 0,
  markup TEXT DEFAULT '0', brand_markups TEXT,
  last_sync TEXT, last_status TEXT, last_count INTEGER, running_since REAL,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS catalog_items (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  source_id INTEGER NOT NULL REFERENCES catalog_sources(id) ON DELETE CASCADE,
  skey TEXT NOT NULL, brand TEXT, model TEXT, name TEXT, description TEXT, unit TEXT DEFAULT 'бр.',
  cost TEXT, rrp TEXT, currency TEXT DEFAULT 'EUR', vat_rate TEXT, category TEXT, stock TEXT,
  url TEXT, image_url TEXT, ext_id TEXT, active INTEGER DEFAULT 1, updated_at TEXT,
  UNIQUE(source_id, skey)
);
CREATE INDEX IF NOT EXISTS ix_catalog_company ON catalog_items(company_id, model);
CREATE TABLE IF NOT EXISTS offers (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
  number INTEGER NOT NULL, title TEXT, offer_date TEXT NOT NULL, valid_until TEXT,
  partner_id INTEGER, p_name TEXT, p_eik TEXT, p_vat_no TEXT, p_mol TEXT, p_city TEXT, p_address TEXT, p_email TEXT, p_phone TEXT,
  intro TEXT, terms TEXT, note TEXT, currency TEXT DEFAULT 'EUR', discount TEXT DEFAULT '0',
  show_images INTEGER DEFAULT 0, show_vat_prices INTEGER DEFAULT 0, status TEXT DEFAULT 'draft',
  base TEXT, vat TEXT, total TEXT, cost_total TEXT,
  public_token TEXT UNIQUE, view_count INTEGER DEFAULT 0, viewed_at TEXT, sent_at TEXT,
  responded_at TEXT, response_name TEXT, response_note TEXT, doc_id INTEGER,
  prepared_by TEXT, created_by INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(company_id, number)
);
CREATE INDEX IF NOT EXISTS ix_offers_company ON offers(company_id, offer_date);
CREATE TABLE IF NOT EXISTS offer_lines (
  id INTEGER PRIMARY KEY, offer_id INTEGER NOT NULL REFERENCES offers(id) ON DELETE CASCADE,
  pos INTEGER, kind TEXT DEFAULT 'item',                          -- item | section | note
  brand TEXT, model TEXT, name TEXT, unit TEXT, qty TEXT, price TEXT, discount TEXT DEFAULT '0',
  vat_rate TEXT, amount TEXT, cost TEXT, optional INTEGER DEFAULT 0, catalog_item_id INTEGER, image_url TEXT
);
CREATE TABLE IF NOT EXISTS expense_files (
  id INTEGER PRIMARY KEY, expense_id INTEGER NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
  company_id INTEGER NOT NULL, path TEXT NOT NULL, filename TEXT, mime TEXT, size INTEGER,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""

DEFAULT_SETTINGS = {
    "company_name": "", "company_eik": "", "company_vat_no": "", "company_mol": "",
    "company_city": "София", "company_address": "", "company_phone": "", "company_email": "",
    "bank_name": "", "iban": "", "bic": "",
    "default_vat": "20", "place": "София", "compiled_by": "",
    "next_invoice": "1", "next_proforma": "1",
    "vat_registered": "1",
    "default_vat_reason": "чл. 113, ал. 9 от ЗДДС",
    "payment_terms_days": "7",
    # склад: документи с дата от stock_start нататък движат наличностите
    "stock_start": "",
    "prices_with_vat": "0",   # по подразбиране цените във фактурата се въвеждат с ДДС
    # оферти
    "next_offer": "1", "offer_valid_days": "30", "offer_markup": "0",
    "offer_intro": "Благодарим за запитването! Предлагаме Ви следното решение:",
    "offer_terms": "Срок на доставка: до 5 работни дни след потвърждение.\nГаранция: 24 месеца.\nНачин на плащане: 50% аванс, остатъкът при приемане.",
    # PDF
    "pdf_template": "classic", "pdf_accent": "#1f5fae", "pdf_footer": "", "logo": "", "logo_size": "m",
    # SMTP
    "smtp_host": "", "smtp_port": "587", "smtp_security": "starttls", "smtp_user": "", "smtp_password": "",
    "smtp_from": "", "smtp_from_name": "", "smtp_bcc_self": "0",
    "email_subject": "{вид} № {номер} от {фирма}",
    "email_body": "Здравейте,\n\nИзпращаме Ви {вид} № {номер} от {дата} на стойност {сума} {валута}."
                  "\nСрок за плащане: {падеж}.\n\nМожете да я видите и изтеглите тук:\n{линк}\n\nПоздрави,\n{фирма}",
}
SETTINGS_FIELDS = [k for k in DEFAULT_SETTINGS if k not in ("smtp_password", "logo")]

D2 = Decimal("0.01")


def norm_num(v) -> str:
    """„1 234,50“, „1.234,50“ и „1,234.50“ -> „1234.50“: при два вида разделители последният е десетичният."""
    s = re.sub(r"[\s\u00a0\u202f]", "", str(v if v is not None else ""))
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif s.count(",") > 1 or s.count(".") > 1:
        s = s.replace(",", "").replace(".", "")
    return s.replace(",", ".")


def is_num(v) -> bool:
    """Празно или разпознаваемо число."""
    return bool(re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)(E[+-]?\d{1,2})?|", norm_num(v)))


def dec(v, default="0") -> Decimal:
    try:
        s = norm_num(v)
        d = Decimal(s) if s else Decimal(default)
        return d if d.is_finite() else Decimal(default)
    except Exception:
        return Decimal(default)


def r2(v: Decimal) -> Decimal:
    return v.quantize(D2, ROUND_HALF_UP)


def connect():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    # SQLite lower()/LIKE не познават кирилица — fold() за търсене без значение от регистъра
    con.create_function("fold", 1, lambda v: (v or "").casefold(), deterministic=True)
    return con


def _columns(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def _migrate_v1(con):
    """Еднофирмена версия 1 -> многофирмена. Старите данни стават фирма №1 (без собственик,
    първият регистриран потребител я поема)."""
    old = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}
    has_data = con.execute("SELECT (SELECT COUNT(*) FROM documents) + (SELECT COUNT(*) FROM partners)").fetchone()[0]
    con.execute("ALTER TABLE documents RENAME TO documents_v1")
    con.execute("ALTER TABLE partners RENAME TO partners_v1")
    con.execute("ALTER TABLE items RENAME TO items_v1")
    con.execute("ALTER TABLE lines RENAME TO lines_v1")
    con.executescript(SCHEMA)
    if has_data or old.get("company_name"):
        cid = con.execute("INSERT INTO companies(name) VALUES (?)", (old.get("company_name") or "Фирма",)).lastrowid
        for k, v in old.items():
            con.execute("INSERT OR REPLACE INTO company_settings VALUES (?,?,?)", (cid, k, v))
        con.execute(f"INSERT INTO partners (id, company_id, name, eik, vat_no, mol, city, address, email, phone, note) "
                    f"SELECT id, {cid}, name, eik, vat_no, mol, city, address, email, phone, note FROM partners_v1")
        con.execute(f"INSERT INTO items (id, company_id, code, name, unit, price, vat_rate) "
                    f"SELECT id, {cid}, code, name, unit, price, vat_rate FROM items_v1")
        cols = [c for c in _columns(con, "documents_v1") if c != "id"]
        con.execute(f"INSERT INTO documents (id, company_id, {', '.join(cols)}) SELECT id, {cid}, {', '.join(cols)} FROM documents_v1")
        con.execute("INSERT INTO lines (id, document_id, pos, name, unit, qty, price, discount, vat_rate, amount) "
                    "SELECT id, document_id, pos, name, unit, qty, price, discount, vat_rate, amount FROM lines_v1")
    for t in ("lines_v1", "documents_v1", "partners_v1", "items_v1", "settings"):
        con.execute(f"DROP TABLE {t}")


def init():
    con = connect()
    con.execute("PRAGMA journal_mode = WAL")
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.execute("PRAGMA foreign_keys = OFF")
    with con:
        if "settings" in tables and "documents" in tables and "company_id" not in _columns(con, "documents"):
            _migrate_v1(con)
        con.executescript(SCHEMA)
        for table, col, ddl in (("documents", "currency", "TEXT DEFAULT 'EUR'"), ("documents", "prices_with_vat", "INTEGER DEFAULT 0"), ("items", "stock_tracked", "INTEGER DEFAULT 0"),
                                ("items", "min_qty", "TEXT DEFAULT ''"), ("lines", "item_id", "INTEGER"),
                                ("expenses", "delivery_id", "INTEGER")):
            if col not in _columns(con, table):
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    con.execute("PRAGMA foreign_keys = ON")
    con.close()


def secret_key() -> str:
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    path = os.path.join(DATA_DIR, "secret_key")
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    return open(path).read().strip()


def get_settings(con, company_id) -> dict:
    s = dict(DEFAULT_SETTINGS)
    s.update({r["key"]: r["value"] for r in con.execute(
        "SELECT key, value FROM company_settings WHERE company_id = ?", (company_id,))})
    # старият шаблон беше с твърдо „EUR“; документите отпреди 2026 г. са в лева
    s["email_body"] = (s.get("email_body") or "").replace("{сума} EUR", "{сума} {валута}")
    return s


def set_settings(con, company_id, values: dict):
    for k, v in values.items():
        con.execute("INSERT OR REPLACE INTO company_settings(company_id, key, value) VALUES (?,?,?)", (company_id, k, v))
    if "company_name" in values and values["company_name"]:
        con.execute("UPDATE companies SET name = ? WHERE id = ?", (values["company_name"], company_id))


def create_company(con, settings: dict) -> int:
    cid = con.execute("INSERT INTO companies(name) VALUES (?)", (settings.get("company_name") or "Фирма",)).lastrowid
    vals = dict(DEFAULT_SETTINGS)
    vals.update({k: v for k, v in settings.items() if k in DEFAULT_SETTINGS})
    if vals.get("company_city") and not settings.get("place"):
        vals["place"] = vals["company_city"]
    set_settings(con, cid, vals)
    return cid


def series_of(doc_type: str) -> str:
    # Фактури, кредитни и дебитни известия са в една поредица
    return "proforma" if doc_type == "proforma" else "invoice"


def _series_types(doc_type):
    return ("proforma",) if series_of(doc_type) == "proforma" else ("invoice", "credit", "debit")


def next_number(con, company_id, doc_type: str) -> str:
    s = series_of(doc_type)
    start = int(dec(get_settings(con, company_id).get(f"next_{s}", "1"), "1"))
    types = _series_types(doc_type)
    q = f"SELECT MAX(CAST(number AS INTEGER)) FROM documents WHERE company_id = ? AND doc_type IN ({','.join('?' * len(types))})"
    last = con.execute(q, (company_id, *types)).fetchone()[0] or 0
    return str(max(start, last + 1)).zfill(10)


def number_taken(con, company_id, doc_type: str, number: str, exclude_id=None) -> bool:
    types = _series_types(doc_type)
    q = f"SELECT id FROM documents WHERE company_id = ? AND number = ? AND doc_type IN ({','.join('?' * len(types))})"
    args = [company_id, number, *types]
    if exclude_id:
        q += " AND id != ?"
        args.append(exclude_id)
    return con.execute(q, args).fetchone() is not None


def calc_lines(raw_lines, with_vat=False):
    """Връща (lines, totals_by_rate, base, vat, total).

    with_vat=False: цените са без ДДС; ДДС = основата по ставка * ставката.
    with_vat=True:  въведените цени са с ДДС; ДДС се изважда „отвътре“ от сумата по ставка, така че
                    общата сума е точно въведената. На документа (PDF) се показват нетни цени и стойности,
                    като разликата от закръгляне се поема от най-големия ред в групата.
    Всеки ред пази въведената цена в price_entered; price/amount са нетни (за показване)."""
    lines, by_rate = [], {}
    for ln in raw_lines:
        qty, price, disc = dec(ln.get("qty"), "0"), dec(ln.get("price_entered", ln.get("price")), "0"), dec(ln.get("discount"), "0")
        rate = dec(ln.get("vat_rate"), "0")
        amount = r2(qty * price * (Decimal(100) - disc) / Decimal(100))
        row = {**ln, "qty": qty, "price": price, "price_entered": price, "discount": disc, "vat_rate": rate, "amount": amount}
        if with_vat:
            row["gross"] = amount
            row["price"] = (price * Decimal(100) / (Decimal(100) + rate)).quantize(Decimal("0.0001"), ROUND_HALF_UP)
            row["amount"] = r2(amount * Decimal(100) / (Decimal(100) + rate))
        lines.append(row)
        by_rate.setdefault(rate, []).append(row)
    totals = []
    base = vat = Decimal(0)
    for rate in sorted(by_rate, reverse=True):
        rows = by_rate[rate]
        if with_vat:
            g = r2(sum((r["gross"] for r in rows), Decimal(0)))
            v = r2(g * rate / (Decimal(100) + rate))
            b = g - v
            diff = b - sum((r["amount"] for r in rows), Decimal(0))
            if diff and rows:
                max(rows, key=lambda r: abs(r["amount"]))["amount"] += diff
        else:
            b = r2(sum((r["amount"] for r in rows), Decimal(0)))
            v = r2(b * rate / Decimal(100))
        totals.append({"rate": rate, "base": b, "vat": v})
        base += b
        vat += v
    return lines, totals, r2(base), r2(vat), r2(base + vat)


def eik_valid(eik: str) -> bool:
    """Контролна сума на ЕИК/БУЛСТАТ (9 или 13 цифри)."""
    if not eik or not eik.isdigit() or len(eik) not in (9, 13):
        return False
    d = [int(c) for c in eik]

    def chk(digits, w1, w2):
        s = sum(a * b for a, b in zip(digits, w1)) % 11
        if s == 10:
            s = sum(a * b for a, b in zip(digits, w2)) % 11
            s = 0 if s == 10 else s
        return s

    if chk(d[:8], range(1, 9), range(3, 11)) != d[8]:
        return False
    if len(d) == 13:
        tail = [d[8]] + d[9:12]
        if chk(tail, [2, 7, 3, 5], [4, 9, 5, 7]) != d[12]:
            return False
    return True
