"""Ценова листа от PDF (с текстов слой) -> таблица (колони по заглавния ред + редове) за импорта в каталога.

Общ подход, без шаблон за конкретен доставчик:
 1. на всяка страница се търси заглавният ред (Описание / Модел / Цена / Марка / Код ...);
 2. колоните се определят по вертикалните празни „канали“ между думите под заглавието;
 3. всеки артикул се закрепя за реда с цена; описанието (на много редове) е текстовият блок, който обхваща
    този ред; кратките колони (марка, модел) се събират от най-близките редове, вкл. пренесени модели („DS-2CE50-“ + „VPLSZE“);
 4. текстови блокове без цена с главни букви -> категория за следващите артикули; останалите (уводни текстове) се пропускат;
 5. снимките в реда на артикула се изрязват от страницата."""
import hashlib
import os
import re
import statistics
import subprocess
import tempfile

HEAD_WORDS = {
    "price": r"цена|price|ед\.?\s*цена|стойност|eur|€|лв|дилърска|препоръчителна|rrp|msrp|нето",
    "model": r"модел|model|код|code|артикул|sku|p/?n|part|каталожен|референция",
    "desc": r"описание|наименование|description|продукт|product|име|name",
    "brand": r"марка|brand|производител|manufacturer|vendor",
    "image": r"снимка|изображение|image|photo|фото|picture",
    "other": r"мярка|unit|наличност|stock|гаранция|warranty|категория|category|бр\.?|qty|кол",
}
PRICE_RX = re.compile(r"(?:€|EUR|лв\.?|BGN)?\s*-?\d[\d\s.,]*\d(?:\s*(?:€|EUR|лв\.?|BGN))?|(?:€|EUR|лв\.?|BGN)\s*\d+|\d+", re.I)


def _kind(text):
    t = text.lower()
    for k, rx in HEAD_WORDS.items():
        if re.search(rx, t):
            return k
    return None


def _lines(words, tol=2.5):
    """Групиране на думи по редове (top)."""
    out = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if out and abs(out[-1]["top"] - w["top"]) <= tol:
            out[-1]["words"].append(w)
            out[-1]["bottom"] = max(out[-1]["bottom"], w["bottom"])
        else:
            out.append({"top": w["top"], "bottom": w["bottom"], "words": [w]})
    for l in out:
        l["words"].sort(key=lambda w: w["x0"])
        l["text"] = " ".join(w["text"] for w in l["words"])
    return out


def _find_header(lines):
    for l in lines[:40]:
        groups = _label_groups(l["words"])
        kinds = [_kind(g["text"]) for g in groups]
        if sum(1 for k in kinds if k) >= 3 and ("price" in kinds or "model" in kinds):
            return l, groups
    return None, None


def _label_groups(words):
    """Съседни думи в заглавието с малък интервал -> един етикет („Цена без ДДС“)."""
    groups = []
    for w in words:
        if groups and w["x0"] - groups[-1]["x1"] < 6:
            groups[-1]["text"] += " " + w["text"]
            groups[-1]["x1"] = w["x1"]
        else:
            groups.append({"text": w["text"], "x0": w["x0"], "x1": w["x1"]})
    return groups


def _columns(labels, words, page_width):
    """Граница между два съседни етикета = най-празното вертикално място между тях (при равенство — най-близкото
    до следващия етикет, защото колоните обикновено са подравнени вляво под заглавието си)."""
    occ = [0] * (int(page_width) + 2)
    for w in words:
        for x in range(max(0, int(w["x0"])), min(len(occ), int(w["x1"]) + 1)):
            occ[x] += 1
    labels = sorted(labels, key=lambda l: l["x0"])
    cuts = []
    for l, r in zip(labels, labels[1:]):
        a, b = int(l["x1"]) + 1, int(r["x0"])
        if b - a < 2:
            cuts.append((l["x1"] + r["x0"]) / 2)
            continue
        seg = occ[a:b]
        m = min(seg)
        best, run_end = None, None
        for x in range(b - 1, a - 1, -1):  # отдясно наляво: първата серия с минимум
            if occ[x] <= m:
                if run_end is None:
                    run_end = x
                best = x
            elif run_end is not None:
                break
        cuts.append((best + run_end) / 2)
    bounds = [-1e9] + cuts + [1e9]
    cols = []
    for i, l in enumerate(labels):
        cols.append({"label": l["text"], "x0": bounds[i], "x1": bounds[i + 1], "kind": _kind(l["text"])})
    return cols


