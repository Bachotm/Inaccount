"""Извличане на текст от разходни документи (PDF с текст, сканиран PDF, снимка) и разпознаване на полетата.

Текст: pdftotext за PDF с текстов слой; иначе pdftoppm + tesseract (bul+eng); снимки -> Pillow (обръщане по EXIF,
сиво, увеличаване) -> tesseract. Разпознаването е евристично и винаги се маркира „за преглед“."""
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date
from decimal import Decimal, InvalidOperation

import db

TIMEOUT = 120
_langs = None


def available() -> bool:
    return bool(shutil.which("tesseract"))


def _ocr_langs():
    global _langs
    if _langs is None:
        try:
            out = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=20).stdout.split()
        except Exception:
            out = []
        pick = [l for l in ("bul", "eng") if l in out]
        if "bul" not in out and "rus" in out:  # резервно: кирилица от руския модел
            pick.insert(0, "rus")
        _langs = "+".join(pick) or "eng"
    return _langs


def _tesseract(img_path):
    r = subprocess.run(["tesseract", img_path, "stdout", "-l", _ocr_langs(), "--psm", "4"],
                       capture_output=True, text=True, timeout=TIMEOUT)
    return r.stdout


def _prep_image(src, dst):
    from PIL import Image, ImageOps
    im = Image.open(src)
    im = ImageOps.exif_transpose(im).convert("L")
    if max(im.size) < 2000:  # малки снимки -> увеличаване за по-добър OCR
        k = 2000 / max(im.size)
        im = im.resize((int(im.width * k), int(im.height * k)), Image.LANCZOS)
    elif max(im.size) > 4000:
        im.thumbnail((4000, 4000))
    im = ImageOps.autocontrast(im, cutoff=1)
    im.save(dst, "PNG")


def extract_text(path, mime="") -> str:
    ext = os.path.splitext(path)[1].lower()
    tmp = tempfile.mkdtemp()
    try:
        if ext == ".pdf" or "pdf" in mime:
            txt = ""
            if shutil.which("pdftotext"):
                txt = subprocess.run(["pdftotext", "-layout", "-l", "5", path, "-"], capture_output=True, text=True,
                                     timeout=60).stdout
            if len(re.sub(r"\s", "", txt)) >= 40 or not available():
                return txt
            subprocess.run(["pdftoppm", "-r", "300", "-l", "3", "-png", path, os.path.join(tmp, "p")],
                           capture_output=True, timeout=TIMEOUT)
            pages = sorted(f for f in os.listdir(tmp) if f.endswith(".png"))
            return "\n".join(_tesseract(os.path.join(tmp, p)) for p in pages)
        if not available():
            return ""
        prepped = os.path.join(tmp, "img.png")
        _prep_image(path, prepped)
        return _tesseract(prepped)
    except Exception:
        return ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- разпознаване ----------
AMT = re.compile(r"(?<![\d.,])-?\d{1,3}(?:[  .,]\d{3})*[.,]\d{2}(?![\d%])|(?<![\d.,])-?\d+[.,]\d{2}(?![\d%])")
DATE = re.compile(r"(?<!\d)(\d{1,2})\s?[./-]\s?(\d{1,2})\s?[./-]\s?(\d{4})(?!\d)")
LEGAL = re.compile(r"[\"„“«]?([А-ЯA-Z0-9][^\n,;]{1,60}?\s(?:ЕООД|ООД|ЕАД|АД|ЕТ|КДА|КД|СД|ДЗЗД|LTD|Ltd|GmbH|S\.?A\.?))(?![А-Яа-яA-Za-z])")


