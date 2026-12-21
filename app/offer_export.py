"""Оферта като PDF (в стила на избрания шаблон на фирмата) и като Excel с формули."""
import io
from decimal import Decimal, ROUND_HALF_UP

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import catalog
from pdf import GREY, PAGE_W, Theme, _logo, _tint, d_bg, esc, logo_box, logo_path, money, qty_fmt, uprice


def _no(n):
    return f"{int(n):04d}"


def _gross(v, rate):
    return (Decimal(v) * (Decimal(100) + Decimal(rate)) / Decimal(100)).quantize(Decimal("0.01"), ROUND_HALF_UP)


def _paras(th, text):
    return [Paragraph(esc(line) or "&nbsp;", th.n) for line in (text or "").split("\n")]


# =====================================================================
# PDF
# =====================================================================
def pdf(o, res, s) -> bytes:
    th = Theme(s.get("pdf_template"), s.get("pdf_accent"))
    accent = th.accent if th.name == "modern" else colors.black
    cur = o.get("currency") or "EUR"
    vat_prices = bool(o.get("show_vat_prices"))
    items = [l for l in res["lines"] if l.get("kind", "item") == "item"]
    imgs = {}
    if o.get("show_images"):
        for l in items:
            if l.get("image_url") and l["image_url"] not in imgs:
                imgs[l["image_url"]] = catalog.cached_image(l["image_url"])
    show_img = any(imgs.values())
    show_brand = any(l.get("brand") for l in items)
    show_disc = any(l.get("discount") for l in items)
    show_unit = any((l.get("unit") or "бр.") != "бр." for l in items)

    story = []
    # --- шапка ---
    logo = _logo(logo_path(s), *logo_box(s))
    left = logo or Paragraph(f"<b>{esc(s.get('company_name'))}</b>",
                             ParagraphStyle("cn", parent=th.n, fontSize=13, leading=16, textColor=accent))
    right = [Paragraph("ОФЕРТА", ParagraphStyle("t", fontName="DVB", fontSize=20, leading=23, alignment=TA_RIGHT, textColor=accent)),
             Paragraph(f"№ {_no(o['number'])} / {d_bg(o['offer_date'])}", ParagraphStyle("nm", parent=th.r, fontSize=10, leading=13))]
    if o.get("valid_until"):
        right.append(Paragraph(f"Валидна до: <b>{d_bg(o['valid_until'])}</b>", th.r))
    left_w = max(PAGE_W * 0.5, (logo.drawWidth + 3 * mm) if logo else 0)
    t = Table([[left, right]], colWidths=[left_w, PAGE_W - left_w])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                           ("LINEBELOW", (0, 0), (-1, 0), 2 if th.name == "modern" else 0.8, accent), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story += [t, Spacer(1, 5 * mm)]

    # --- страни ---
    def party(title, rows):
        out = [Paragraph(f"<b>{title}</b>", th.label if th.name == "modern" else th.small)]
        for i, (lbl, v) in enumerate(rows):
            if v:
                out.append(Paragraph(f"<b>{esc(v)}</b>" if i == 0 else f"{lbl}{esc(v)}", th.n))
        return out
    to = party("ДО", [("", o.get("p_name")), ("ЕИК: ", o.get("p_eik")), ("", ", ".join(x for x in (o.get("p_city"), o.get("p_address")) if x)),
                      ("Лице за контакт: ", o.get("p_mol")), ("Тел.: ", o.get("p_phone")), ("", o.get("p_email"))])
    fr = party("ОТ", [("", s.get("company_name")), ("ЕИК: ", s.get("company_eik")),
                      ("", ", ".join(x for x in (s.get("company_city"), s.get("company_address")) if x)),
                      ("Изготвил: ", o.get("prepared_by")), ("Тел.: ", s.get("company_phone")), ("", s.get("company_email"))])
    pt = Table([[to, fr]], colWidths=[PAGE_W / 2 - 3 * mm, PAGE_W / 2 - 3 * mm], spaceBefore=0)
    pst = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 6), ("TOPPADDING", (0, 0), (-1, -1), 5),
           ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]
    if th.name == "modern":
        pst += [("BACKGROUND", (0, 0), (-1, -1), _tint(th.accent, 0.94))]
    else:
        pst += [("BOX", (0, 0), (0, 0), 0.5, colors.HexColor("#bbbbbb")), ("BOX", (1, 0), (1, 0), 0.5, colors.HexColor("#bbbbbb"))]
    pt.setStyle(TableStyle(pst))
    story += [pt, Spacer(1, 5 * mm)]

    if o.get("title"):
        story += [Paragraph(f"<b>{esc(o['title'])}</b>", ParagraphStyle("tt", parent=th.n, fontSize=th.fs + 3, leading=th.fs + 6)), Spacer(1, 2 * mm)]
    if o.get("intro"):
        story += _paras(th, o["intro"]) + [Spacer(1, 3 * mm)]

    # --- таблица ---
    cols = [("№", 7 * mm, "c")]
    if show_img:
        cols.append(("", 16 * mm, "img"))
    # ширината на марка/модел следва съдържанието (дълги кодове като „DS-2CE50DF3T-VPLSZE“ да не се чупят)
    from reportlab.pdfbase.pdfmetrics import stringWidth
    pad = 6 * mm
    if show_brand:
        bw = max([stringWidth(l.get("brand") or "", "DV", th.fs) for l in items] + [0]) + pad
        cols.append(("Марка", min(max(bw, 16 * mm), 26 * mm), "brand"))
    mw = max([stringWidth(l.get("model") or "", "DVB", th.fs) for l in items] + [0]) + pad
    cols.append(("Модел", min(max(mw, 22 * mm), 44 * mm), "model"))
    cols.append(("Описание", 0, "name"))
    cols.append(("Кол.", 17 * mm if show_unit else 12 * mm, "qty"))
    cols.append(("Ед. цена" + (" с ДДС" if vat_prices else ""), 20 * mm, "price"))
    if show_disc:
        cols.append(("Отст.", 13 * mm, "disc"))
    cols.append(("Общо" + (" с ДДС" if vat_prices else ""), 22 * mm, "amount"))
    fixed = sum(w for _, w, _ in cols)
    # описанието запазва поне 48 мм: при много колони първо се свива моделът, после марката (текстът им се пренася)
    for key, floor in (("model", 22 * mm), ("brand", 20 * mm)):
        short = 48 * mm - (PAGE_W - fixed)
        if short <= 0:
            break
        i = next((j for j, c in enumerate(cols) if c[2] == key), None)
        if i is not None:
            cut = min(short, cols[i][1] - floor)
            cols[i] = (cols[i][0], cols[i][1] - cut, key)
            fixed -= cut
    widths = [w or (PAGE_W - fixed) for _, w, _ in cols]
    hs = ParagraphStyle("hs", parent=th.head_white if th.name == "modern" else th.b, fontSize=th.fs - 0.5, leading=th.fs + 1.5)
    data = [[Paragraph(h, hs) for h, _, _ in cols]]
    style = [("FONTNAME", (0, 0), (-1, -1), "DV"), ("FONTSIZE", (0, 0), (-1, -1), th.fs), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
    num_cols = [i for i, (_, _, k) in enumerate(cols) if k in ("qty", "price", "disc", "amount")]
    for ci in num_cols:
        style.append(("ALIGN", (ci, 1), (ci, -1), "RIGHT"))
    n = 0
    opt_style = ParagraphStyle("opt", parent=th.n, textColor=GREY)
    for l in res["lines"]:
        r = len(data)
        kind = l.get("kind", "item")
        if kind == "section":
            data.append([Paragraph(f"<b>{esc(l['name'])}</b>", ParagraphStyle("sec", parent=th.n, fontSize=th.fs + 1, textColor=accent))]
                        + [""] * (len(cols) - 1))
            style += [("SPAN", (0, r), (-1, r)), ("BACKGROUND", (0, r), (-1, r), _tint(th.accent, 0.9) if th.name == "modern" else colors.HexColor("#f0f0f0")),
                      ("TOPPADDING", (0, r), (-1, r), 5)]
            continue
        if kind == "note":
            data.append([Paragraph(f"<i>{esc(l['name'])}</i>", th.small)] + [""] * (len(cols) - 1))
            style.append(("SPAN", (0, r), (-1, r)))
            continue
        n += 1
        opt = bool(l.get("optional"))
        ps = opt_style if opt else th.n
        price, amount = l["price"], l["amount"]
        if vat_prices:
            price, amount = _gross(price, l["vat_rate"]), _gross(amount, l["vat_rate"])
        row = []
        for _, _, k in cols:
            if k == "c":
                row.append(str(n))
            elif k == "img":
                p = imgs.get(l.get("image_url"))
                if p:
                    im = _logo(p, 14 * mm, 14 * mm)
                    row.append(im or "")
                else:
                    row.append("")
            elif k == "brand":
                row.append(Paragraph(esc(l.get("brand")), ps))
            elif k == "model":
                row.append(Paragraph(f"<b>{esc(l.get('model'))}</b>" if not opt else esc(l.get("model")), ps))
            elif k == "name":
                row.append(Paragraph(esc(l.get("name")) + (" <i>(по избор)</i>" if opt else ""), ps))
            elif k == "unit":
                row.append(Paragraph(esc(l.get("unit")), ps))
            elif k == "qty":
                row.append(qty_fmt(l["qty"]) + (f" {l.get('unit')}" if show_unit and l.get("unit") else ""))
            elif k == "price":
                row.append(uprice(price))
            elif k == "disc":
                row.append(f"{qty_fmt(l['discount'])}%" if l["discount"] else "")
            elif k == "amount":
                row.append(money(amount))
        data.append(row)
        if opt:
            style.append(("TEXTCOLOR", (0, r), (-1, r), GREY))
    t = Table(data, colWidths=widths, repeatRows=1)
    if th.name == "modern":
        style += [("BACKGROUND", (0, 0), (-1, 0), th.accent), ("LINEBELOW", (0, 1), (-1, -1), 0.3, colors.HexColor("#dddddd")),
                  ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
    elif th.name == "compact":
        style += [("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.black), ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.HexColor("#cccccc")),
                  ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5)]
    else:
        style += [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e4e4e4")), ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#aaaaaa"))]
    t.setStyle(TableStyle(style))
    story += [t, Spacer(1, 3 * mm)]

    # --- суми ---
    rows = []
    if res["discount"]:
        rows.append(["Сума:", f"{money(res['subtotal'])} {cur}"])
        rows.append([f"Отстъпка {qty_fmt(res['discount'])}%:", f"−{money(res['discount_amount'])} {cur}"])
    rows.append(["Общо без ДДС:", f"{money(res['base'])} {cur}"])
    for tr in res["totals"]:
        rows.append([f"ДДС {qty_fmt(tr['rate'])}%:", f"{money(tr['vat'])} {cur}"])
    gst = ParagraphStyle("g", parent=th.r, fontName="DVB", fontSize=th.fs + 2, leading=th.fs + 5,
                         textColor=colors.white if th.name == "modern" else colors.black)
    rows.append([Paragraph("Обща сума с ДДС:", gst), Paragraph(f"{money(res['total'])} {cur}", gst)])
    tt = Table(rows, colWidths=[50 * mm, 36 * mm], hAlign="RIGHT")
    tst = [("FONTNAME", (0, 0), (-1, -1), "DV"), ("FONTSIZE", (0, 0), (-1, -1), th.fs + 0.5), ("ALIGN", (0, 0), (-1, -1), "RIGHT")]
    tst += ([("BACKGROUND", (0, -1), (-1, -1), th.accent), ("TOPPADDING", (0, -1), (-1, -1), 5), ("BOTTOMPADDING", (0, -1), (-1, -1), 5)]
            if th.name == "modern" else [("LINEABOVE", (0, -1), (-1, -1), 0.8, colors.black)])
    tt.setStyle(TableStyle(tst))
    story.append(KeepTogether(tt))
    if res["optional_total"]:
        story += [Spacer(1, 1.5 * mm), Paragraph(f"Позициите „по избор“ ({money(res['optional_total'])} {cur} без ДДС) не са включени в общата сума.", th.small)]

    if o.get("terms"):
        story += [Spacer(1, 5 * mm), Paragraph("<b>Условия</b>", th.n), Spacer(1, 1 * mm)] + _paras(th, o["terms"])
    if o.get("note"):
        story += [Spacer(1, 3 * mm)] + _paras(th, o["note"])
    story += [Spacer(1, 8 * mm), Paragraph(f"Изготвил: {esc(o.get('prepared_by'))}", th.n)]
    contact = " · ".join(x for x in (s.get("company_phone"), s.get("company_email")) if x)
    if contact:
        story.append(Paragraph(esc(contact), th.small))

    footer = (s.get("pdf_footer") or "").strip()

    def on_page(canv, d):
        canv.saveState()
        canv.setFont("DV", 7)
        canv.setFillColor(GREY)
        canv.drawString(15 * mm, 8 * mm, f"Оферта № {_no(o['number'])}")
        if footer:
            canv.drawCentredString(A4[0] / 2, 8 * mm, footer[:150])
        canv.drawRightString(A4[0] - 15 * mm, 8 * mm, f"стр. {d.page}")
        canv.restoreState()

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=12 * mm, bottomMargin=16 * mm,
                      title=f"Оферта {_no(o['number'])}", author=s.get("company_name", "")).build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()