def _col_of(cols, w):
    cx = (w["x0"] + w["x1"]) / 2
    for i, c in enumerate(cols):
        if c["x0"] <= cx < c["x1"]:
            return i
    return None


def _is_price(text):
    t = text.strip()
    return bool(re.fullmatch(r"(?:€|EUR|лв\.?|BGN)?\s*\d{1,3}(?:[  .,]?\d{3})*(?:[.,]\d{1,2})?\s*(?:€|EUR|лв\.?|BGN)?", t, re.I)) \
        and any(ch.isdigit() for ch in t)


def _join(parts):
    out = ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if out and (out.endswith("-") or out.endswith("/") or p.startswith("-")):
            out += p
        else:
            out = (out + " " + p).strip()
    return out


def _short_cell(items, y, step):
    """Кратка клетка (марка, модел, код): редът най-близо до цената + пренесените му части („DS-2CE50-“ / „VPLSZE“)
    и съседни редове на същото ниво; описателен текст по-далеч от реда се пропуска."""
    if not items:
        return ""
    items = sorted(items)
    i = min(range(len(items)), key=lambda j: abs(items[j][0] - y))
    lo = hi = i
    # двуредови стойности, центрирани около реда с цената („DomeCam Mini“ / „76018.214.WH1“)
    if i > 0 and items[i - 1][0] < y < items[i][0] + 0.1 and y - items[i - 1][0] <= step * 0.9:
        lo = i - 1
    elif i < len(items) - 1 and items[i][0] - 0.1 < y < items[i + 1][0] and items[i + 1][0] - y <= step * 0.9:
        hi = i + 1
    while lo > 0 and (items[lo - 1][1].rstrip().endswith(("-", "/")) or items[lo][1].lstrip().startswith("-")) \
            and items[lo][0] - items[lo - 1][0] <= step * 1.5:
        lo -= 1
    while hi < len(items) - 1 and (items[hi][1].rstrip().endswith(("-", "/")) or items[hi + 1][1].lstrip().startswith("-")) \
            and items[hi + 1][0] - items[hi][0] <= step * 1.5:
        hi += 1
    return _join(t for _, t in items[lo:hi + 1])


def _upper_ratio(text):
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 6:
        return 0
    return sum(1 for c in letters if c.isupper()) / len(letters)