def _num(s):
    s = s.replace(" ", " ").replace(" ", "")
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif s.count(",") == 1 and len(s.split(",")[1]) == 2:
        s = s.replace(",", ".")
    elif s.count(".") > 1:
        head, tail = s.rsplit(".", 1)
        s = head.replace(".", "") + "." + tail
    else:
        s = s.replace(",", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _amounts(line):
    line = re.sub(r"\d+(?:[.,]\d+)?\s*%", " ", line)  # ставки като 20,00 %
    line = DATE.sub(" ", line)
    return [v for v in (_num(m.group(0)) for m in AMT.finditer(line)) if v is not None]


def _labeled(lines, pattern, exclude=None):
    rx = re.compile(pattern, re.I)
    ex = re.compile(exclude, re.I) if exclude else None
    found = None
    for i, ln in enumerate(lines):
        if rx.search(ln) and not (ex and ex.search(ln)):
            tail = ln[rx.search(ln).end():]
            vals = _amounts(tail) or _amounts(ln)
            if not vals and i + 1 < len(lines):
                vals = _amounts(lines[i + 1])
            if vals:
                found = vals[-1]  # последната стойност на реда (колона „общо“)
    return found


def _date(m):
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def parse(text: str, own_eik: str = "", own_name: str = "") -> dict:
    t = text.replace("\r", "")
    lines = [l.strip() for l in t.split("\n") if l.strip()]
    low = t.lower()
    out = {"found": []}

    if "кредитно известие" in low:
        out["doc_kind"] = "credit"
    elif "дебитно известие" in low:
        out["doc_kind"] = "debit"
    elif "фактура" in low or "invoice" in low:
        out["doc_kind"] = "invoice"
    elif "касов бон" in low or "фискален бон" in low or "фискален" in low:
        out["doc_kind"] = "receipt"

    m = re.search(r"(?:фактура|известие|ф-ра|invoice)[^\n\d]{0,25}?(?:№|N[oо°º]?\.?|номер|No\.?)\s*[:.]?\s*(\d{4,10})", t, re.I) \
        or re.search(r"№\s*[:.]?\s*(\d{10})(?!\d)", t) or re.search(r"(?<!\d)(0\d{9})(?!\d)", t)
    if m:
        out["number"] = m.group(1).zfill(10) if len(m.group(1)) <= 10 else m.group(1)
        out["found"].append("номер")

    dated = [(i, _date(m)) for i, ln in enumerate(lines) for m in DATE.finditer(ln)]
    dated = [(i, d) for i, d in dated if d and 2000 <= d.year <= 2100]
    due = [d for i, d in dated if re.search(r"срок|падеж|due|валидн", lines[i], re.I)]
    main = [d for i, d in dated if re.search(r"дата|date|от\s", lines[i], re.I) and not re.search(r"срок|падеж|due", lines[i], re.I)]
    if main or dated:
        out["doc_date"] = (main or [d for _, d in dated])[0].isoformat()
        out["found"].append("дата")
    if due:
        out["due_date"] = due[0].isoformat()

    cands = []
    for m in re.finditer(r"(?:ЕИК|БУЛСТАТ|Булстат|EIK|UIC|ИН\b|ИД|ID)[^\d\n]{0,20}(\d{9}|\d{13})(?!\d)", t, re.I):
        cands.append(m.group(1))
    for m in re.finditer(r"BG\s?(\d{9,10})(?!\d)", t):
        cands.append(m.group(1))
    for m in re.finditer(r"(?<!\d)(\d{9}|\d{13})(?!\d)", t):
        cands.append(m.group(1))
    own = re.sub(r"\D", "", own_eik or "")
    seen = []
    for c in cands:
        if c not in seen and c != own and db.eik_valid(c):
            seen.append(c)
    if seen:
        out["supplier_eik"] = seen[0]
        out["found"].append("ЕИК")
        if re.search(rf"BG\s?{seen[0]}", t):
            out["supplier_vat"] = f"BG{seen[0]}"

    own_n = (own_name or "").strip().casefold()
    for m in LEGAL.finditer(t):
        name = m.group(1).strip(" \"„“«»")
        if own_n and (own_n in name.casefold() or name.casefold() in own_n):
            continue
        if len(name) >= 4 and not re.search(r"ддс|еик|булстат|адрес|мол", name, re.I):
            out["supplier_name"] = name
            break

    total = _labeled(lines, r"(сума\s+за\s+плащане|общо\s+за\s+плащане|всичко\s+за\s+плащане|обща\s+сума|общо\s+с\s+ддс|сума\s+с\s+ддс|за\s+плащане|total|всичко)")
    base = _labeled(lines, r"(данъчна\s+основа|сума\s+без\s+ддс|стойност\s+без\s+ддс|общо\s+без\s+ддс|нето\b)")
    vat = _labeled(lines, r"(?<![а-я])(ддс|начислен\s+данък|данък\s+върху\s+добавената)", exclude=r"ддс\s*(№|номер|n[oо]|по\s+чл|рег)|без\s+ддс|с\s+ддс|основа|ин\s+по|идент")
    if total is not None and vat is not None and base is None:
        base = total - vat
    if base is not None and vat is not None and total is None:
        total = base + vat
    if base is not None and total is not None and vat is None:
        vat = total - base
    for k, v in (("base", base), ("vat", vat), ("total", total)):
        if v is not None:
            out[k] = str(v.quantize(Decimal("0.01")))
    if total is not None:
        out["found"].append("суми")
    if base is not None and vat is not None and total is not None and abs(base + vat - total) > Decimal("0.02"):
        out["warning"] = "Основата + ДДС не съвпада с общата сума — проверете."

    if re.search(r"\bEUR\b|€|евро", t, re.I):
        out["currency"] = "EUR"
    elif re.search(r"\bлв\.?|\bBGN\b|лева", t, re.I):
        out["currency"] = "BGN"
    elif out.get("doc_date"):
        out["currency"] = "BGN" if out["doc_date"] < "2026-01-01" else "EUR"
    return out


# ---------- редове (артикули) ----------
UNITS = {"бр", "бр.", "броя", "брой", "м", "м.", "м2", "м²", "м3", "м³", "кг", "кг.", "г", "гр", "гр.", "т", "л", "л.", "мл",
         "ч", "ч.", "час", "часа", "к-т", "кт", "компл", "компл.", "пак", "пак.", "оп", "оп.", "ролка", "ролки", "лист", "листа",
         "услуга", "курс", "мес", "мес.", "месец", "дни", "ден", "km", "км", "pcs", "pc", "h", "kg", "m", "l"}
SKIP_ROW = re.compile(r"основа|сума\s+за|словом|плащане|общо|всичко|total|ддс\s*\d+\s*%|ддс:|начислен|отстъпка\s*:|"
                      r"получател|доставчик|еик|булстат|iban|адрес|мол\b", re.I)
NUM_TOKEN = re.compile(r"^-?\d+(?:[.,]\d+)?%?$")


def _tok_num(t):
    t = t.rstrip("%")
    try:
        return Decimal(t.replace(",", "."))
    except InvalidOperation:
        return None


def _close(a, b):
    return abs(a - b) <= max(Decimal("0.02"), abs(b) * Decimal("0.005"))


def _parse_row(line, price_first=False):
    clean = re.sub(r"[|‹›„“”\"_~]+", " ", line).strip()
    toks = clean.split()
    if len(toks) < 4 or SKIP_ROW.search(clean):
        return None
    start = 0
    if (NUM_TOKEN.match(toks[0]) or re.fullmatch(r"\d+[.)]", toks[0])) and len(toks) > 1 and re.search(r"[A-Za-zА-Яа-я]", toks[1]):
        start = 1  # пореден номер на реда — не е количество
    nums = [(i, _tok_num(t), t) for i, t in enumerate(toks) if i >= start and NUM_TOKEN.match(t)]
    nums = [n for n in nums if n[1] is not None]
    if len(nums) < 3:
        return None
    last_i, amount, amount_raw = nums[-1]
    if not re.search(r"[.,]\d{2}$", amount_raw) or amount == 0:
        return None
    before = [n for n in nums[:-1]]
    best = None
    for a in range(len(before)):
        for b in range(a + 1, len(before)):
            (qi, q, qraw), (pi, p, praw) = before[a], before[b]
            if q == 0 or p == 0 or qraw.endswith("%") or praw.endswith("%"):
                continue
            mid = [n for n in before[b + 1:]]
            disc = Decimal(0)
            if _close(q * p, amount):
                pass
            else:
                ok = False
                for _, d, _r in mid:  # отстъпка в % между цената и стойността
                    if 0 < d < 100 and _close(q * p * (100 - d) / 100, amount):
                        disc, ok = d, True
                        break
                if not ok:
                    continue
            # предпочитаме най-лявата двойка след описанието
            cand = (qi, q, p, pi, disc)
            if best is None or qi < best[0]:
                best = cand
        if best:
            break
    if not best:
        return None
    qi, q, p, pi, disc = best
    if price_first:
        q, p = p, q
    desc = toks[start:qi]
    unit = ""
    if desc and (desc[-1].lower().strip(".") in {u.strip(".") for u in UNITS} or (len(desc[-1]) <= 6 and desc[-1].endswith("."))):
        unit = desc.pop()
    name = " ".join(desc).strip(" .,:;-")
    if not re.search(r"[A-Za-zА-Яа-я]{2,}", name):
        return None
    rate = None
    for i, v, raw in nums:
        if pi < i < last_i and v in (Decimal(20), Decimal(9), Decimal(0)) and v != disc:
            rate = v
    return {"name": name[:200], "unit": unit or "бр.", "qty": q, "price": p, "discount": disc,
            "vat_rate": rate, "amount": amount}


def parse_lines(text: str, base=None):
    """Редове на фактура: описание, мярка, количество, единична цена, (отстъпка), стойност.
    Ред се приема само ако количество × цена = стойността на реда — това отсява сумите и шума от OCR."""
    rows = []
    price_first = False
    for ln in text.replace("\r", "").split("\n"):
        m_price = re.search(r"цена|price", ln, re.I)
        m_qty = re.search(r"к-во|кол\.?|количество|qty|брой", ln, re.I)
        if m_price and m_qty and not rows:  # заглавен ред на таблицата: редът на колоните
            price_first = m_price.start() < m_qty.start()
            continue
        r = _parse_row(ln, price_first)
        if r:
            rows.append(r)
    if rows and base is not None:
        s = sum((r["amount"] for r in rows), Decimal(0))
        for r in rows:
            r["matches_base"] = _close(s, Decimal(str(base)))
    return rows
