"""Търсене на фирма по ЕИК: Търговски регистър (портал на АВ) + VIES (ЕК) като резерва.

Порталът на Агенция по вписванията няма официално документирано API, затова парсването е
защитно: ако структурата се промени, остава VIES (за ДДС-регистрирани фирми)."""
import html
import json
import re
import time
import urllib.request

import db

TIMEOUT = 7
CACHE_TTL = 14 * 24 * 3600
UA = "Mozilla/5.0 (compatible; InvoiceApp/2.0)"
TR_URL = "https://portal.registryagency.bg/CR/api/Deeds/{eik}"
VIES_URL = "https://ec.europa.eu/taxation_customs/vies/rest-api/check-vat-number"


def _http_json(url, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={
        "User-Agent": UA, "Accept": "application/json", **({"Content-Type": "application/json"} if body else {})})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def _text(h):
    h = re.sub(r"<br\s*/?>|</p>|</div>", "\n", h or "", flags=re.I)
    return re.sub(r"[ \t]+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


def _walk_fields(node):
    if isinstance(node, dict):
        if "htmlData" in node or "nameCode" in node:
            yield node
        for v in node.values():
            yield from _walk_fields(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_fields(v)


def split_address(text):
    """'Населено място: гр. София, п.к. 1000, ж.к. ..., ул. ...' -> (град, адрес)."""
    t = " ".join((text or "").split())
    city = ""
    m = re.search(r"Населено място:\s*(?:гр\.|с\.)?\s*([^,]+)", t)
    if m:
        city = m.group(1).strip()
        rest = t[m.end():]
    else:
        m = re.search(r"\b(?:гр\.|с\.|GR\.|S\.)\s*([А-Яа-яA-Za-z \-]+?)(?:\s+\d{4})?(?=,|$)", t)
        if m:
            city = m.group(1).strip()
            rest = t[m.end():]
        else:
            rest = t
    rest = re.sub(r"Държава:[^,]*,?|Област:[^,]*,?|Община:[^,]*,?|п\.к\.\s*\d+,?|Телефон:.*|Адрес на електронна поща:.*|Е-mail:.*", "", rest)
    addr = ", ".join(p.strip() for p in rest.split(",") if p.strip())
    return city.title() if city.isupper() else city, addr


def from_registry(eik):
    data = _http_json(TR_URL.format(eik=eik))
    name = data.get("fullName") or data.get("companyFullName") or data.get("companyName") or ""
    city = address = mol = ""
    managers = []
    for f in _walk_fields(data):
        code = str(f.get("nameCode") or f.get("fieldIdent") or "")
        txt = _text(f.get("htmlData") or "")
        if not txt:
            continue
        if not address and ("Населено място" in txt or re.search(r"CR_F_5(_|$)", code)):
            city, address = split_address(txt)
        elif re.search(r"CR_F_(7|10|11|12)(_|$)", code):
            first = txt.split("\n")[0].split(",")[0].strip()
            if first and not first[0].isdigit():
                managers.append(first)
        elif not name and re.search(r"CR_F_2(_|$)", code):
            name = txt
    mol = managers[0] if managers else ""
    if not name:
        return None
    return {"name": name.strip(), "eik": eik, "city": city, "address": address, "mol": mol, "source": "Търговски регистър"}


def from_vies(eik):
    data = _http_json(VIES_URL, {"countryCode": "BG", "vatNumber": eik})
    valid = data.get("valid", data.get("isValid"))
    if not valid:
        return {"vat_valid": False}
    name = (data.get("name") or "").strip()
    city, address = split_address(data.get("address") or "")
    return {"vat_valid": True, "vat_no": f"BG{eik}", "name": "" if name == "---" else name,
            "city": city, "address": address if address != "---" else "", "eik": eik, "source": "VIES"}


def lookup(eik: str, use_cache=True) -> dict:
    eik = re.sub(r"\D", "", eik or "")
    if len(eik) not in (9, 10, 13):
        return {"ok": False, "error": "ЕИК трябва да е 9 или 13 цифри (ЕГН – 10)."}
    if len(eik) == 10:
        return {"ok": False, "error": "За физически лица (ЕГН) няма публичен регистър."}
    con = db.connect()
    try:
        if use_cache:
            row = con.execute("SELECT data, fetched_at FROM lookup_cache WHERE eik = ?", (eik,)).fetchone()
            if row and time.time() - row["fetched_at"] < CACHE_TTL:
                return {**json.loads(row["data"]), "cached": True}
        result, errors = {}, []
        try:
            r = from_registry(eik)
            if r:
                result.update(r)
        except Exception as e:  # мрежа / промяна в структурата
            errors.append(f"Търговски регистър: {type(e).__name__}")
        try:
            v = from_vies(eik)
            if v.get("vat_valid"):
                result["vat_no"] = v["vat_no"]
                for k in ("name", "city", "address"):
                    if not result.get(k) and v.get(k):
                        result[k] = v[k]
                result.setdefault("source", "VIES")
                if result["source"] != "VIES":
                    result["source"] += " + VIES"
            elif "vat_valid" in v:
                result.setdefault("vat_no", "")
        except Exception as e:
            errors.append(f"VIES: {type(e).__name__}")
        if result.get("name"):
            out = {"ok": True, "eik": eik, "vat_no": "", "mol": "", "city": "", "address": "", **result}
            con.execute("INSERT OR REPLACE INTO lookup_cache VALUES (?,?,?)", (eik, json.dumps(out, ensure_ascii=False), time.time()))
            con.commit()
            return out
        return {"ok": False, "error": "Няма намерена фирма" + (f" ({'; '.join(errors)})" if errors else "."),
                "eik_valid": db.eik_valid(eik)}
    finally:
        con.close()