def parse(path, image_dir=None, image_url_prefix="/cimg/", progress=None):
    """Връща (заглавия, редове). Редовете са dict заглавие -> текст; добавя „Категория“ и „Снимка“ (ако има)."""
    import pdfplumber

    rows, head_order, category = [], [], ""
    have_images = False
    tmp = tempfile.mkdtemp()
    try:
        with pdfplumber.open(path) as pdf:
            n_pages = len(pdf.pages)
            last_cols = None
            for pi, page in enumerate(pdf.pages):
                if progress:
                    progress(pi + 1, n_pages)
                words = [w for w in page.extract_words(keep_blank_chars=False, extra_attrs=["upright", "size", "fontname"], x_tolerance=1.5)
                         if w.get("upright", True)]
                if not words:
                    continue
                lines = _lines(words)
                head, labels = _find_header(lines)
                if head:
                    body = [w for w in words if w["top"] > head["bottom"] + 1]
                    cols = _columns(labels, body, page.width)
                    last_cols = cols
                    top_limit = head["bottom"]
                elif last_cols:
                    cols, body, top_limit = last_cols, words, 0
                else:
                    continue
                for c in cols:
                    if c["label"] and c["label"] not in head_order and c["kind"] != "image":
                        head_order.append(c["label"])
                price_i = next((i for i, c in enumerate(cols) if c["kind"] == "price"), None)
                desc_i = next((i for i, c in enumerate(cols) if c["kind"] == "desc"), None)
                if desc_i is None:  # най-широката колона с текст
                    desc_i = max(range(len(cols)), key=lambda i: cols[i]["x1"] - cols[i]["x0"] if cols[i]["x1"] < 1e8 else 0)
                image_i = next((i for i, c in enumerate(cols) if c["kind"] == "image"), None)
                if price_i is None:
                    continue
                by_col = {}
                for w in body:
                    ci = _col_of(cols, w)
                    if ci is not None:
                        by_col.setdefault(ci, []).append(w)
                # котви: редове с цена
                anchors = []
                for l in _lines(by_col.get(price_i, [])):
                    if _is_price(l["text"]):
                        anchors.append({"y": (l["top"] + l["bottom"]) / 2, "price": l["text"], "top": l["top"], "bottom": l["bottom"]})
                if not anchors:
                    continue
                anchors.sort(key=lambda a: a["y"])
                mids = [-1e9] + [(anchors[k]["y"] + anchors[k + 1]["y"]) / 2 for k in range(len(anchors) - 1)] + [1e9]

                def nearest(y):
                    for k in range(len(anchors)):
                        if mids[k] <= y < mids[k + 1]:
                            return k
                    return None

                # описание: заглавни редове (различен шрифт/размер от основния текст или само главни букви) -> категория;
                # останалите редове -> блокове, които се закачат за цените в техния обхват; блоковете без цена се пропускат
                dws = by_col.get(desc_i, [])
                dlines = _lines(dws)
                gaps = [dlines[k + 1]["top"] - dlines[k]["top"] for k in range(len(dlines) - 1)]
                step = statistics.median(gaps) if gaps else 12
                fonts = {}
                for w in dws:
                    f = (w.get("fontname", ""), round(w.get("size", 0), 1))
                    fonts[f] = fonts.get(f, 0) + len(w["text"])
                body_font = max(fonts, key=fonts.get) if fonts else None

                def is_title(l):
                    if _upper_ratio(l["text"]) > 0.85 and len(l["words"]) >= 2:
                        return True
                    other = sum(len(w["text"]) for w in l["words"]
                                if (w.get("fontname", ""), round(w.get("size", 0), 1)) != body_font)
                    return body_font is not None and other > 0.7 * len(l["text"].replace(" ", "")) and _upper_ratio(l["text"]) > 0.4

                cat_marks, blocks = [], []
                for l in dlines:
                    if is_title(l):
                        if cat_marks and cat_marks[-1][2] and l["top"] - cat_marks[-1][1] <= step * 1.6:
                            cat_marks[-1][3] += " " + l["text"]
                            cat_marks[-1][1] = l["top"]
                        else:
                            cat_marks.append([l["top"], l["top"], True, l["text"]])
                        continue
                    if cat_marks:
                        cat_marks[-1][2] = False  # заглавието свърши
                    if blocks and l["top"] - blocks[-1][-1]["top"] <= step * 1.6:
                        blocks[-1].append(l)
                    else:
                        blocks.append([l])
                cat_marks = [(m[0], m[3]) for m in cat_marks]
                desc_of = {k: [] for k in range(len(anchors))}
                desc_top = {k: anchors[k]["top"] for k in range(len(anchors))}
                for b in blocks:
                    b_top, b_bot = b[0]["top"] - step * 0.6, b[-1]["bottom"] + step * 0.6
                    inside = [k for k, a in enumerate(anchors) if b_top <= a["y"] <= b_bot]
                    for l in (b if inside else []):
                        ly = (l["top"] + l["bottom"]) / 2
                        k = min(inside, key=lambda k: abs(anchors[k]["y"] - ly)) if len(inside) > 1 else inside[0]
                        desc_of[k].append(l["text"])
                        desc_top[k] = min(desc_top[k], l["top"])
                # останалите колони: думи към най-близката котва
                cells = {k: {} for k in range(len(anchors))}
                for ci, ws in by_col.items():
                    if ci in (desc_i, image_i):
                        continue
                    for l in _lines(ws):
                        y = (l["top"] + l["bottom"]) / 2
                        k = nearest(y)
                        if k is None or abs(anchors[k]["y"] - y) > step * 3:
                            continue
                        cells[k].setdefault(ci, []).append((y, l["text"]))
                # снимки
                imgs = {}
                if image_dir and page.images:
                    page_png = None
                    for im in page.images:
                        w_, h_ = im["x1"] - im["x0"], im["bottom"] - im["top"]
                        if w_ < 15 or h_ < 15 or im["top"] < top_limit:
                            continue
                        cx = (im["x0"] + im["x1"]) / 2
                        if image_i is not None and not (cols[image_i]["x0"] - 20 <= cx < cols[image_i]["x1"] + 20):
                            continue
                        k = nearest((im["top"] + im["bottom"]) / 2)
                        if k is None or (k in imgs and imgs[k]["area"] >= w_ * h_):
                            continue
                        if page_png is None:
                            base = os.path.join(tmp, f"p{pi + 1}")
                            subprocess.run(["pdftoppm", "-f", str(pi + 1), "-l", str(pi + 1), "-r", "200", "-png", "-singlefile", path, base],
                                           capture_output=True, timeout=120)
                            from PIL import Image
                            page_png = Image.open(base + ".png").convert("RGB")
                            sx, sy = page_png.width / float(page.width), page_png.height / float(page.height)
                        box = (int(im["x0"] * sx) + 2, int(im["top"] * sy) + 2, int(im["x1"] * sx) - 2, int(im["bottom"] * sy) - 2)  # без рамката на клетката
                        imgs[k] = {"area": w_ * h_, "crop": page_png.crop(box)}
                for k, a in enumerate(anchors):
                    row = {}
                    for ci, c in enumerate(cols):
                        if not c["label"] or ci == image_i:
                            continue
                        if ci == price_i:
                            row[c["label"]] = a["price"]
                        elif ci == desc_i:
                            row[c["label"]] = re.sub(r"\s+", " ", " ".join(desc_of[k])).strip()
                        else:
                            row[c["label"]] = _short_cell(cells[k].get(ci, []), a["y"], step)
                    for y, txt in cat_marks:
                        if y < desc_top[k] + 0.5:
                            category = re.sub(r"\s+", " ", txt).strip()
                    cat_marks = [m for m in cat_marks if m[0] >= desc_top[k] + 0.5]
                    row["Категория"] = category
                    if k in imgs:
                        crop = imgs[k]["crop"]
                        crop.thumbnail((400, 400))
                        from io import BytesIO
                        buf = BytesIO()
                        crop.save(buf, "PNG", optimize=True)
                        data = buf.getvalue()
                        name = hashlib.sha1(data).hexdigest()[:24] + ".png"
                        os.makedirs(image_dir, exist_ok=True)
                        with open(os.path.join(image_dir, name), "wb") as f:
                            f.write(data)
                        row["Снимка"] = image_url_prefix + name
                        have_images = True
                    if any(v for kk, v in row.items() if kk not in ("Категория", "Снимка") and kk != cols[price_i]["label"]):
                        rows.append(row)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    # марка, отпечатана веднъж за група (вариантите „Опция - ...“ под артикула): наследява се в същата категория
    brand_cols = [h for h in head_order if _kind(h) == "brand"]
    prev = {}
    for r in rows:
        for h in brand_cols:
            if r.get(h):
                prev[h] = (r["Категория"], r[h])
            elif h in prev and prev[h][0] == r["Категория"]:
                r[h] = prev[h][1]
    head = head_order + ["Категория"] + (["Снимка"] if have_images else [])
    return head, rows
