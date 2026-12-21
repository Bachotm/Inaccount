import io
import os
import re
from decimal import Decimal, ROUND_HALF_UP

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle)

import db
from db import calc_lines
from words import amount_in_words

FONT_DIRS = ["/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu"]


def _register_fonts():
    for d in FONT_DIRS:
        reg, bold = os.path.join(d, "DejaVuSans.ttf"), os.path.join(d, "DejaVuSans-Bold.ttf")
        if os.path.exists(reg):
            pdfmetrics.registerFont(TTFont("DV", reg))
            pdfmetrics.registerFont(TTFont("DVB", bold))
            pdfmetrics.registerFontFamily("DV", normal="DV", bold="DVB")
            return
    raise RuntimeError("Липсва шрифт DejaVuSans (нужен за кирилица)")


_register_fonts()

TITLES = {"invoice": "ФАКТУРА", "proforma": "ПРОФОРМА ФАКТУРА",
          "credit": "КРЕДИТНО ИЗВЕСТИЕ", "debit": "ДЕБИТНО ИЗВЕСТИЕ"}
TEMPLATES = {"classic": "Класически", "modern": "Модерен", "compact": "Компактен"}
GREY = colors.HexColor("#666666")
PAGE_W = A4[0] - 30 * mm  # ширина на съдържанието


def money(v) -> str:
    v = Decimal(str(v)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return f"{v:,.2f}".replace(",", " ")


def uprice(v) -> str:
    """Единична цена: 2 знака, или до 4, ако цената е по-точна (напр. нетна цена от въведена с ДДС)."""
    v = Decimal(str(v))
    if v == v.quantize(Decimal("0.01")):
        return money(v)
    return f"{v.quantize(Decimal('0.0001'), ROUND_HALF_UP):,.4f}".replace(",", " ").rstrip("0")


def qty_fmt(v) -> str:
    v = Decimal(v)
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    return s or "0"


def d_bg(iso: str) -> str:
    if not iso:
        return ""
    y, m, d = iso[:10].split("-")
    return f"{d}.{m}.{y}"


def esc(t):
    return str(t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _accent(hexval):
    return colors.HexColor(hexval) if re.fullmatch(r"#[0-9a-fA-F]{6}", hexval or "") else colors.HexColor("#1f5fae")


def _tint(c, f=0.88):
    return colors.Color(c.red + (1 - c.red) * f, c.green + (1 - c.green) * f, c.blue + (1 - c.blue) * f)


class Theme:
    def __init__(self, name, accent):
        self.name = name if name in TEMPLATES else "classic"
        self.accent = _accent(accent)
        compact = self.name == "compact"
        self.fs = 7.5 if compact else 8.5
        lead = self.fs + 2.5
        self.n = ParagraphStyle("n", fontName="DV", fontSize=self.fs, leading=lead)
        self.b = ParagraphStyle("b", parent=self.n, fontName="DVB")
        self.r = ParagraphStyle("r", parent=self.n, alignment=TA_RIGHT)
        self.small = ParagraphStyle("sm", parent=self.n, fontSize=self.fs - 1, leading=lead - 1, textColor=GREY)
        self.head_white = ParagraphStyle("hw", parent=self.b, textColor=colors.white)
        self.label = ParagraphStyle("lb", parent=self.b, fontSize=self.fs - 0.5,
                                    textColor=self.accent if self.name == "modern" else colors.black)


# размер на логото в документите: код -> (етикет, макс. ширина, макс. височина) в мм
LOGO_SIZES = {"s": ("Малко", 40, 14), "m": ("Средно", 55, 22), "l": ("Голямо", 80, 32), "xl": ("Много голямо", 110, 45)}


def logo_box(s):
    _, w, h = LOGO_SIZES.get((s or {}).get("logo_size") or "m", LOGO_SIZES["m"])
    return w * mm, h * mm


def _logo(path, max_w, max_h):
    if not path or not os.path.exists(path):
        return None
    try:
        iw, ih = ImageReader(path).getSize()
    except Exception:
        return None
    k = min(max_w / iw, max_h / ih)
    img = Image(path, width=iw * k, height=ih * k)
    img.hAlign = "LEFT"
    return img


def _party_paras(th, title, name, fields):
    out = [Paragraph(title.upper() if th.name == "modern" else f"<b>{title}</b>", th.label if th.name == "modern" else th.n),
           Paragraph(f"<b>{esc(name)}</b>", th.n)]
    for lbl, val in fields:
        if val:
            out.append(Paragraph(f"{lbl}: {esc(val)}", th.n))
    return out


def _header(th, doc, s, copy_label, logo_path):
    title = TITLES[doc["doc_type"]]
    num = f"№ {doc['number']} / {d_bg(doc['doc_date'])}"
    ref = (f"към фактура № {doc['ref_number']} / {d_bg(doc['ref_date'])}"
           if doc["doc_type"] in ("credit", "debit") and doc.get("ref_number") else "")
    if th.name == "modern":
        lw, lh = logo_box(s)
        logo = _logo(logo_path, lw, lh)
        left = logo or Paragraph(
            f"<b>{esc(s.get('company_name'))}</b>", ParagraphStyle("cn", parent=th.n, fontSize=13, leading=16, textColor=th.accent))
        left_w = max(PAGE_W * 0.45, (logo.drawWidth + 3 * mm) if logo else 0)
        right = [Paragraph(title, ParagraphStyle("t", fontName="DVB", fontSize=20, leading=23, alignment=TA_RIGHT, textColor=th.accent)),
                 Paragraph(num, ParagraphStyle("nm", parent=th.r, fontSize=10, leading=13)),
                 Paragraph(copy_label, ParagraphStyle("cp", parent=th.r, textColor=GREY))]
        if ref:
            right.append(Paragraph(ref, th.r))
        t = Table([[left, right]], colWidths=[left_w, PAGE_W - left_w])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                               ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("LINEBELOW", (0, 0), (-1, 0), 2, th.accent),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
        return [t, Spacer(1, 6 * mm)]
    if th.name == "compact":
        left = [Paragraph(f"<b>{title}</b> {num}", ParagraphStyle("t", fontName="DVB", fontSize=12, leading=15)),
                Paragraph(copy_label + (f" · {ref}" if ref else ""), th.small)]
        lw, lh = logo_box(s)
        logo = _logo(logo_path, lw, min(lh, 30 * mm))  # компактният шаблон пази място
        right_w = max(PAGE_W * 0.3, (logo.drawWidth + 2 * mm) if logo else 0)
        t = Table([[left, logo or ""]], colWidths=[PAGE_W - right_w, right_w])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                               ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.black)]))
        if logo:
            logo.hAlign = "RIGHT"
        return [t, Spacer(1, 3 * mm)]
    # classic
    st_title = ParagraphStyle("t", fontName="DVB", fontSize=20, leading=24, alignment=TA_CENTER)
    st_sub = ParagraphStyle("s", fontName="DV", fontSize=10, leading=13, alignment=TA_CENTER)
    block = [Paragraph(title, st_title), Paragraph(num, st_sub),
             Paragraph(copy_label, ParagraphStyle("c", parent=st_sub, fontName="DVB", fontSize=9, textColor=GREY))]
    if ref:
        block.append(Paragraph(ref, st_sub))
    lw, lh = logo_box(s)
    logo = _logo(logo_path, lw, lh)
    if logo and logo.drawWidth <= 55 * mm:  # отляво на заглавието (симетрично празно поле отдясно)
        side = max(45 * mm, logo.drawWidth + 4 * mm)
        t = Table([[logo, block, ""]], colWidths=[side, PAGE_W - 2 * side, side])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
        return [t, Spacer(1, 5 * mm)]
    if logo:  # голямо лого: центрирано над заглавието
        logo.hAlign = "CENTER"
        return [logo, Spacer(1, 3 * mm)] + block + [Spacer(1, 5 * mm)]
    return block + [Spacer(1, 5 * mm)]


