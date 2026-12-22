"""Поиск по запросам: «/хочу BMW 2017-2022 3.0 дизель до 2 млн» → бот ведёт один список подходящих лотов
со всех площадок, которые собирает iMac (ЦДТ, МЭТС, НИС, ScanLot — через него ТоргГрупп, Альфалот и др.).

Данные — inbox/*/active.json (want_info в torgi_monitor.py): год, объём, топливо, цены, «битый».
Разбор запроса — parse(), проверка лота — match(), текст списка — list_text().
"""
import html
import re
from datetime import datetime, timedelta

import torgi_monitor as tm

FUELS = {"diesel": "дизель", "petrol": "бензин", "hybrid": "гибрид", "electric": "электро", "gas": "газ"}
GEARS = {"auto": "автомат", "manual": "механика"}
NEW_FOR = timedelta(hours=24)     # сколько лот помечен 🆕
NEAR = 1.1     # «в районе 2 млн» — до 2,2 млн


def parse(text):
    """Текст запроса → условия. None, если марку не узнали."""
    t = " " + text.lower().replace("ё", "е").replace("\xa0", " ") + " "
    t = re.sub(r"\bх(\d)", r"x\1", t)                       # «х5» кириллицей → x5
    q = {}
    # цена: «до 2 млн», «в районе 2 миллионов», «до 1 500 000», «до 900 тыс»
    m = re.search(r"(до|в районе|около|примерно|не дороже|бюджет)?\s*(\d+(?:[.,]\d+)?)\s*(млн|миллион\w*|м\b)", t) or \
        re.search(r"(до|в районе|около|примерно|не дороже|бюджет)?\s*(\d{2,4})\s*(тыс\w*|т\.?\s?р\.?|к\b)", t) or \
        re.search(r"(до|в районе|около|примерно|не дороже|бюджет)\s*(\d[\d\s]{4,9}\d)\s*(?:₽|руб\w*|р\b)?", t)
    if m:
        num = float(m.group(2).replace(",", ".").replace(" ", ""))
        unit = m.group(3) if m.lastindex >= 3 and m.group(3) else ""
        val = num * 1e6 if unit.startswith(("млн", "миллион", "м")) else num * 1e3 if unit else num
        q["price_max"] = int(val * (NEAR if (m.group(1) or "") in ("в районе", "около", "примерно") else 1))
        t = t[:m.start()] + " " + t[m.end():]
    # годы: «2017-2022», «с 2017 по 2022», «от 2017», «до 2022», «2018+»
    m = re.search(r"((?:19|20)\d\d)\s*(?:-|–|—|по|до)\s*((?:19|20)\d\d)", t)
    if m:
        q["year_min"], q["year_max"] = sorted((int(m.group(1)), int(m.group(2))))
        t = t[:m.start()] + " " + t[m.end():]
    else:
        m = re.search(r"(?:от|с|не старше)\s*((?:19|20)\d\d)|((?:19|20)\d\d)\s*\+", t)
        if m:
            q["year_min"] = int(m.group(1) or m.group(2))
            t = t[:m.start()] + " " + t[m.end():]
        m = re.search(r"до\s*((?:19|20)\d\d)", t)
        if m:
            q["year_max"] = int(m.group(1))
            t = t[:m.start()] + " " + t[m.end():]
        m = re.search(r"\b((?:19|20)\d\d)\b", t)
        if m and "year_min" not in q and "year_max" not in q:
            q["year_min"] = q["year_max"] = int(m.group(1))
            t = t[:m.start()] + " " + t[m.end():]
    # объём: «3.0», «3 л», «3 литра», «2.0-2.5»
    m = re.search(r"(\d[.,]\d)\s*(?:-|–)\s*(\d[.,]\d)", t)
    if m:
        q["vol_min"], q["vol_max"] = sorted((float(m.group(1).replace(",", ".")), float(m.group(2).replace(",", "."))))
        t = t[:m.start()] + " " + t[m.end():]
    else:
        m = re.search(r"(?<![\d.,])(\d[.,]\d)(?![\d.,])", t) or re.search(r"(?<![\d.,])(\d)\s*(?:л\b|литр\w*)", t)
        if m:
            v = float(m.group(1).replace(",", "."))
            if 0.6 <= v <= 7:
                q["vol_min"], q["vol_max"] = round(v - 0.1, 1), round(v + 0.1, 1)
                t = t[:m.start()] + " " + t[m.end():]
    fuel = tm.parse_fuel(t.replace("дизель", " дизель "))
    if fuel:
        q["fuel"] = fuel
    if re.search(r"автомат|акпп|\bat\b", t):
        q["gear"] = "auto"
    elif re.search(r"механик|мкпп|\bmt\b", t):
        q["gear"] = "manual"
    for w in ("дизель", "дизельный", "бензин", "бензиновый", "гибрид", "автомат", "механика", "акпп", "мкпп",
              "литра", "литров", "года", "год", "г.в.", "от", "до", "с", "по"):
        t = re.sub(r"(?<!\w)" + re.escape(w) + r"(?!\w)", " ", t)
    t = re.sub(r"(mercedes|мерседес)[\s-]*(?:benz|бенц)", r"\1", t)      # «benz» — не модель
    # «BMW 3 серии», «бмв 5»: серия — это и «BMW 3», и 316i/320d…
    m = re.search(r"(?:bmw|бмв)[\s-]*([1-8])(?![\w.,])(?:[\s-]*(?:й|я|ой|ей)?[\s-]*(?:сери\w*|series))?", t)
    if m:
        t = t[:m.start(1)] + " " + t[m.end():]
    car = tm.parse_car(t.strip()) or _brand_only(t)
    if not car:
        return None
    q["brand"] = car[0]
    if m and car[0] == "bmw":
        q["series"] = m.group(1)
    models = [car[1]] if isinstance(car[1], str) else [m for m in car[1] or () if m]
    models = [m for m in models if re.search(r"[a-zа-я]", m) and not re.fullmatch(r"[\d\s.,-]+", m)]
    if models and not q.get("series"):
        q["model"] = models[0]
        # «мерседес е класс»: класс — это и «E-Klass», и E200/E280
        m = re.fullmatch(r"([a-z]{1,3})(?:[-_ ]?kl?ass?e?|[-_ ]?class)?", q["model"])
        if m and q["brand"] == "mercedes-benz":
            q["klass"] = m.group(1)
            del q["model"]
    return q