# =====================================================================
# Excel
# =====================================================================
def xlsx(o, res, s) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    cur = o.get("currency") or "EUR"
    accent = (s.get("pdf_accent") or "#1f5fae").lstrip("#") if s.get("pdf_template") == "modern" else "444444"
    items = [l for l in res["lines"] if l.get("kind", "item") == "item"]
    show_img = bool(o.get("show_images")) and any(l.get("image_url") for l in items)

    wb = Workbook()
    ws = wb.active
    ws.title = f"Оферта {_no(o['number'])}"
    thin = Side(style="thin", color="BBBBBB")
    bold = Font(bold=True)
    money_fmt = '#,##0.00 "' + ("€" if cur == "EUR" else "лв.") + '"'

    # колони: A №, B снимка?, C марка, D модел, E описание, F мярка, G кол., H ед. цена, I отст. %, J общо, K ДДС % (скрита), L включено (скрита)
    heads = ["№", "Снимка", "Марка", "Модел", "Описание", "Мярка", "Кол.", f"Ед. цена ({cur})", "Отст. %", f"Общо ({cur})", "ДДС %", "Вкл."]
    widths = [5, 11, 14, 22, 50, 9, 8, 14, 9, 15, 7, 6]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    if not show_img:
        ws.column_dimensions["B"].hidden = True
    ws.column_dimensions["K"].hidden = True
    ws.column_dimensions["L"].hidden = True

    ws["A1"] = s.get("company_name", "")
    ws["A1"].font = Font(bold=True, size=14, color=accent)
    ws["A2"] = " · ".join(x for x in (f"ЕИК {s['company_eik']}" if s.get("company_eik") else "", s.get("company_address"), s.get("company_phone"),
                                      s.get("company_email")) if x)
    ws["H1"] = f"ОФЕРТА № {_no(o['number'])}"
    ws["H1"].font = Font(bold=True, size=14, color=accent)
    ws["H2"] = f"Дата: {d_bg(o['offer_date'])}" + (f"   Валидна до: {d_bg(o['valid_until'])}" if o.get("valid_until") else "")
    ws["A4"] = "До:"
    ws["A4"].font = bold
    ws["C4"] = o.get("p_name", "")
    ws["C4"].font = bold
    ws["C5"] = " · ".join(x for x in (f"ЕИК {o['p_eik']}" if o.get("p_eik") else "", o.get("p_city"), o.get("p_address"),
                                      o.get("p_mol"), o.get("p_phone"), o.get("p_email")) if x)
    r = 7
    if o.get("title"):
        ws.cell(r, 1, o["title"]).font = Font(bold=True, size=12)
        r += 1
    if o.get("intro"):
        ws.cell(r, 1, o["intro"]).alignment = Alignment(wrap_text=True, vertical="top")
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=10)
        ws.row_dimensions[r].height = 15 * max(1, o["intro"].count("\n") + 1 + len(o["intro"]) // 120)
        r += 2
    head_row = r
    for i, h in enumerate(heads, 1):
        c = ws.cell(r, i, h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=accent)
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.freeze_panes = ws.cell(r + 1, 1)
    r += 1
    first, n = r, 0
    for l in res["lines"]:
        kind = l.get("kind", "item")
        if kind in ("section", "note"):
            c = ws.cell(r, 3, l["name"])
            c.font = Font(bold=True, color=accent, size=12) if kind == "section" else Font(italic=True, color="666666")
            if kind == "section":
                for col in range(1, 11):
                    ws.cell(r, col).fill = PatternFill("solid", fgColor="EEF2F7")
                ws.row_dimensions[r].height = 20
            ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=10)
            c.alignment = Alignment(vertical="center")
            r += 1
            continue
        n += 1
        opt = bool(l.get("optional"))
        vals = [n, None, l.get("brand") or "", l.get("model") or "", (l.get("name") or "") + (" (по избор)" if opt else ""),
                l.get("unit") or "бр.", float(l["qty"]), float(l["price"]), float(l["discount"]) / 100 if l["discount"] else 0]
        for i, v in enumerate(vals, 1):
            if v is not None:
                ws.cell(r, i, v)
        ws.cell(r, 10, f"=ROUND(G{r}*H{r}*(1-I{r}),2)")
        ws.cell(r, 11, float(l["vat_rate"]))
        ws.cell(r, 12, 0 if opt else 1)
        ws.cell(r, 5).alignment = Alignment(wrap_text=True, vertical="center")
        ws.cell(r, 8).number_format = ws.cell(r, 10).number_format = money_fmt
        ws.cell(r, 9).number_format = '0%;-0%;""'
        for col in range(1, 11):
            ws.cell(r, col).border = Border(bottom=thin)
            if col != 5:
                ws.cell(r, col).alignment = Alignment(vertical="center", horizontal=ws.cell(r, col).alignment.horizontal)
            if opt:
                ws.cell(r, col).font = Font(color="888888", italic=True)
        if show_img:
            p = catalog.cached_image(l.get("image_url"))
            if p:
                from openpyxl.drawing.image import Image as XImage
                im = XImage(p)
                k = 52 / max(im.width, im.height)
                im.width, im.height = int(im.width * k), int(im.height * k)
                from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
                from openpyxl.drawing.xdr import XDRPositiveSize2D
                from openpyxl.utils.units import pixels_to_EMU
                im.anchor = OneCellAnchor(_from=AnchorMarker(col=1, colOff=pixels_to_EMU(8), row=r - 1, rowOff=pixels_to_EMU(6)),
                                          ext=XDRPositiveSize2D(pixels_to_EMU(im.width), pixels_to_EMU(im.height)))
                ws.add_image(im)
                ws.row_dimensions[r].height = 48
        r += 1
    last = r - 1
    r += 1
    rng = lambda col: f"{col}{first}:{col}{max(last, first)}"
    disc = float(res["discount"]) / 100
    lbl_col, val_col = 6, 10

    def total_row(label, formula, fmt=money_fmt, b=False):
        nonlocal r
        ws.cell(r, lbl_col, label).font = Font(bold=b)
        ws.cell(r, lbl_col).alignment = Alignment(horizontal="right")
        ws.merge_cells(start_row=r, start_column=lbl_col, end_row=r, end_column=8)
        c = ws.cell(r, val_col, formula)
        c.number_format = fmt
        c.font = Font(bold=b)
        r += 1
        return r - 1

    # закръгляне като в приложението: основата след отстъпката се закръгля, отстъпката е разликата, ДДС е от закръглената основа
    sub = total_row("Сума:", f"=SUMPRODUCT({rng('J')},{rng('L')})")
    d_row = total_row("Обща отстъпка:", f"=J{r + 1}-J{sub}")
    ws.cell(d_row, 9, disc).number_format = "0%"
    base = total_row("Общо без ДДС:", f"=ROUND(J{sub}*(1-I{d_row}),2)")
    rates = {str(t["rate"]) for t in res["totals"]}
    vat = total_row("ДДС:", f"=ROUND(J{base}*{rates.pop()}/100,2)" if len(rates) == 1 else
                    f"=ROUND(SUMPRODUCT({rng('J')},{rng('K')},{rng('L')})/100*(1-I{d_row}),2)")
    total_row("Обща сума с ДДС:", f"=J{base}+J{vat}", b=True)
    if res["optional_total"]:
        ws.cell(r, 1, "Позициите „по избор“ не са включени в общата сума.").font = Font(italic=True, color="888888")
        r += 1
    r += 1
    if o.get("terms"):
        ws.cell(r, 1, "Условия").font = bold
        r += 1
        for line in o["terms"].split("\n"):
            ws.cell(r, 1, line)
            r += 1
    if o.get("note"):
        r += 1
        ws.cell(r, 1, o["note"])
        r += 1
    r += 1
    ws.cell(r, 1, f"Изготвил: {o.get('prepared_by') or ''}")
    # текст от потребителя/ценовата листа, започващ с „=“, openpyxl записва като формула (напр. =HYPERLINK) —
    # формули има само в колона J (сумите); всичко друго остава текст
    for row in ws.iter_rows():
        for cell in row:
            if cell.data_type == "f" and cell.column != val_col:
                cell.data_type = "s"
    ws.print_title_rows = f"{head_row}:{head_row}"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
