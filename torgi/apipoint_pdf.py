"""PDF-отчёт «История автомобиля по VIN» из данных apipoint.ru — по разделам отчёта Дрома:
сводка; данные по ПТС; владельцы со сроками; ограничения, розыск, залог, лизинг; ДТП; такси, каршеринг,
отзывные кампании; пробег с графиком и техосмотры; таможня, ЭПТС, утильсбор; расшифровка VIN;
объявления и торги по банкротству; фото по госномеру; хронология; чего в отчёте нет и где проверить.
"""
import io
import os
import re
from datetime import datetime, timedelta
from xml.sax.saxutils import escape

import requests
from reportlab.graphics.charts.lineplots import LinePlot
from reportlab.graphics.shapes import Drawing, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

FONTS = [("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
         ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf")]
_URL = re.compile(r"https://[^\s'\"<>]+")


def _a(url, text):
    """Ссылка в PDF только на обычный https-адрес; кавычки и разметка внутри href не пропускаются."""
    url = str(url or "")
    if not _URL.fullmatch(url):
        return text
    return f"<a href='{escape(url, {chr(39): '&#39;', chr(34): '&quot;'})}' color='#2563eb'>{text}</a>"


GREEN, RED, GREY, INK = colors.HexColor("#1a9b4b"), colors.HexColor("#d83a2e"), colors.HexColor("#6b7280"), colors.HexColor("#111827")
MAX_IMG = 3_000_000


def _fonts():
    for reg, bold in FONTS:
        if os.path.exists(reg) and os.path.exists(bold):
            pdfmetrics.registerFont(TTFont("R", reg))
            pdfmetrics.registerFont(TTFont("B", bold))
            return True
    return False


DEADLINE = [0.0]       # общий срок на загрузку всех картинок отчёта (time.monotonic)


def _img(url, w, h):
    """Картинка по проверенной ссылке → Image или None. Перенаправления проверяются тем же списком сайтов,
    размер ограничен до распаковки, на все картинки отчёта — общий предел времени."""
    import time
    from urllib.parse import urljoin
    import apipoint
    import avtovincod
    from PIL import Image as PILImage
    if time.monotonic() > DEADLINE[0]:
        return None
    try:
        for _ in range(3):                       # не больше 3 перенаправлений, каждое — проверяется заново
            if not (apipoint.PHOTO.fullmatch(url) or apipoint.NOMEROGRAM.fullmatch(url) or avtovincod.photo_ok(url)):
                return None
            r = requests.get(url, timeout=(5, 10), stream=True, allow_redirects=False,
                             headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"})
            if r.is_redirect:
                url = urljoin(url, r.headers.get("location", ""))
                r.close()
                continue
            break
        else:
            return None
        if not r.ok or not r.headers.get("content-type", "").startswith("image"):
            return None
        if int(r.headers.get("content-length") or 0) > MAX_IMG:
            return None
        buf = bytearray()
        for chunk in r.iter_content(64 * 1024, decode_unicode=False):
            buf += chunk
            if len(buf) > MAX_IMG or time.monotonic() > DEADLINE[0]:
                return None
        PILImage.MAX_IMAGE_PIXELS = 40_000_000
        with PILImage.open(io.BytesIO(bytes(buf))) as pim:
            if pim.width * pim.height > 40_000_000:
                return None
            # уменьшаем до размера в отчёте (×3 для чёткости при печати) — иначе PDF весит десятки мегабайт
            px = int(max(w, h) / mm * 12)
            small = pim.convert("RGB")
            small.thumbnail((px, px))
            out = io.BytesIO()
            small.save(out, "JPEG", quality=72, optimize=True)
        im = Image(io.BytesIO(out.getvalue()))
        k = min(w / im.imageWidth, h / im.imageHeight)
        im.drawWidth, im.drawHeight = im.imageWidth * k, im.imageHeight * k
        return im
    except Exception:  # noqa: BLE001 — битая картинка не должна ломать отчёт
        return None


def _km(x):
    return f"{x:,} км".replace(",", " ")


def _dur(a, b):
    """Срок владения «7 лет, 11 месяцев и 2 дня» (как у Дрома)."""
    b = b or datetime.now()
    if not a or b < a:
        return ""
    y, m, d = b.year - a.year, b.month - a.month, b.day - a.day
    if d < 0:
        m -= 1
        prev = (b.replace(day=1) - timedelta(days=1))
        d += prev.day
    if m < 0:
        y -= 1
        m += 12

    def w(n, one, few, many):
        return f"{n} " + (one if n % 10 == 1 and n % 100 != 11 else few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many)
    parts = [w(y, "год", "года", "лет") if y else "", w(m, "месяц", "месяца", "месяцев") if m else "", w(d, "день", "дня", "дней") if d else ""]
    parts = [x for x in parts if x]
    return " и ".join([", ".join(parts[:-1]), parts[-1]]) if len(parts) > 1 else (parts[0] if parts else "меньше дня")


def _d(x):
    return f"{x:%d.%m.%Y}" if isinstance(x, datetime) else str(x or "")


def _iso(s):
    try:
        dt = datetime.fromisoformat(str(s)[:10])
        return dt if dt.year >= 1950 else None      # 0001-01-01 = «по настоящее время»
    except ValueError:
        return None


def build(v, f, lot_url=None):
    """bytes PDF или None (нет шрифта с кириллицей)."""
    if not _fonts():
        return None
    import time
    import apipoint
    groups = apipoint.offer_groups(f["offers"])
    DEADLINE[0] = time.monotonic() + 60       # картинки — не дольше минуты на весь отчёт
    st = {
        "h1": ParagraphStyle("h1", fontName="B", fontSize=17, leading=21, textColor=INK),
        "sub": ParagraphStyle("sub", fontName="R", fontSize=9.5, leading=13, textColor=GREY),
        "h2": ParagraphStyle("h2", fontName="B", fontSize=13, leading=17, textColor=INK, spaceBefore=12, spaceAfter=4),
        "p": ParagraphStyle("p", fontName="R", fontSize=9.5, leading=13, textColor=INK),
        "note": ParagraphStyle("note", fontName="R", fontSize=8, leading=10.5, textColor=GREY),
        "ok": ParagraphStyle("ok", fontName="R", fontSize=10.5, leading=15, textColor=GREEN),
        "bad": ParagraphStyle("bad", fontName="B", fontSize=10.5, leading=15, textColor=RED),
        "warn": ParagraphStyle("warn", fontName="B", fontSize=10.5, leading=15, textColor=colors.HexColor("#b45309")),
        "na": ParagraphStyle("na", fontName="R", fontSize=10.5, leading=15, textColor=GREY),
    }
    e = escape
    P = lambda t, s="p": Paragraph(t, st[s])
    H = lambda t: P(e(t), "h2")
    NOTE = lambda t: P(e(t), "note")
    grid = TableStyle([("FONTNAME", (0, 0), (-1, -1), "R"), ("FONTSIZE", (0, 0), (-1, -1), 9),
                       ("TEXTCOLOR", (0, 0), (-1, -1), INK), ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#e5e7eb")),
                       ("VALIGN", (0, 0), (-1, -1), "TOP"), ("FONTNAME", (0, 0), (-1, 0), "B")])

    def table(head, rows, widths):
        t = Table([head] + [[P(e(str(c))) if isinstance(c, str) and len(c) > 25 else c for c in r] for r in rows], colWidths=[w * mm for w in widths])
        t.setStyle(grid)
        return t

    def kv(d):
        t = Table([[P(e(k), "note"), P(e(str(x)))] for k, x in d.items() if x not in (None, "")], colWidths=[55 * mm, 115 * mm])
        t.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#e5e7eb"))]))
        return t

    def status(text, s):
        return P(f"<font size=14>•</font>&nbsp;&nbsp;{e(text)}", s)

    veh = f.get("vehicle") or {}
    pts = f.get("pts") or {}
    dec = f.get("decode") or {}
    model = pts.get("Марка, модель") or veh.get("Марка, модель") or dec.get("Модель") or ""
    year = pts.get("Год выпуска") or veh.get("Год выпуска") or ""
    name = v.get("name") if v.get("name") and not str(v["name"]).startswith("http") else (f"{model}, {year}" if model else "Автомобиль")
    out = [P(f"Отчёт об истории: {e(str(name))}", "h1"),
           P(f"Сформирован {datetime.now():%d.%m.%Y} по VIN: <b>{e(v.get('vin') or '')}</b> · лот №{v['n']}"
             + (" · " + _a(lot_url, "страница торгов") if _URL.fullmatch(str(lot_url or "")) else ""), "sub")]

    owners = f.get("owner_periods") or [{"who": a, "from": _iso(b) or b, "to": _iso(c) if c else None, "region": "", "op": ""}
                                        for a, b, c in f.get("owners") or []]
    hist = f["history"]
    km = f.get("mileage") or (hist[-1][1] if hist else None)
    active_pledges = [p for p in f.get("pledges") or [] if not p["removed"]]
    bids = f.get("bids") or []

    # ---------------- сводка
    rows = []
    rows.append((f"{len(owners)} владел{'ец' if len(owners) == 1 else 'ьца' if 2 <= len(owners) <= 4 else 'ьцев'} по ПТС",
                 "ok" if len(owners) <= 3 else "warn") if owners else ("Владельцы: нет данных", "na"))
    rows.append((f"Обнаружены ограничения: {len(f['restriction_list']) or 'есть'}", "bad") if f.get("restrictions") is True
                else ("Ограничений не обнаружено" + apipoint.asof_text(f.get("restr_asof")),
                      "warn" if apipoint.is_old(f.get("restr_asof")) else "ok") if f.get("restrictions") is False else ("Ограничения: нет данных", "na"))
    rows.append(("Числится в розыске!", "bad") if f.get("wanted") is True else ("Не числится в розыске", "ok") if f.get("wanted") is False
                else ("Розыск: нет данных", "na"))
    rows.append(("Числится в залоге", "bad") if f["zalog"] is True else ("Не числится в залоге", "ok") if f["zalog"] is False
                else ("Залог не проверен: источник не ответил", "warn"))
    if f.get("leasing"):
        rows.append((f"Лизинг: записей {len(f['leasing'])}", "warn"))
    rows.append((f"Обнаружено ДТП: {len(f['dtp'])}", "bad") if f["dtp"] else ("ДТП есть, подробностей источник не дал", "bad") if f.get("dtp_has")
                else ("ДТП в базе ГИБДД не найдены", "ok") if f.get("dtp_live")
                else ("ДТП не найдены, но база неполная: проверьте на гибдд.рф", "warn") if f["dtp_known"]
                else ("ДТП не проверены: источник не ответил", "warn"))
    if f.get("repairs"):
        rows.append((f"Расчётов стоимости ремонта: {len(f['repairs'])}", "bad"))
    elif f.get("damage_known"):
        rows.append(("Расчётов ремонта от страховых не найдено", "ok"))
    if f.get("damage"):
        rows.append((f"Повреждения и выплаты вне ГИБДД: {len(f['damage'])}", "bad"))
    if f.get("euro"):
        rows.append((f"ДТП по европротоколу: {len(f['euro'])}", "bad"))
    elif f.get("euro_known"):
        rows.append(("Европротоколов не найдено", "ok"))
    if f.get("courts"):
        rows.append((f"Решений арбитражных судов: {len(f['courts'])}", "warn"))
    elif f.get("courts_known"):
        rows.append(("Арбитражных дел по VIN не найдено", "ok"))
    if f.get("taxi") is not None:
        rows.append(("Использовался в такси", "bad") if f["taxi"]["found"] else ("Лицензий такси не обнаружено", "ok"))
    if f.get("carsharing") is not None:
        rows.append(("Использовался в каршеринге", "bad") if f["carsharing"]["used"] else ("Не использовался в каршеринге", "ok"))
    if f.get("recalls_known"):
        rows.append((f"Отзывных кампаний: {len(f['recalls'])}", "warn") if f["recalls"] else ("Отзывных кампаний не обнаружено", "ok"))
    if f["rollback"]:
        rows.append(("Возможна скрутка пробега", "bad"))
    rows.append((f"Записей о пробеге: {len(apipoint.hist_groups(hist))}", "ok") if hist else ("Нет записей о пробеге", "na"))
    rows.append((f"Обнаружено техосмотров: {len(f['to_cards'] or f['to'])}", "ok") if (f.get("to_cards") or f.get("to"))
                else ("Техосмотры не обнаружены", "na") if f.get("to_known") else ("Техосмотры: нет данных", "na"))
    rows.append((f"Объявлений о продаже: {len(groups)}", "ok") if f["offers"] else ("Объявления о продаже не найдены", "na"))
    if bids:
        failed = sum(1 for b in bids if b.get("failed"))
        rows.append((f"Торги по банкротству: {len(bids)}" + (f", не состоялись: {failed}" if failed else ""), "warn"))
    summary = Table([[status(t, s)] for t, s in rows], colWidths=[170 * mm])
    summary.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f3f4f6")),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 10), ("TOPPADDING", (0, 0), (-1, -1), 2),
                                 ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
    out += [Spacer(1, 6), H("Сводные данные"), summary]

    # ---------------- данные по ПТС
    data = {"VIN": v.get("vin"), "Госномер": (f.get("plate") or "") + (f" (на {f['plate_asof']:%d.%m.%Y})" if f.get("plate") and f.get("plate_asof") else ""), "ПТС": pts.get("ПТС"), "СТС": pts.get("СТС"), "Номер двигателя": pts.get("Номер двигателя"),
            "Номер кузова": pts.get("Номер кузова") or veh.get("Номер кузова"), "Марка, модель": model,
            "Страна сборки": dec.get("Страна сборки"), "Год": year,
            "Тип ТС": pts.get("Тип ТС") or veh.get("Тип ТС"), "Категория": veh.get("Категория"),
            "Двигатель": pts.get("Двигатель") or veh.get("Двигатель"),
            "Мощность, л.с.": pts.get("Мощность, л.с.") or veh.get("Мощность, л.с."),
            "Объём, см³": pts.get("Объём двигателя, см³") or veh.get("Объём двигателя, см³"),
            "Коробка": pts.get("Коробка") or veh.get("Коробка"), "Привод": pts.get("Привод") or veh.get("Привод"),
            "Цвет": pts.get("Цвет") or veh.get("Цвет"), "Экологический класс": veh.get("Экологический класс"),
            "Статус регистрации": veh.get("Статус регистрации"), "Последнее рег. действие": veh.get("Последнее рег. действие"),
            "Утильсбор": veh.get("Утильсбор")}
    out += [H("Данные по ПТС"), kv({k: x for k, x in data.items() if x and str(x).lower() not in ("не определено",)}),
            NOTE("При осмотре сверьте VIN, номер двигателя и кузова в документах и на автомобиле.")]

    # ---------------- владельцы
    if owners:
        # срок — сумма периодов владения: время между снятием с учёта и новой постановкой не считаем
        first = datetime.now() - sum((((o["to"] if isinstance(o["to"], datetime) else datetime.now()) - o["from"])
                                      for o in owners if isinstance(o["from"], datetime)), timedelta())
        first = first if any(isinstance(o["from"], datetime) for o in owners) else None
        out.append(H(f"Владельцы по ПТС: {len(owners)}"))
        if first:
            out.append(P(f"Общий срок эксплуатации: <b>{e(_dur(first, None))}</b>"))
        out.append(table(["Владелец", "Период", "Срок", "Регион" if any(o.get("region") for o in owners) else "Примечание"],
                         [[o["who"], f"{_d(o['from'])} – {_d(o['to']) if o['to'] else 'н.в.'}",
                           _dur(o["from"], o["to"]) if isinstance(o["from"], datetime) else "", o.get("region") or o.get("op") or ""] for o in owners],
                         [38, 45, 45, 42]))
        out.append(NOTE("Сведения о периодах владения предоставляются ГИБДД."
                        + (f" В базе {f['reg_periods']} периода(-ов) регистрации; идущие встык у того же типа владельца объединены — "
                           "обычно это замена номера или документов, а не новый владелец." if (f.get("reg_periods") or 0) > len(owners) else "")))

    # ---------------- ограничения, розыск, залог, лизинг
    out.append(H("Ограничения, розыск, залог, лизинг"))
    if f.get("restrictions") is True:
        out.append(status("Есть ограничения на регистрационные действия", "bad"))
        for r in f["restriction_list"][:8]:
            if isinstance(r, dict):
                bits = [str(r[k]) for k in ("date", "dateogr", "type", "ogrkod", "divType", "divtype", "region", "regname", "osnOgr")
                        if r.get(k) not in (None, "")]
                out.append(P("— " + e(", ".join(bits)[:300])))
        if f.get("ip_numbers"):
            out.append(P("Исполнительные производства: " + e(", ".join(f["ip_numbers"][:10]))))
        out.append(NOTE("У банкротных лотов ограничения обычно снимают по заявлению управляющего после торгов."))
    elif f.get("restrictions") is False:
        out.append(status("Нет ограничений на регистрацию" + apipoint.asof_text(f.get("restr_asof")),
                          "warn" if apipoint.is_old(f.get("restr_asof")) else "ok"))
    else:
        out.append(status("Ограничения: нет данных", "na"))
    out.append(status("Числится в розыске!", "bad") if f.get("wanted") is True else status("Не в розыске", "ok")
               if f.get("wanted") is False else status("Розыск: нет данных", "na"))
    if f["zalog"] is True or active_pledges:
        out.append(status("Автомобиль в залоге", "bad"))
        for z in active_pledges[:4]:
            out.append(P(f"Дата: {e(_d(z['date']))} · Залогодержатель: <b>{e(z['pledgee'] or '?')}</b>" + (f" · № {e(z['number'])}" if z.get("number") else "")))
        out.append(NOTE("У банкротных лотов залог обычно снимается после торгов — уточните у организатора."))
    elif f["zalog"] is False:
        out.append(status("Не в залоге", "ok"))
    else:
        out.append(status("Залог не проверен: источник не ответил", "warn"))
        out.append(P("Проверьте по VIN: <a href='https://www.reestr-zalogov.ru/search' color='#2563eb'>reestr-zalogov.ru</a> (бесплатно)"))
    old = [z for z in f.get("pledges") or [] if z["removed"]]
    if old:
        out.append(NOTE("Снятые залоги: " + "; ".join(f"{_d(z['date'])} {z['pledgee']}" for z in old[:4])))
    if f.get("leasing"):
        out.append(status(f"Лизинг: договоров на Федресурсе — {len(f['leasing'])}", "warn"))
        for x in f["leasing"][:4]:
            link = " · " + _a(x["link"], "сообщение") if _URL.fullmatch(str(x.get("link") or "")) else ""
            out.append(P(f"{e(_d(x['date']))} — {e(x['who'] or '?')}{link}"))
    elif f.get("leasing_known"):
        out.append(status("Лизинг не обнаружен", "ok"))
    else:
        out.append(status("Лизинг: не проверено", "na"))

    # ---------------- ДТП
    out.append(H(f"ДТП по данным ГИБДД: {len(f['dtp'])}" if f["dtp"] else "ДТП"))
    if f["dtp"] and any(a.get("damage") for a in f["dtp"]):
        out.append(table(["Дата и время", "Происшествие", "Место", "Повреждения"],
                         [[a["date"], P(e(a["type"] + (f" — {a['role'].lower()}" if a.get("role") else "")
                                          + (f", № {a['number']}" if a.get("number") else "")
                                          + "".join(f"; второй участник: {o}" for o in a.get("others") or [])
                                          + (f"; пострадавших: {a['injured']}" if a.get("injured") else "")
                                          + (f"; погибших: {a['deaths']}" if a.get("deaths") else ""))),
                           P(e(a["region"] or a.get("car") or "")), P(e(a.get("damage") or ""))] for a in f["dtp"]], [28, 50, 42, 50]))
    elif f["dtp"]:
        out.append(table(["Дата и время", "Тип происшествия", "Автомобиль", "Регион"],
                         [[a["date"], a["type"], a.get("car") or "", a["region"]] for a in f["dtp"]], [35, 50, 45, 40]))
    elif f.get("dtp_live"):
        out.append(status("ДТП в базе ГИБДД не найдены" + (f" (проверено {f['dtp_asof']:%d.%m.%Y})" if f.get("dtp_asof") else ""), "ok"))
    elif f.get("dtp_has"):
        out.append(status("ДТП есть, подробностей источник не дал", "bad"))
    elif f["dtp_known"]:
        out.append(status("ДТП не найдены, но база источника неполная" + apipoint.asof_text(f.get("dtp_asof")), "warn"))
    else:
        out.append(status("ДТП не проверены: источник не ответил", "warn"))
    if not f["dtp"] and not f.get("dtp_live"):
        out.append(P("Перед покупкой проверьте по VIN: <a href='https://xn--90adear.xn--p1ai/check/auto' color='#2563eb'>гибдд.рф/check/auto</a> (бесплатно)"))
    out.append(NOTE("Данные ГИБДД о ДТП — с 2015 года; если сотрудников ГИБДД не вызывали (европротокол), записи не будет."))

    # ---------------- расчёты ремонта, скрытые повреждения, европротоколы
    if f.get("repairs") or f.get("damage_known"):
        out.append(H(f"Расчёты стоимости ремонта: {len(f['repairs'])}" if f.get("repairs") else "Расчёты стоимости ремонта"))
        for r in f.get("repairs") or []:
            block = [P(f"<b>{e(_d(r['date']) or 'Дата не указана')}</b> · общая стоимость: <b>{e(r['total'] or 'не указана')}</b>")]
            parts = {"parts": "запчасти", "labor": "работы", "paint": "окраска"}
            if r.get("costs"):
                block.append(P(e("; ".join(f"{parts[k]}: {x}" for k, x in r["costs"].items()))))
            for name, items in r.get("works") or []:
                block.append(P(f"<b>{e(name or 'Работы')}</b><br/>" + "<br/>".join("— " + e(i) for i in items)))
            block.append(Spacer(1, 4))
            out.append(KeepTogether(block[:3]))
            out += block[3:]
        if not f.get("repairs"):
            out.append(status("Расчётов ремонта от страховых не найдено", "ok"))
        out.append(NOTE("Расчёт ремонта не означает, что ремонт сделан: это оценка эксперта по страховому случаю."))
    if f.get("damage"):
        out.append(H(f"Повреждения, страховые выплаты и аукционы: {len(f['damage'])}"))
        for x in f["damage"]:
            when = (f"{x['date']:%Y}" if x.get("year_only") else _d(x["date"])) if x["date"] else ""
            out.append(P(f"<b>{e(x['kind'])}</b> {e(when)}" + (f" — {e(x['text'])}" if x["text"] else "")))
            pics = [im for im in (_img(u, 40 * mm, 30 * mm) for u in x.get("photos") or []) if im][:4]
            if pics:
                out.append(Table([pics], colWidths=[42 * mm] * len(pics), hAlign="LEFT"))
    if f.get("euro") or f.get("euro_known"):
        out.append(H(f"ДТП по европротоколу: {len(f['euro'])}" if f.get("euro") else "ДТП по европротоколу"))
        if f.get("euro"):
            out.append(table(["Дата", "Страховая", "№ убытка"], [[_d(x["date"]), x["insurer"], x["case"]] for x in f["euro"]], [30, 100, 40]))
        else:
            out.append(status("Европротоколов не найдено", "ok"))

    # ---------------- такси, каршеринг, отзывные кампании
    out.append(H(("Такси" if f.get("src") == "avtovincod.ru" else "Такси и каршеринг") + (", отзывные кампании" if f.get("recalls_known") else "")))
    tx = f.get("taxi")
    if tx is None:
        out.append(status("Такси: не проверено" + ("" if f.get("plate") else " (госномер неизвестен)"), "na"))
    elif tx["found"]:
        out.append(status("Есть разрешение такси: " + ", ".join(tx["numbers"]) + (f" ({', '.join(tx['orgs'])})" if tx["orgs"] else ""), "bad"))
    else:
        out.append(status("Лицензий такси не обнаружено", "ok"))
    cs = f.get("carsharing")
    if cs is None and f.get("src") == "avtovincod.ru":
        pass
    else:
        out.append(status("Каршеринг: не проверено", "na") if cs is None else
                   status("Использовался в каршеринге" + (f": {cs['company']}" if cs["company"] else ""), "bad") if cs["used"]
                   else status("Не использовался в каршеринге", "ok"))
    if f.get("recalls"):
        out.append(status(f"Отзывные кампании: {len(f['recalls'])}", "warn"))
        for r in f["recalls"][:4]:
            out.append(P(f"{e(r['date'])} — {e(r['reasons'])}" + (f" <font color='#6b7280'>{e(r['what'])}</font>" if r["what"] else "")))
    elif f.get("recalls_known"):
        out.append(status("Отзывных кампаний не обнаружено", "ok"))

    # ---------------- суды и ОСАГО
    if f.get("courts") or f.get("courts_known"):
        out.append(H(f"Решения арбитражных судов: {len(f['courts'])}" if f.get("courts") else "Арбитражные суды"))
        for c in f.get("courts") or []:
            head = f"{c['type'] or 'Документ'} от {_d(c['date'])}" + (f" · дело {c['case']}" if c["case"] else "")
            out.append(P("<b>" + (_a(c["url"], e(head)) if c.get("url") else e(head)) + "</b>"
                         + (f"<br/>{e(c['what'])}" if c["what"] else "") + (f"<br/><font color='#6b7280'>{e(c['court'])}</font>" if c["court"] else "")))
        if not f.get("courts"):
            out.append(status("Дел, где упомянут VIN, не найдено", "ok"))
        out.append(NOTE("Поиск по VIN в картотеке арбитражных дел (kad.arbitr.ru). Дела о банкротстве владельца — повод узнать, "
                        "не оспорят ли сделку."))
    if f.get("osago_known"):
        out.append(H(f"Полисы ОСАГО: {len(f['osago'])}" if f.get("osago") else "Полисы ОСАГО"))
        if f.get("osago"):
            out.append(table(["Период", "Страховая, полис", "Госномер", "Водители"],
                             [[f"{_d(p['start'])} – {_d(p['end'])}" + (" (действует)" if p["active"] else ""),
                               P(e(p["company"] + (f", {p['number']}" if p["number"] else "") + (f" · {p['purpose'].lower()}" if p["purpose"] else ""))),
                               p["plate"], p["drivers"]] for p in f["osago"][:12]], [40, 70, 28, 32]))
            if any("такси" in (p["purpose"] or "").lower() for p in f["osago"]):
                out.append(status("Полис оформлялся с целью «такси»", "bad"))
        else:
            out.append(status("Полисов ОСАГО не найдено", "na"))
        out.append(NOTE("Сведения — АИС ОСАГО (РСА). Перерыв в страховании или полис без ограничений водителей — повод расспросить продавца."))

    # ---------------- пробег и техосмотры
    hg = apipoint.hist_groups(hist)
    out.append(H(f"Записи о пробеге: {len(hg)}" if hist else "Пробег"))
    if hist:
        if f["rollback"]:
            out.append(P("<font color='#d83a2e'><b>Возможна скрутка:</b></font> позже записан меньший пробег, чем раньше."))
        if v.get("mileage") and isinstance(v["mileage"], int) and v["mileage"] + 3000 < hist[-1][1]:
            out.append(P(f"<font color='#d83a2e'><b>В лоте пробег меньше:</b></font> {_km(v['mileage'])} против {_km(hist[-1][1])} на {hist[-1][0]:%d.%m.%Y}."))
        out.append(table(["Дата", "Пробег", "Источник"], [[f"{a:%d.%m.%Y}" + (f" – {b:%d.%m.%Y}" if b.date() != a.date() else ""), _km(k), s + (f" (записей: {n})" if n > 4 else "")]
                          for a, b, k, s, n in hg], [50, 40, 80]))
        if len({(d.date(), k) for d, k, _ in hist}) >= 2 and len({k for _, k, _ in hist}) >= 2:
            dr = Drawing(170 * mm, 55 * mm)
            lp = LinePlot()
            lp.x, lp.y, lp.width, lp.height = 30, 20, 170 * mm - 45, 55 * mm - 35
            lp.data = [[(d.year + (d.timetuple().tm_yday - 1) / 366, k / 1000) for d, k, _ in hist]]
            lp.lines[0].strokeColor, lp.lines[0].strokeWidth = colors.HexColor("#2563eb"), 1.5
            lp.xValueAxis.labelTextFormat = "%d"
            lp.xValueAxis.labels.fontName = lp.yValueAxis.labels.fontName = "R"
            lp.xValueAxis.labels.fontSize = lp.yValueAxis.labels.fontSize = 7
            lp.yValueAxis.valueMin = 0
            dr.add(lp)
            dr.add(String(0, 55 * mm - 10, "тыс. км", fontName="R", fontSize=7, fillColor=GREY))
            out.append(dr)
    elif km:
        out.append(P(f"Последний зафиксированный пробег: <b>{_km(km)}</b>."))
    else:
        out.append(status("Нет записей о пробеге", "na"))
    out.append(H(f"Техосмотры: {len(f['to_cards'])}" if f.get("to_cards") else "Техосмотры"))
    if f.get("to_cards"):
        out.append(table(["Дата", "Действительна до", "Пробег", "№ диагностической карты"],
                         [[_d(c["date"]), _d(c["until"]), _km(c["km"]) if c["km"] else "", c["num"]] for c in f["to_cards"]], [30, 35, 35, 70]))
    else:
        out.append(status("Техосмотры не обнаружены" if f.get("to_known") else "Техосмотры: нет данных", "na"))
    if f.get("to_from_cache"):
        out.append(P("<font color='#b45309'>Техосмотры взяты из сохранённой базы apipoint, свежие записи могут отсутствовать.</font>"))
    out.append(NOTE("С 1 марта 2022 года техосмотр для личных легковых машин нужен только при регистрационных действиях "
                    "для машин старше 4 лет. Сведения — ЕАИСТО ГИБДД."))

    # ---------------- таможня, ЭПТС, утильсбор
    out.append(H("Электронный ПТС" + (", таможня" if f.get("customs_known") else "")))
    if f.get("customs"):
        for c in f["customs"][:3]:
            out.append(status(f"Ввоз: {c['date']} {c['country']}".strip(), "warn"))
    elif f.get("customs_known"):
        out.append(status("Таможенная декларация не найдена", "ok"))
    ep = f.get("elpts")
    out.append(status("ЭПТС: нет данных", "na") if ep is None else
               status("Электронный ПТС: " + (ep["status"] or "найден") + (f" ({ep['type']})" if ep["type"] else ""), "ok") if ep["found"]
               else status("Электронный ПТС не найден", "ok"))
    if f.get("utilization"):
        for u in f["utilization"][:3]:
            out.append(P(f"Утильсбор: {e(u['date'])} {e(u['who'])}" + (f", оплата: {e(u['paid'])}" if u["paid"] else "")))
    elif f.get("utilization") == []:
        out.append(status("Записей об утильсборе нет", "ok"))

    # ---------------- расшифровка VIN
    if dec:
        out += [H("Расшифровка VIN"), kv({"VIN": v.get("vin"), **dec})]

    # ---------------- объявления и торги
    if f["offers"] or bids:
        out.append(H(f"Объявления о продаже и торги: {len(groups) + len(bids)}"))
    for b in bids:
        st_ = "не состоялись" if b.get("failed") else str(b.get("status") or "").lower()
        head = f"{_d(_iso(b.get('start')))} – {_d(_iso(b.get('finish')))} · торги по банкротству, {str(b.get('type') or '').lower()}, {st_}"
        link = " · " + _a(b["url"], e(b.get("number") or "Федресурс")) if _URL.fullmatch(str(b.get("url") or "")) else ""
        out.append(P("<b>" + e(head) + "</b>" + link + (f"<br/><font color='#6b7280'>{e(b.get('place') or '')}</font>" if b.get("place") else "")))
    for g in list(reversed(groups))[:6]:
        # в группе — снимки одного объявления: показываем последний, полнее всего заполненный и историю цены
        o = {**g[-1]}
        for k in ("descr", "images", "volume", "url"):
            o[k] = o.get(k) or next((x[k] for x in reversed(g) if x.get(k)), None)
        o["sold"] = any(x.get("sold") for x in g)
        o["damaged"] = any(x.get("damaged") for x in g)
        bits = [f"{o['date']:%d.%m.%Y}" if o["date"] else "", o["city"],
                f"{o['price']:,} ₽".replace(",", " ") if o["price"] else "", _km(o["km"]) if o["km"] else "",
                o.get("volume") or "", f"{o['hp']} л.с." if o.get("hp") else "", "продано" if o.get("sold") else ""]
        head = ", ".join(e(b) for b in bits if b) + (", <font color='#d83a2e'>битый</font>" if o.get("damaged") else "")
        if o["url"]:
            head = _a(o["url"], head)
        block = [P("<b>" + head + "</b>")]
        prices = []
        for x in g:
            if x["price"] and x["date"] and (not prices or prices[-1][1] != x["price"]):
                prices.append((x["date"], x["price"]))
        if len(prices) > 1:
            block.append(P("История цены: " + e(" → ".join(f"{d:%d.%m.%Y} {p:,} ₽".replace(",", " ") for d, p in prices))))
        if o.get("descr"):
            block.append(NOTE(o["descr"]))
        pics = [im for im in (_img(u, 40 * mm, 30 * mm) for u in o.get("images") or []) if im]
        if pics:
            block.append(Table([pics], colWidths=[42 * mm] * len(pics), hAlign="LEFT"))
        block.append(Spacer(1, 6))
        out.append(KeepTogether(block))
    if f["offers"] or bids:
        out.append(NOTE("Объявления ищутся по VIN и госномеру; если номер в объявлении скрыт, его не найти."))

    # ---------------- фото
    for title, urls in (("Фотографии из прошлых объявлений", f["photos"]),
                        (f"Фото с госномером {f.get('plate')} (Номерограм)", f.get("plate_photos") or [])):
        photos = [im for im in (_img(u, 55 * mm, 42 * mm) for u in urls[:9]) if im]
        if photos:
            out.append(H(title))
            rows_ = [photos[i:i + 3] for i in range(0, len(photos), 3)]
            rows_[-1] += [""] * (3 - len(rows_[-1]))
            out.append(Table(rows_, colWidths=[57 * mm] * 3, hAlign="LEFT"))

    # ---------------- хронология
    ev = []
    for i, o in enumerate(owners):
        if isinstance(o["from"], datetime):
            ev.append((o["from"], ("Первичная постановка на учёт" if i == 0 else "Смена владельца") + f" — {o['who'].lower()}"
                       + (f", {o['region']}" if o.get("region") else "")))
    for a in f["dtp"]:
        dt = apipoint_date(a["date"])
        if dt:
            ev.append((dt, f"ДТП: {a['type'].lower()}" + (f", {a['region']}" if a["region"] else "")))
    for c in f.get("to_cards") or []:
        ev.append((c["date"], "Техосмотр" + (f", пробег {_km(c['km'])}" if c["km"] else "")))
    for r in f.get("repairs") or []:
        if r["date"]:
            ev.append((r["date"], f"Расчёт ремонта: {r['total'] or 'сумма не указана'}"))
    for x in f.get("damage") or []:
        if x["date"]:
            ev.append((x["date"], x["kind"] + (f": {x['text']}" if x["text"] else "")))
    for x in f.get("euro") or []:
        if x["date"]:
            ev.append((x["date"], "ДТП по европротоколу" + (f", {x['insurer']}" if x["insurer"] else "")))
    for c in f.get("courts") or []:
        if c["date"]:
            ev.append((c["date"], f"Арбитражный суд: {c['what'] or c['type']}" + (f" (дело {c['case']})" if c["case"] else "")))
    for z in f.get("pledges") or []:
        if z["date"]:
            ev.append((z["date"], f"Залог: {z['pledgee'] or '?'}" + (" (снят)" if z["removed"] else "")))
    for x in f.get("leasing") or []:
        if x["date"]:
            ev.append((x["date"], f"Лизинг: {x['who'] or '?'}"))
    for g in groups:
        if g[0]["date"]:
            ps = [x["price"] for x in g if x["price"]]
            price = "" if not ps else f", {ps[0]:,} ₽".replace(",", " ") + (f" → {ps[-1]:,} ₽ (до {g[-1]['date']:%d.%m.%Y})".replace(",", " ") if ps[-1] != ps[0] else "")
            ev.append((g[0]["date"], "Объявление о продаже" + price + (f", {_km(g[-1]['km'])}" if g[-1]["km"] else "")))
    for b in bids:
        dt = _iso(b.get("start"))
        if dt:
            ev.append((dt, f"Торги по банкротству ({str(b.get('type') or '').lower()})"))
    if ev:
        ev.sort(key=lambda x: x[0])
        out += [H("История автомобиля"), table(["Дата", "Событие"], [[_d(d), t] for d, t in ev], [30, 140])]

    # ---------------- чего нет
    vin = v.get("vin") or ""
    if f.get("src") == "avtovincod.ru":
        miss = ["штрафы — по госномеру и СТС на Госуслугах", "сервисные ТО у дилеров — у официального дилера по VIN"]
        if not f.get("courts_known"):
            miss.insert(0, "арбитражные суды — <a href='https://kad.arbitr.ru/' color='#2563eb'>kad.arbitr.ru</a>")
        if not f.get("dtp_known"):
            miss.insert(0, "ДТП — <a href='https://xn--90adear.xn--p1ai/check/auto' color='#2563eb'>гибдд.рф/check/auto</a>")
        failed = [k for k, s_ in (f.get("sources") or {}).items() if s_ != "ok"]
        out += [H("Не входит в этот отчёт"), P("; ".join(miss) + "."),
                Spacer(1, 10),
                NOTE("Источники: avtovincod.ru (ГИБДД — регистрация, ограничения, розыск, ДТП; ЕАИСТО; реестр залогов ФНП; лизинг — Федресурс; "
                     "АИС ОСАГО; страховые расчёты ремонта; ФГИС «Такси»; ЭПТС; Росстандарт; картотека арбитражных дел; объявления; Номерограм)"
                     + ("; торги по банкротству — Федресурс" if bids else "") + f". VIN {vin}."
                     + (f" Не ответили разделы: {', '.join(failed)}." if failed else "")
                     + " Перед покупкой сверяйте VIN и документы с автомобилем.")]
    else:
        out += [H("Не входит в этот отчёт"),
                P("Арбитражные суды — <a href='https://kad.arbitr.ru/' color='#2563eb'>kad.arbitr.ru</a> (поиск по VIN или должнику); "
                  "ОСАГО — <a href='https://dkbm-web.autoins.ru/dkbm-web-1.0/policyInfo.htm' color='#2563eb'>РСА</a>; "
                  "штрафы — по госномеру и СТС на Госуслугах; расчёты ремонтов от страховых, сервисные ТО у дилеров и аварийные "
                  "аукционы есть только в платных отчётах (Дром, Автотека, Автокод)."),
                Spacer(1, 10),
                NOTE(f"Источники: apipoint.ru (ГИБДД, ЕАИСТО, реестр залогов, ФГИС «Такси», ЭПТС, объявления, Номерограм), "
                     f"лизинг и торги — Федресурс. VIN {vin}. Источники могут отдавать сохранённые ранее сведения; "
                     "перед покупкой сверяйте VIN и документы с автомобилем.")]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
                      title=f"Отчёт по VIN {vin}", author="torgi").build(out)
    return buf.getvalue()


def apipoint_date(s):
    import apipoint
    return apipoint._date(s)