def _tokens(lot):
    """Части названия модели: «320d_xdrive 320d», «Bmw 3, 2015» → {320d, xdrive, 3, …} (без года)."""
    text = f"{lot.get('m') or ''} {str(lot.get('t') or '').rsplit(',', 1)[0]}".lower()
    return {x for x in re.split(r"[\s_\-]+", text) if x}


def _brand_only(t):
    """Только марка, без модели («BMW 2017-2022 3.0 дизель»): parse_car без модели марку не отдаёт."""
    t = " " + tm.fix_mixed(t) + " "
    best = None
    for slug, variants in tm.BRANDS.items():
        for v in variants:
            m = re.search(r"(?<![a-zа-я])" + re.escape(v.strip()) + r"(?![a-zа-я])", t)
            if m and (best is None or m.start() < best[1]):
                best = (slug, m.start())
    return (best[0], (), None) if best else None


def money(v):
    return f"{int(round(v)):,} ₽".replace(",", " ")


def describe(q):
    """Как бот понял запрос — коротко."""
    parts = [("BMW" if q["brand"] == "bmw" else q["brand"].replace("-", " ").title())
             + (" " + q["model"].upper() if q.get("model") else "")
             + (f" {q['series']} серии" if q.get("series") else "") + (f" {q['klass'].upper()}-класс" if q.get("klass") else "")]
    if q.get("year_min") or q.get("year_max"):
        a, b = q.get("year_min"), q.get("year_max")
        parts.append(f"{a}–{b}" if a and b and a != b else str(a) if a == b else f"от {a}" if a else f"до {b}")
    if q.get("vol_min"):
        mid = round((q["vol_min"] + q["vol_max"]) / 2, 1)
        parts.append(f"{mid} л" if round(q["vol_max"] - q["vol_min"], 1) <= 0.2 else f"{q['vol_min']}–{q['vol_max']} л")
    if q.get("fuel"):
        parts.append(FUELS[q["fuel"]])
    if q.get("gear"):
        parts.append(GEARS[q["gear"]])
    if q.get("price_max"):
        parts.append("до " + money(q["price_max"]))
    return ", ".join(parts)


def match(q, lot, now=None):
    """None — не подходит; иначе список оговорок («объём не указан»), возможно пустой."""
    now = now or datetime.now()
    if lot.get("bad") or not lot.get("b") or lot["b"] != q["brand"]:
        return None
    end = lot.get("end")
    try:
        if end and datetime.fromisoformat(end) < now:
            return None
    except (ValueError, TypeError):
        pass
    notes = []
    if q.get("model"):
        hay = (str(lot.get("m") or "") + " " + str(lot.get("t") or "")).lower().replace("-", "").replace(" ", "")
        if q["model"].replace("-", "").replace(" ", "") not in hay:
            return None
    if q.get("series") and not any(re.fullmatch(q["series"] + r"(?:\d{2,3}[a-z]*)?", x) for x in _tokens(lot)):
        return None
    if q.get("klass") and not any(re.fullmatch(re.escape(q["klass"]) + r"\d{0,3}[a-z]?", x) for x in _tokens(lot)):
        return None
    y = lot.get("y")
    if q.get("year_min") or q.get("year_max"):
        if not y:
            notes.append("год не указан")
        elif (q.get("year_min") and y < q["year_min"]) or (q.get("year_max") and y > q["year_max"]):
            return None
    if q.get("vol_min"):
        v = lot.get("vol")
        if not v:
            notes.append("объём не указан")
        elif not q["vol_min"] - 0.01 <= v <= q["vol_max"] + 0.01:
            return None
    if q.get("fuel"):
        if not lot.get("fuel"):
            notes.append("топливо не указано")
        elif lot["fuel"] != q["fuel"]:
            return None
    if q.get("gear"):
        if not lot.get("gear"):
            notes.append("коробка не указана")
        elif lot["gear"] != q["gear"]:
            return None
    if q.get("price_max"):
        cheapest = lot.get("min") or lot.get("p")
        if not cheapest:
            notes.append("цена не указана")
        elif cheapest > q["price_max"]:
            return None
    return notes


