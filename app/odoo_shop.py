"""Синхронизация на ценова листа от B2B магазин на Odoo с партньорски вход (цени само за регистрирани партньори).

Стъпки: вход през /web/login (с csrf_token) -> обхождане на /shop/page/N -> от всяка продуктова карта:
име, модел ("Модел: ..."), цена (itemprop=price или oe_currency_value), валута, наличност, снимка, линк.
Марките се вземат от филтъра „Марка“ в магазина (обхождане на /shop?attrib=... за всяка марка).
Парсването е защитно — без официално API структурата може да се промени; тогава sync спира с ясна грешка."""
import http.cookiejar
import re
import time
import urllib.parse
import urllib.request

from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (X11; Linux x86_64) InvoiceApp/2.8 (+price sync)"
DELAY = 0.4          # секунди между заявките — да не натоварваме сайта
MAX_PAGES = 400
PPG = 100


class SyncError(RuntimeError):
    pass


class OdooShop:
    def __init__(self, base_url, login="", password="", progress=None):
        self.base = base_url.rstrip("/")
        self.login_name, self.password = login, password
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.op.addheaders = [("User-Agent", UA), ("Accept-Language", "bg,en;q=0.8")]
        self.progress = progress or (lambda msg: None)
        self.requests = 0

    # ---------- HTTP ----------
    def get(self, path, params=None):
        url = path if path.startswith("http") else self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        if self.requests:
            time.sleep(DELAY)
        self.requests += 1
        with self.op.open(url, timeout=30) as r:
            return r.geturl(), r.read().decode("utf-8", "replace")

    def post(self, path, data):
        if self.requests:
            time.sleep(DELAY)
        self.requests += 1
        body = urllib.parse.urlencode(data).encode()
        with self.op.open(self.base + path, data=body, timeout=30) as r:
            return r.geturl(), r.read().decode("utf-8", "replace")

    # ---------- вход ----------
    def do_login(self):
        if not self.login_name:
            return False
        _, html = self.get("/web/login")
        soup = BeautifulSoup(html, "html.parser")
        tok = soup.find("input", {"name": "csrf_token"})
        if not tok:
            raise SyncError("Страницата за вход не е разпозната (липсва csrf_token).")
        data = {"csrf_token": tok.get("value", ""), "login": self.login_name, "password": self.password, "redirect": ""}
        db_in = soup.find("input", {"name": "db"})
        if db_in and db_in.get("value"):
            data["db"] = db_in["value"]
        url, html = self.post("/web/login", data)
        if "/web/login" in url and re.search(r"alert-danger|Грешн|Wrong login|Invalid", html, re.I):
            raise SyncError("Грешно потребителско име или парола за B2B платформата.")
        return True

    def logged_in(self, html):
        return bool(re.search(r"/web/session/logout|o_logout|Изход", html)) and not re.search(r"Вход за да видите цената", html)

    # ---------- парсване ----------
    @staticmethod
    def parse_products(html, base):
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select("form.oe_product_cart, [itemtype$='schema.org/Product'], .oe_product")
        out, seen = [], set()
        card_ids = {id(c) for c in cards}
        for card in cards:
            # вложени елементи: вземаме най-външния контейнер с линк към продукт
            if card.find_parent(lambda t: id(t) in card_ids):
                continue
            link = card.find("a", href=re.compile(r"^/shop/(?!cart|category|page|wishlist|checkout|payment|address|confirm)[^?#]+"))
            if not link:
                continue
            href = link["href"].split("?")[0].split("#")[0]
            if href in seen:
                continue
            seen.add(href)
            name_el = card.find(attrs={"itemprop": "name"}) or card.select_one(".o_wsale_products_item_title, h6, h5, h3") or link
            name = (name_el.get("content") or name_el.get_text(" ", strip=True)) if name_el else ""
            name = re.sub(r"\s+", " ", name).strip()
            text = card.get_text(" ", strip=True)
            sub = card.select_one(".oe_subdescription, [itemprop=description], .o_wsale_product_description")
            src = sub.get_text(" ", strip=True) if sub else text
            m = re.search(r"(?:Модел|Model|Код|Арт\.?\s*№?)\s*:\s*([A-Za-z0-9][\w./+\-]*)", src)
            model = m.group(1).strip(" ,") if m else ""
            if not model:
                m = re.search(r"\[([^\]]+)\]", name)  # Odoo: "[CODE] Име"
                model = m.group(1).strip() if m else ""
            price = None
            pe = card.find(attrs={"itemprop": "price"})
            if pe:
                price = pe.get("content") or pe.get_text(strip=True)
            if not price:
                cv = card.select_one(".oe_currency_value")
                price = cv.get_text(strip=True) if cv else None
            cur_el = card.find(attrs={"itemprop": "priceCurrency"})
            currency = (cur_el.get("content") or cur_el.get_text(strip=True)) if cur_el else ("EUR" if "€" in text else ("BGN" if "лв" in text else ""))
            img = card.find("img")
            img_url = img.get("data-src") or img.get("src") if img else ""
            stock = ""
            sm = re.search(r"(В наличност|Няма наличност|Изчерпан[а-я]*|По заявка|Ограничена наличност|Очаква се[^.]*|\d+\s*бр\.? в наличност)", text, re.I)
            if sm:
                stock = sm.group(1)
            m_id = re.search(r"-(\d+)$", href)
            out.append({
                "name": name, "model": model, "price": price, "currency": (currency or "EUR").upper().replace("ЛВ", "BGN"),
                "url": urllib.parse.urljoin(base + "/", href), "image_url": urllib.parse.urljoin(base + "/", img_url) if img_url else "",
                "stock": stock, "ext_id": m_id.group(1) if m_id else href,
                "price_hidden": bool(re.search(r"Вход за да видите цената|Login to see", text, re.I)),
            })
        return out

    @staticmethod
    def parse_brand_filter(html):
        """Стойностите на филтъра „Марка“: [(име, име_на_параметъра, стойност)]."""
        soup = BeautifulSoup(html, "html.parser")
        out = []
        for inp in soup.select("input[type=checkbox][name='attrib'], input[type=checkbox][name='attribute_value'], "
                               "input[type=checkbox][name='attribute_values'], input[type=radio][name='attrib']"):
            title = ""
            for depth, anc in enumerate(inp.parents):
                if depth > 8 or anc.name in ("body", "html"):
                    break
                h = next((x for x in anc.find_all(["b", "strong", "h5", "h6", "legend", "button", "h4"])
                          if not x.find_parent("label")), None)
                if h:
                    title = h.get_text(" ", strip=True)
                    break
            if not re.search(r"марк|brand|производител", title, re.I):
                continue
            label = inp.find_next("label") if not (inp.parent and inp.parent.name == "label") else inp.parent
            lbl = (label.get_text(" ", strip=True) if label else "") or inp.get("title") or ""
            lbl = re.sub(r"\s*\(\d+\)\s*$", "", lbl).strip()
            if lbl:
                out.append((lbl, inp["name"], inp.get("value", "")))
        return out

    # ---------- обхождане ----------
    def crawl(self, start_path="/shop", params=None, label=""):
        items, seen_pages = {}, set()
        for page in range(1, MAX_PAGES + 1):
            path = start_path if page == 1 else f"{start_path.rstrip('/')}/page/{page}"
            url, html = self.get(path, dict(params or {}, ppg=PPG))
            prods = self.parse_products(html, self.base)
            sig = tuple(p["url"] for p in prods)
            if not prods or sig in seen_pages:
                break
            seen_pages.add(sig)
            new = 0
            for p in prods:
                if p["url"] not in items:
                    items[p["url"]] = p
                    new += 1
            self.progress(f"{label or 'Обхождане'}: стр. {page}, {len(items)} артикула")
            if not new or "/page/" not in html and page == 1 and len(prods) < PPG:
                break
        return items, html if page == 1 else None

    def sync(self, categories=None):
        """Връща списък от артикули за catalog.upsert_items."""
        logged = self.do_login()
        _, first_html = self.get("/shop")
        if logged and not self.logged_in(first_html):
            raise SyncError("Входът мина, но магазинът не показва цени — проверете дали акаунтът е партньорски.")
        starts = [c.strip() for c in (categories or "").replace("\n", ",").split(",") if c.strip()] or ["/shop"]
        all_items = {}
        for st in starts:
            path = urllib.parse.urlparse(st).path if st.startswith("http") else st
            got, _ = self.crawl(path, label=path)
            all_items.update(got)
        if not all_items:
            raise SyncError("Не са намерени продукти — структурата на магазина може да се е променила.")
        priced = [p for p in all_items.values() if p["price"] and not p["price_hidden"]]
        if not priced:
            raise SyncError("Продуктите са без цени (вход за партньори е нужен или не е успешен).")
        # марки чрез филтъра
        brands = self.parse_brand_filter(first_html)
        brand_of = {}
        for i, (bname, pname, pval) in enumerate(brands):
            self.progress(f"Марки: {bname} ({i + 1}/{len(brands)})")
            for st in starts:
                path = urllib.parse.urlparse(st).path if st.startswith("http") else st
                got, _ = self.crawl(path, {pname: pval}, label=f"Марка {bname}")
                for u in got:
                    brand_of.setdefault(u, bname)
        from catalog import money_in
        out = []
        for u, p in all_items.items():
            cost = money_in(p["price"]) if p["price"] and not p["price_hidden"] else None
            if cost is None:
                continue
            out.append({"brand": brand_of.get(u, ""), "model": p["model"], "name": p["name"], "description": "",
                        "cost": cost, "currency": p["currency"], "stock": p["stock"], "url": p["url"],
                        "image_url": p["image_url"], "ext_id": p["ext_id"]})
        return out


def test_connection(base_url, login, password):
    shop = OdooShop(base_url, login, password)
    shop.do_login()
    _, html = shop.get("/shop", {"ppg": 12})
    prods = shop.parse_products(html, shop.base)
    priced = [p for p in prods if p["price"] and not p["price_hidden"]]
    brands = shop.parse_brand_filter(html)
    return {"logged_in": shop.logged_in(html), "products": len(prods), "priced": len(priced),
            "brands": [b[0] for b in brands][:30], "sample": priced[:3] or prods[:3]}