def _parties(th, doc, s):
    recip = _party_paras(th, "Получател", doc["p_name"], [("ЕИК", doc["p_eik"]), ("ДДС №", doc["p_vat_no"]),
                         ("Град", doc["p_city"]), ("Адрес", doc["p_address"]), ("МОЛ", doc["p_mol"])])
    supp = _party_paras(th, "Доставчик", s.get("company_name"), [("ЕИК", s.get("company_eik")), ("ДДС №", s.get("company_vat_no")),
                        ("Град", s.get("company_city")), ("Адрес", s.get("company_address")), ("МОЛ", s.get("company_mol")),
                        ("Тел.", s.get("company_phone")), ("Email", s.get("company_email"))])
    if th.name == "compact":  # всяка страна в една клетка
        t = Table([[recip, supp]], colWidths=[PAGE_W / 2] * 2)
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                               ("LINEBELOW", (0, 0), (-1, 0), 0.4, colors.HexColor("#bbbbbb")), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        return [t, Spacer(1, 3 * mm)]
    n = max(len(recip), len(supp))
    recip += [""] * (n - len(recip))
    supp += [""] * (n - len(supp))
    w = (PAGE_W - 6 * mm) / 2
    t = Table([[r, "", sp] for r, sp in zip(recip, supp)], colWidths=[w, 6 * mm, w])
    style = [("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]
    if th.name == "classic":
        style += [("BOX", (0, 0), (0, -1), 0.6, colors.HexColor("#999999")), ("BOX", (2, 0), (2, -1), 0.6, colors.HexColor("#999999")),
                  ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#eeeeee")), ("BACKGROUND", (2, 0), (2, 0), colors.HexColor("#eeeeee"))]
    else:  # modern
        style += [("BACKGROUND", (0, 0), (0, -1), _tint(th.accent, 0.94)), ("BACKGROUND", (2, 0), (2, -1), _tint(th.accent, 0.94)),
                  ("LEFTPADDING", (0, 0), (-1, -1), 6), ("TOPPADDING", (0, 0), (-1, 0), 5), ("BOTTOMPADDING", (0, -1), (-1, -1), 5)]
    t.setStyle(TableStyle(style))
    return [t, Spacer(1, 5 * mm)]


def _lines_table(th, lines):
    head = ["№", "Наименование", "Мярка", "Кол.", "Ед. цена", "Отст.%", "ДДС%", "Стойност"]
    hs = th.head_white if th.name == "modern" else th.b
    data = [[Paragraph(h, hs) for h in head]]
    for i, ln in enumerate(lines, 1):
        price = uprice(ln["price"])
        data.append([str(i), Paragraph(esc(ln["name"]), th.n), Paragraph(esc(ln.get("unit")), th.n), qty_fmt(ln["qty"]), price,
                     qty_fmt(ln["discount"]) if ln["discount"] else "", qty_fmt(ln["vat_rate"]), money(ln["amount"])])
    t = Table(data, colWidths=[8 * mm, 66 * mm, 20 * mm, 16 * mm, 20 * mm, 14 * mm, 12 * mm, 24 * mm], repeatRows=1)
    st = [("FONTNAME", (0, 0), (-1, -1), "DV"), ("FONTSIZE", (0, 0), (-1, -1), th.fs),
          ("ALIGN", (3, 1), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
    if th.name == "classic":
        st += [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e4e4e4")), ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#aaaaaa"))]
    elif th.name == "modern":
        st += [("BACKGROUND", (0, 0), (-1, 0), th.accent), ("LINEBELOW", (0, 1), (-1, -1), 0.3, colors.HexColor("#dddddd")),
               ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
        st += [("BACKGROUND", (0, r), (-1, r), _tint(th.accent, 0.95)) for r in range(2, len(data), 2)]
    else:
        st += [("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.black), ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.HexColor("#cccccc")),
               ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]
    t.setStyle(TableStyle(st))
    return t


def _totals(th, doc, totals, base, vat, total, cur):
    rows = []
    for tr in totals:
        rows.append([f"Данъчна основа {qty_fmt(tr['rate'])}%:", f"{money(tr['base'])} {cur}"])
        rows.append([f"ДДС {qty_fmt(tr['rate'])}%:", f"{money(tr['vat'])} {cur}"])
    if len(totals) > 1:
        rows.append(["Обща данъчна основа:", f"{money(base)} {cur}"])
        rows.append(["Общо ДДС:", f"{money(vat)} {cur}"])
    label = "Обща сума:" if doc["doc_type"] == "credit" else "Сума за плащане:"
    gst = ParagraphStyle("g", parent=th.r, fontName="DVB", fontSize=th.fs + 1.5, leading=th.fs + 4,
                         textColor=colors.white if th.name == "modern" else colors.black)
    rows.append([Paragraph(label, gst), Paragraph(f"{money(total)} {cur}", gst)])
    t = Table(rows, colWidths=[48 * mm, 36 * mm], hAlign="RIGHT")
    st = [("FONTNAME", (0, 0), (-1, -1), "DV"), ("FONTSIZE", (0, 0), (-1, -1), th.fs + 0.5), ("ALIGN", (0, 0), (-1, -1), "RIGHT")]
    if th.name == "modern":
        st += [("BACKGROUND", (0, -1), (-1, -1), th.accent), ("TOPPADDING", (0, -1), (-1, -1), 5), ("BOTTOMPADDING", (0, -1), (-1, -1), 5)]
    else:
        st += [("LINEABOVE", (0, -1), (-1, -1), 0.8, colors.black)]
    t.setStyle(TableStyle(st))
    return t


def _doc_story(doc, lines_raw, s, copy_label, th, logo_path):
    lines, totals, base, vat, total = calc_lines(lines_raw, bool(doc.get("prices_with_vat")))
    cur = doc.get("currency") or "EUR"
    story = _header(th, doc, s, copy_label, logo_path) + _parties(th, doc, s)
    story += [_lines_table(th, lines), Spacer(1, 3 * mm), _totals(th, doc, totals, base, vat, total, cur), Spacer(1, 2 * mm),
              Paragraph(f"<b>Словом:</b> {amount_in_words(total, cur)}", th.n), Spacer(1, 4 * mm)]

    info = []
    if doc.get("tax_date") and doc["doc_type"] != "proforma":
        info.append(("Дата на данъчно събитие", d_bg(doc["tax_date"])))
    if doc.get("due_date"):
        info.append(("Срок за плащане", d_bg(doc["due_date"])))
    info.append(("Начин на плащане", doc.get("payment")))
    if doc.get("payment") and "банков" in doc["payment"].lower() and s.get("iban"):
        info += [("Банка", s.get("bank_name")), ("IBAN", s.get("iban")), ("BIC", s.get("bic"))]
    if doc.get("vat_reason") and (vat == 0 or any(tr["rate"] == 0 for tr in totals)):
        info.append(("Основание за неначисляване на ДДС", doc["vat_reason"]))
    info.append(("Място на сделката", doc.get("place")))
    it = Table([[Paragraph(esc(k) + ":", th.b), Paragraph(esc(v), th.n)] for k, v in info if v],
               colWidths=[60 * mm, PAGE_W - 60 * mm], hAlign="LEFT")
    it.setStyle(TableStyle([("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                            ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story.append(it)
    if doc.get("note"):
        story += [Spacer(1, 3 * mm), Paragraph("Забележка: " + esc(doc["note"]).replace("\n", "<br/>"), th.n)]

    sig = Table([[Paragraph(f"Получил: {esc(doc.get('received_by'))}", th.n), Paragraph(f"Съставил: {esc(doc.get('compiled_by'))}", th.n)],
                 [Paragraph("Подпис: ...........................", th.small), Paragraph("Подпис: ...........................", th.small)]],
                colWidths=[PAGE_W / 2] * 2)
    sig.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story += [Spacer(1, (6 if th.name == "compact" else 10) * mm), KeepTogether(sig), Spacer(1, 5 * mm),
              Paragraph("Съгласно чл. 7, ал. 1 от Закона за счетоводството и чл. 114, ал. 6 от ЗДДС "
                        "подписите и печатът не са задължителни реквизити на фактурата.", th.small)]
    return story


def logo_path(settings):
    rel = (settings.get("logo") or "").split("?")[0]
    if not rel or ".." in rel:
        return None
    p = os.path.join(db.DATA_DIR, rel)
    return p if os.path.exists(p) else None


def render_pdf(doc, lines_raw, settings, copies=("ОРИГИНАЛ",)) -> bytes:
    th = Theme(settings.get("pdf_template"), settings.get("pdf_accent"))
    footer = (settings.get("pdf_footer") or "").strip()
    lp = logo_path(settings)

    def on_page(canv, d):
        canv.saveState()
        canv.setFont("DV", 7)
        canv.setFillColor(GREY)
        if footer:
            canv.drawCentredString(A4[0] / 2, 8 * mm, footer[:180])
        canv.drawRightString(A4[0] - 15 * mm, 8 * mm, f"стр. {d.page}")
        if th.name == "modern":
            canv.setStrokeColor(th.accent)
            canv.setLineWidth(1)
            canv.line(15 * mm, 11 * mm, A4[0] - 15 * mm, 11 * mm)
        canv.restoreState()

    buf = io.BytesIO()
    pdf = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=12 * mm, bottomMargin=16 * mm,
                            title=f"{TITLES[doc['doc_type']]} {doc['number']}", author=settings.get("company_name", ""))
    story = []
    for i, c in enumerate(copies):
        if i:
            story.append(PageBreak())
        story += _doc_story(doc, lines_raw, settings, c, th, lp)
    pdf.build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()


SAMPLE_DOC = {"doc_type": "invoice", "number": "0000000123", "doc_date": "2026-11-05", "tax_date": "2026-11-05",
              "due_date": "2026-11-12", "p_name": "Примерен Клиент ООД", "p_eik": "131071587", "p_vat_no": "BG131071587",
              "p_mol": "Иван Иванов", "p_city": "Пловдив", "p_address": "бул. Марица 10", "payment": "Банков превод",
              "place": "София", "vat_reason": "", "note": "Това е примерен документ за преглед на шаблона.",
              "ref_number": "", "ref_date": "", "compiled_by": "", "received_by": "", "currency": "EUR"}
SAMPLE_LINES = [{"name": "Консултация", "unit": "ч.", "qty": "4", "price": "60", "discount": "0", "vat_rate": "20"},
                {"name": "Материали за монтаж", "unit": "к-т", "qty": "1", "price": "245.50", "discount": "5", "vat_rate": "20"},
                {"name": "Транспорт", "unit": "курс", "qty": "2", "price": "35", "discount": "0", "vat_rate": "20"}]