PER_PAGE = 10


def ordered(items, now):
    """Порядок в списке: новые сверху, дальше — от дешёвых к дорогим (по минимальной цене)."""
    return sorted(items.items(), key=lambda x: (not is_new(x[1], now), x[1].get("min") or x[1].get("p") or 1e12, x[0]))


def is_new(lot, now):
    try:
        return bool(lot.get("first")) and now - datetime.fromisoformat(lot["first"]) < NEW_FOR
    except (ValueError, TypeError):
        return False


def _date(s, fmt="%d.%m"):
    try:
        return datetime.fromisoformat(s).strftime(fmt)
    except (ValueError, TypeError):
        return ""


def row(lot, mine=None):
    """Лот в списке: название-ссылка с характеристиками и строка с ценой, сроком и регионом."""
    e = html.escape
    spec = ", ".join(x for x in (f"{lot['vol']} л" if lot.get("vol") else "", FUELS.get(lot.get("fuel"), ""),
                                 f"{lot['hp']} л.с." if lot.get("hp") else "", GEARS.get(lot.get("gear"), "")) if x)
    title = f"<b>{e(str(lot.get('t') or 'Лот'))}</b>"
    if lot.get("url"):
        title = f'<a href="{e(str(lot["url"]))}">{title}</a>'
    p, mn = lot.get("p"), lot.get("min")
    price = (f"{money(p)} → мин {money(mn)}" if p and mn and mn != p else money(p or mn) if p or mn else "цена не указана")
    src = str(lot.get("etp") or "ScanLot") if lot.get("source") == "Сканлот" else str(lot.get("source") or "")
    end = _date(lot.get("end"))
    tail = " · ".join(e(str(x)) for x in (f"до {end}" if end else "", lot.get("reg"), src) if x)
    notes = [n for n in lot.get("notes") or [] if n != "цена не указана"]
    return (title + (f" · {e(spec)}" if spec else "") + (f" · ⭐ №{mine}" if mine else "")
            + f"\n💰 {price}" + (f"\n📍 {tail}" if tail else "") + (f"\nℹ️ {e(', '.join(notes))}" if notes else ""))


def pages(want):
    return max(1, -(-len(want.get("items") or {}) // PER_PAGE))


def page_items(want, page, now):
    """[(номер в списке, id лота, лот)] одной страницы."""
    rows = ordered(want.get("items") or {}, now)
    a = page * PER_PAGE
    return [(i, lid, lot) for i, (lid, lot) in enumerate(rows[a:a + PER_PAGE], a + 1)]


def list_text(want, page, now, mine, warn=""):
    """Список по запросу — одно сообщение, которое бот дополняет. mine: id лота → номер в «Моих лотах»."""
    items = want.get("items") or {}
    new = sum(is_new(x, now) for x in items.values())
    lines = [f"🎯 <b>Запрос №{want['id']}: {html.escape(describe(want['q']))}</b>",
             f"Подходит лотов: {len(items)}" + (f" · 🆕 {new}" if new else "")
             + (f" · данные на {_date(want['asof'], '%d.%m %H:%M')}" if want.get("asof") else "")]
    if warn:
        lines.append(f"⚠️ {html.escape(warn)}")
    if not items:
        lines.append("\nПока ничего нет — как только появится, допишу сюда и сообщу.")
    for i, lid, lot in page_items(want, page, now):
        lines.append(f"\n{'🆕 ' if is_new(lot, now) else ''}{i}. " + row(lot, mine.get(lid)))
    return "\n".join(lines)


def news_text(want, lots):
    """Короткое уведомление «добавлено в список»."""
    lines = [f"🆕 <b>Запрос №{want['id']}: в список добавлено {len(lots)}</b>"]
    for lot in lots[:8]:
        price = lot.get("p") or lot.get("min")
        name = html.escape(str(lot.get("t") or "Лот"))
        lines.append("• " + (f'<a href="{html.escape(str(lot["url"]))}">{name}</a>' if lot.get("url") else name)
                     + (f" — {money(price)}" if price else ""))
    if len(lots) > 8:
        lines.append(f"…и ещё {len(lots) - 8} — в списке")
    return "\n".join(lines)
