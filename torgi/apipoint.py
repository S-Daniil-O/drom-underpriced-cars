"""Платная проверка автомобиля по VIN через apipoint.ru (токен — секрет APIPOINT_TOKEN).

Запросы на лот: по VIN, по госномеру и, если номера нет в лоте, госномер по VIN (39–45 ₽): пробег и его история, техосмотры, ДТП,
владельцы, залог, прошлые объявления о продаже и их фото. Разбор — в facts(), текст — в text().
"""
import html
import json
import os
import re
from datetime import datetime

import requests

URL = "https://apipoint.ru/api/call"
# Отчёт «как у Дрома»: всё по VIN одним запросом (28,70 ₽), потом по госномеру (9,90 ₽);
# госномера нигде нет — сначала узнаём его по VIN (vin2number, 6 ₽).
# zalogvin — реестр залогов с банком и датой (вместо zalog: тот отдаёт только да/нет и часто пусто);
# eaistobyvinorgosnum — техосмотры с пробегом (вместо eaisto). dtp — кэш apipoint: «нет» в нём не значит, что ДТП не было.
# api — владельцы с регионами, ПТС, номер двигателя, ограничения и ДТП (формат описан, в отличие от gai);
# vindecode — расшифровка; elpts — электронный ПТС. Лизинг — бесплатно с iMac (vin_check, Федресурс).
# Убраны по решению владельца (12.2026): gost, fedresurs, notary, customs, utilization — их разбор оставлен,
# вернуть источник = дописать его сюда.
SOURCES = "probeg,probeg2,eaistobyvinorgosnum,dtp,gibddhistory,zalogvin,offerbyvin,pic,api,vindecode,elpts"
NUMBER_SOURCE = "vin2number"
PLATE_SOURCES = "taxi,carshering,nomerogram,offerbygosnum"     # по госномеру: такси, каршеринг, фото, объявления
PLATE = re.compile(r"[АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2}\d{2,3}")
_LAT = str.maketrans("ABEKMHOPCTYX", "АВЕКМНОРСТУХ")
PLATE_IN_TEXT = re.compile(
    r"(?:г\.?\s*р\.?\s*з|грз|г/н|гос\.?\s*(?:рег\.?\s*)?(?:номер|знак|№)|рег(?:истрационный)?\.?\s*(?:номер|знак))"
    r"[^А-ЯA-Z0-9]{0,20}([АВЕКМНОРСТУХABEKMHOPCTYX]\s?\d{3}\s?[АВЕКМНОРСТУХABEKMHOPCTYX]{2}\s?\d{2,3})", re.I)


def norm_plate(s):
    m = PLATE.search(re.sub(r"[\s\-]", "", str(s or "").upper()).translate(_LAT))
    return m.group(0) if m and not m.group(0)[1:4] == "000" else ""


def plate_from_text(text):
    """Госномер из текста лота («ГРЗ», «гос номер», «рег. знак», «г/н»…)."""
    m = PLATE_IN_TEXT.search(text or "")
    return norm_plate(m.group(1)) if m else ""
RESTRICT_SOURCES = "gai,zalog"   # официальная проверка ГИБДД: ограничения на регистрацию, розыск + залог заново
VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
# номер исполнительного производства ФССП: 123456/24/36001-ИП или старый 1234/13/01/36
IP_NUMBER = re.compile(r"(?<![\d/])\d{1,8}/\d{2}/(?:\d{5}-(?:ИП|СД)|\d{2}/\d{2})(?![\d/])")


def ip_numbers(raw):
    """Все номера исполнительных производств из ответа ГИБДД (в основании запрета: «Документ: …-ИП от …»)."""
    s = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    return list(dict.fromkeys(IP_NUMBER.findall(s.replace("\\/", "/"))))
SITES = r"(?:[\w-]+\.)*(?:drom|auto|avito)\.ru/"
PHOTO = re.compile(r"https://(?:apipoint\.ru/trk/|" + SITES + r")[\w./?=&%-]+")
OFFER = re.compile(r"https://" + SITES + r"[\w./?=&%-]*")   # ссылки на объявления — только эти площадки
NOMEROGRAM = re.compile(r"https://(?:[\w-]+\.)*nomerogram\.ru/[\w./?=&%-]+")


def token():
    return os.environ.get("APIPOINT_TOKEN", "").strip()


def call(vin, sources=SOURCES, plate=None):
    """Один запрос по заданным источникам. None — сбой (повторить позже), dict — ответ (деньги списаны).
    С plate — запрос по госномеру (у источников разные имена параметра, передаём все)."""
    if plate:
        if not token() or not PLATE.fullmatch(plate):
            return None
        body = {"sources": sources, "gosnumber": plate, "gosNumber": plate, "regNum": plate,
                "number": plate, "method": "checknumber"}
    else:
        if not token() or not VIN.fullmatch(vin or ""):
            return None
        body = {"sources": sources, "vin": vin}
        if "eaistobyvinorgosnum" in sources and not NO_CACHE:
            body["cache"] = False        # по умолчанию ищет только в кэше, а нужны свежие техосмотры (тип — boolean)
    r = _post(body)
    if r.status_code in (400, 422) and "cache" in body:
        body.pop("cache")            # параметр не принят — лучше техосмотры из кэша, чем никакого отчёта
        r = _post(body)
        if r.status_code == 200:
            NO_CACHE.append(True)    # без cache прошло — значит, дело было в нём; в этом запуске больше не передаём
    if r.status_code != 200:
        raise requests.RequestException(f"apipoint: HTTP {r.status_code} {_why(r)}".strip())
    d = r.json()
    if isinstance(d, dict) and "eaistobyvinorgosnum" in sources and "cache" not in body:
        d["to_from_cache"] = True    # техосмотры из сохранённой базы apipoint — в отчёте так и пишем
    if not isinstance(d, dict) or not isinstance(d.get("result"), dict):
        raise requests.RequestException(f"apipoint: ответ без result (status {d.get('status')})")
    return d


NO_CACHE = []


def _post(body):
    return requests.post(URL, json=body, timeout=240,
                         headers={"Authorization": f"Bearer {token()}", "Accept": "application/json"})


def _why(r):
    """Короткая причина отказа из JSON-ответа apipoint — только для лога; токен вырезается."""
    try:
        j = r.json()
    except Exception:  # noqa: BLE001 — не JSON (страница ошибки) — без подробностей
        return ""
    msg = (j.get("message") or j.get("error") or j.get("errors") or "") if isinstance(j, dict) else ""
    msg = re.sub(r"\s+", " ", str(msg))
    if token():
        msg = msg.replace(token(), "***")
    return re.sub(r"(?i)bearer\s+\S+", "Bearer ***", msg)[:160]


def _src(d, name):
    x = (d.get("result") or {}).get(name)
    return x if isinstance(x, dict) and not x.get("error") else {}


def _num(x):
    try:
        return int(float(str(x).replace(" ", "")))
    except (TypeError, ValueError):
        return None


def _date(x):
    """Дата из «11.08.2017 0:00:00», unix-времени или «/Date(ms)/» → datetime или None."""
    if isinstance(x, (int, float)) and x > 0:
        return datetime.fromtimestamp(x / 1000 if x > 1e11 else x)
    m = re.search(r"(\d\d)\.(\d\d)\.(\d{4})", str(x or ""))
    if m:
        try:
            return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    return None


def history(vin, sources=SOURCES, plate=None):
    """Уже оплаченный ответ по этому VIN (или госномеру) и набору источников из истории apipoint (бесплатно) или None."""
    if not token() or not (PLATE.fullmatch(plate or "") if plate else VIN.fullmatch(vin or "")):
        return None
    r = requests.post("https://apipoint.ru/api/history", json={"limit": "50"}, timeout=60,
                      headers={"Authorization": f"Bearer {token()}", "Accept": "application/json"})
    if r.status_code != 200:
        return None
    need = set(sources.split(","))
    for c in r.json().get("calls") or []:
        o = c.get("options") or {}
        resp = c.get("response")
        same = o.get("gosnumber") == plate if plate else o.get("vin") == vin
        if same and need <= set(str(o.get("sources", "")).split(",")) and isinstance(resp, dict):
            return {"result": resp, "price": "0"}
    return None


def _part(name, fn, f):
    """Разбор одного источника: сбой в одном не должен ломать весь отчёт."""
    try:
        fn()
    except (TypeError, ValueError, KeyError, AttributeError, IndexError) as e:
        f.setdefault("bad", []).append(f"{name}: {type(e).__name__}")


def _list(x, key=None):
    """Список записей: apipoint отдаёт то список, то {key: список}."""
    if isinstance(x, dict) and key:
        x = x.get(key)
    return x if isinstance(x, list) else []


def source_states(d):
    """Источник → ok / ошибка / нет ответа. Без данных о машине: идёт в открытый лог бота."""
    out = {}
    for name, x in (d.get("result") or {}).items():
        bad = x is None or x == "" or x == {} or (isinstance(x, dict) and (
            x.get("error") or (x.get("error_code") not in (None, 0, "0", "")) or (_num(x.get("status")) or 0) >= 400 or str(x.get("status", "")).lower() in ("error", "failed", "timeout")))
        out[str(name)[:30]] = "ошибка" if bad else "ok"
    return out


def _bool(x):
    """«Есть» принимаем и строкой/числом, «нет» — только настоящим false: иначе лучше «не проверено» (None)."""
    if isinstance(x, bool):
        return x
    return True if str(x).strip().lower() in ("true", "1") else None


def _accidents(node):
    return [{"type": str(a.get("type") or a.get("AccidentType") or "")[:60],
             "date": str(a.get("date") or a.get("AccidentDateTime") or "")[:16],
             "region": str(a.get("region") or a.get("RegionName") or "")[:40],
             "car": " ".join(str(a[k]) for k in ("marka", "model", "year") if a.get(k) not in (None, ""))[:60]}
            for a in _list(node.get("accident")) if isinstance(a, dict)]


def _add_dtp(f, node):
    """ДТП есть в двух источниках (dtp и api): складываем. «Нет» в одном не отменяет «есть» в другом."""
    if not isinstance(node, dict):
        return
    acc, has = _accidents(node), _bool(node.get("hasDtp"))
    def key(a):
        dt = _date(a["date"]) or _isodate(a["date"])
        return (dt.date() if dt else a["date"], a["type"].lower())
    # две аварии одного типа в один день — не дубль: добавляем столько, на сколько второй источник знает больше
    left = [key(a) for a in f["dtp"]]
    for a in acc:
        if key(a) in left:
            left.remove(key(a))
        else:
            f["dtp"].append(a)
    if has is True:
        f["dtp_has"] = True
    if acc or has is not None:
        f["dtp_known"] = True
        asof = _asof(node)
        if asof and (f["dtp_asof"] is None or asof > f["dtp_asof"]):
            f["dtp_asof"] = asof


def _asof(node):
    """На какую дату источник отдал сведения: он может вернуть старый сохранённый ответ."""
    for k in ("inspectDt", "requestDate"):
        x = _date(node.get(k)) or _isodate(node.get(k))
        if x and 2010 <= x.year <= datetime.now().year + 1:
            return x
    return None


def facts(d):
    """Ответ apipoint → короткие факты для сообщения, карточки и PDF."""
    f = {"price": d.get("price"), "balance": d.get("balance"), "mileage": None, "history": [], "rollback": False,
         "offers": [], "dtp": [], "dtp_known": False, "owners": [], "zalog": None, "photos": [], "vehicle": {}, "to": [],
         "restrictions": None, "restriction_list": [], "wanted": None, "ip_numbers": [],
         "plate": "", "pts": {}, "owner_periods": [], "pledges": [], "leasing": [], "decode": {}, "recalls": [],
         "recalls_known": False, "utilization": None, "customs": [], "customs_known": False, "elpts": None,
         "to_cards": [], "taxi": None, "carsharing": None, "plate_photos": [],
         "to_known": False, "to_from_cache": bool(d.get("to_from_cache")), "leasing_known": False, "dtp_asof": None, "restr_asof": None, "sources": source_states(d)}
    hist = []

    def probeg():
        res = _src(d, "probeg").get("result") or {}
        m = res.get("m_probeg") if isinstance(res.get("m_probeg"), dict) else res
        f["mileage"] = _num(m.get("mileage") or m.get("Probeg"))
        dt = _date(m.get("Datesecond") or m.get("DateString"))
        if f["mileage"] and dt:
            hist.append((dt, f["mileage"], str(m.get("SourceName") or "")[:30]))

    def probeg2():
        for r in _list(_src(d, "probeg2").get("result")):
            km, dt = _num(r.get("Probeg")), _date(r.get("Datesecond") or r.get("DateString"))
            if km and dt:
                hist.append((dt, km, str(r.get("SourceName") or "")[:30]))

    def eaisto():
        res = _src(d, "eaistobyvinorgosnum").get("result") or _src(d, "eaisto").get("result")
        if res is None:
            res = _src(d, "eaistobyvinorgosnum").get("result")
        f["to_known"] = isinstance(res, list) or (isinstance(res, dict) and isinstance(res.get("eaisto"), list))
        for r in _list(res, "eaisto"):
            dt = _date(r.get("date") or r.get("datestring"))
            if dt:
                f["to"].append(dt)
                f["to_cards"].append({"date": dt, "until": _date(r.get("dateexpire")), "num": str(r.get("num") or "")[:30],
                                      "km": _num(r.get("probeg"))})
                f["plate"] = f["plate"] or norm_plate(r.get("gosnumber"))
                km = _num(r.get("probeg"))
                if km:
                    hist.append((dt, km, "техосмотр"))

    def offers():
        for o in _list(_src(d, "offerbyvin").get("result"), "offerList"):
            dt, km = _date(o.get("Credate")), _num(o.get("Distance"))
            if dt and km:
                hist.append((dt, km, "объявление"))
            f["offers"].append({"date": dt, "price": _num(o.get("Price")), "km": km, "city": str(o.get("City") or "")[:40],
                                "url": o["Url"] if isinstance(o.get("Url"), str) and OFFER.fullmatch(o["Url"]) else None,
                                "sold": o.get("Sold") == 1,
                                "images": [u for u in (x.strip() for x in str(o.get("Images") or "").split(",")) if PHOTO.fullmatch(u)][:4],
                                "descr": str(o.get("Descr") or "")[:300], "volume": str(o.get("Volume") or "")[:60],
                                "hp": _num(o.get("Horsepower"))})
        f["offers"].sort(key=lambda o: o["date"] or datetime.min, reverse=True)

    def dtp():
        _add_dtp(f, _src(d, "dtp").get("dtpData"))

    def gibdd():
        g = _src(d, "gibddhistory").get("result")
        if isinstance(g, str):
            g = json.loads(g)
        rr = (g or {}).get("RequestResult") or {}
        kinds = {"natural": "физическое лицо", "legal": "юридическое лицо"}
        f["owners"] = [(kinds.get(str(p.get("ownerType") or "").strip().lower(), str(p.get("ownerType") or ""))[:30], str(p.get("startDate") or ""), str(p.get("endDate") or ""))
                       for p in _list(rr.get("periods")) if isinstance(p, dict)]
        for key, label in (("vehicle_brandmodel", "Марка, модель"), ("vehicle_releaseyear", "Год выпуска"),
                           ("vehicle_type_name", "Тип ТС"), ("vehicle_category", "Категория"), ("vehicle_bodycolor", "Цвет"),
                           ("vehicle_enginetype", "Двигатель"), ("vehicle_enginepower", "Мощность, л.с."),
                           ("vehicle_enclosedvolume", "Объём двигателя, см³"), ("vehicle_transmissiontype", "Коробка"),
                           ("vehicle_drivetype", "Привод"), ("vehicle_eco_class", "Экологический класс"),
                           ("vehicle_body_number", "Номер кузова"), ("reestr_status", "Статус регистрации")):
            x = rr.get(key)
            if isinstance(x, (str, int, float)) and str(x).strip():
                f["vehicle"][label] = str(x).strip()[:60]
        last = rr.get("last_reg_action")
        if isinstance(last, (str, int)) and str(last).strip():
            f["vehicle"]["Последнее рег. действие"] = str(last).strip()[:80]
        elif isinstance(last, dict):
            t = ", ".join(str(v) for v in last.values() if isinstance(v, (str, int)) and str(v).strip())
            if t:
                f["vehicle"]["Последнее рег. действие"] = t[:80]

    def zalog():
        z = _src(d, "zalog").get("result")
        f["zalog"] = _bool(z.get("zalog")) if isinstance(z, dict) else None

    def pic():
        src = _src(d, "pic")
        f["plate"] = f["plate"] or norm_plate(src.get("gosnomer"))
        f["photos"] = [p for p in _list(src.get("imageList") or src.get("imagesList")) if isinstance(p, str) and PHOTO.fullmatch(p)][:10]

    def gai():
        if not (d.get("result") or {}).get("gai"):
            return               # старый отчёт без блока ограничений
        r = restriction_facts(d)
        for k in ("restrictions", "restriction_list", "wanted"):
            f[k] = r[k]
        f["ip_numbers"] = ip_numbers(r["raw_gai"]) if r["raw_gai"] is not None else []
        if f["ip_numbers"] and f["restrictions"] is None:
            f["restrictions"] = True     # номер ИП в ответе — значит, запрет есть

    for name, fn in (("пробег", probeg), ("история пробега", probeg2), ("техосмотры", eaisto), ("объявления", offers),
                     ("ДТП", dtp), ("ГИБДД", gibdd), ("залог", zalog), ("реестр залогов ФНП", lambda: _zalogvin(d, f)), ("фото", pic), ("ограничения", gai)):
        _part(name, fn, f)
    for name, fn in (("ГИБДД (api)", _api), ("реестр залогов", _notary), ("лизинг", _fedresurs), ("расшифровка", _vindecode),
                     ("отзывные", _gost), ("утильсбор", _utilization), ("таможня", _customs), ("ЭПТС", _elpts)):
        _part(name, lambda fn=fn: fn(d, f, hist), f)
    f["to_cards"].sort(key=lambda c: c["date"])
    hist = sorted(set(hist))
    f["history"] = hist
    # скрутка: позже по дате пробег меньше, чем был раньше (с запасом 3 000 км на ошибки ввода)
    f["rollback"] = any(b[1] + 3000 < a[1] for i, a in enumerate(hist) for b in hist[i + 1:])
    if not f["mileage"] and hist:
        f["mileage"] = hist[-1][1]
    f["to"] = sorted(set(f["to"]))
    return f


# ---------------------------------------------------------------- расширенные источники
def _api(d, f, hist):
    """api: владельцы с регионами, ПТС и номер двигателя, ограничения и розыск (формат описан в документации)."""
    vi = ((_src(d, "api").get("result") or {}).get("vininfo")) or {}
    rh = vi.get("reghistory") or {}
    if not rh and not vi:
        return
    for key, label in (("pts", "ПТС"), ("engineNumber", "Номер двигателя"), ("bodyNumber", "Номер кузова"),
                       ("markaModel", "Марка, модель"), ("year", "Год выпуска"), ("color", "Цвет"),
                       ("engineVolume", "Объём двигателя, см³"), ("enginePower", "Мощность, л.с."),
                       ("engineType", "Двигатель"), ("gearType", "Привод"), ("transmission", "Коробка"), ("type", "Тип ТС")):
        x = rh.get(key)
        if isinstance(x, (str, int, float)) and str(x).strip() and str(x).strip() not in ("0", "-"):
            f["pts"][label] = str(x).strip()[:60]
    per = rh.get("ownerShipPeriod")
    per = per.get("ownershipPeriod") if isinstance(per, dict) else per
    kinds = {"natural": "Физическое лицо", "legal": "Юридическое лицо"}
    f["owner_periods"] = [{"who": kinds.get(str(p.get("ownerType") or p.get("simplePersonType") or "").lower(),
                                            str(p.get("ownerType") or p.get("simplePersonType") or ""))[:30],
                           "from": _owndate(p.get("from")), "to": _owndate(p.get("to")),
                           "region": str(p.get("region") or "")[:60], "op": str(p.get("lastOperation") or "")[:60]}
                          for p in _list(per) if isinstance(p, dict)]
    rs = vi.get("restrict") or {}
    if isinstance(rs.get("hasRestrict"), bool):
        f["restr_asof"] = _asof(rs)      # дата — только вместе с вердиктом того же источника
        recs = [r for r in _list(rs.get("records")) if isinstance(r, dict)]
        f["restrictions"] = rs["hasRestrict"] or bool(recs)
        f["restriction_list"] = recs or f["restriction_list"]
    _add_dtp(f, vi.get("dtp"))
    for key in ("wanted", "isWanted", "hasWanted"):
        w = vi.get(key) if not isinstance(vi.get(key), dict) else vi[key].get("hasWanted")
        if isinstance(w, bool):
            f["wanted"] = w


def _owndate(x):
    """Дата владения; «01.01.0001» в ответе значит «по настоящее время»."""
    dt = _date(x) or _isodate(x)
    return dt if dt and dt.year >= 1950 else None


def offer_groups(offers):
    """Одна продажа — много снимков объявления: склеиваем по городу и мощности, если между снимками до 45 дней."""
    groups = []
    for o in sorted(offers, key=lambda o: o["date"] or datetime.min):
        g = next((g for g in reversed(groups) if o["date"] and g[-1]["date"] and (o["date"] - g[-1]["date"]).days <= 45
                  and g[-1]["city"] == o["city"] and g[-1].get("hp") == o.get("hp")
                  and abs((g[-1]["km"] or 0) - (o["km"] or 0)) <= 1000), None)
        if g is None:
            groups.append([o])
        elif not (g[-1]["date"].date() == o["date"].date() and g[-1]["price"] == o["price"] and not o.get("sold")):
            g.append(o)
    return groups


def hist_groups(hist):
    """Подряд идущие записи с тем же пробегом и источником → (первая дата, последняя, км, источник, сколько)."""
    out = []
    for dt, km, src in hist:
        if out and out[-1][2] == km and out[-1][3] == src:
            out[-1] = (out[-1][0], dt, km, src, out[-1][4] + 1)
        else:
            out.append((dt, dt, km, src, 1))
    return out


def is_old(dt, days=60):
    return bool(dt) and (datetime.now() - dt).days > days


def asof_text(dt):
    return f" (сведения на {dt:%d.%m.%Y}" + (" — устарели, перепроверьте)" if is_old(dt) else ")") if dt else ""


def _isodate(x):
    m = re.search(r"(\d{4})-(\d\d)-(\d\d)", str(x or ""))
    return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _zalogvin(d, f):
    """Реестр залогов ФНП: залогодержатель, дата, номер. Пустой список при завершённом запросе = залога нет.
    Залогодатель в отчёт не попадает — это личные данные владельца."""
    src = _src(d, "zalogvin")
    rows = src.get("result")
    if not isinstance(rows, list):
        return
    for z in rows:
        if isinstance(z, dict):
            f["pledges"].append({"date": _date(z.get("Date")) or _isodate(z.get("Date")), "pledgee": str(z.get("Pledgee") or "")[:120],
                                 "number": str(z.get("Number") or "")[:40], "removed": bool(z.get("StopDate") or z.get("StopNumber"))})
    if any(not p["removed"] for p in f["pledges"]):
        f["zalog"] = True
    elif str(src.get("status") or "").lower() == "completed" and all(isinstance(z, dict) and z.get("Number") for z in rows):
        f["zalog"] = False           # «нет» — только если запрос завершён и каждая запись распознана


def number_by_vin(d):
    """Ответ vin2number → госномер или пустая строка."""
    res = _src(d, NUMBER_SOURCE).get("result")
    return norm_plate(res.get("gosnomer")) if isinstance(res, dict) else ""


def add_cost(f, d):
    """Следующий платный запрос той же проверки: сумма списаний и свежий остаток."""
    try:
        f["price"] = f"{float(f.get('price') or 0) + float(d.get('price') or 0):.2f}"
    except (TypeError, ValueError):
        pass
    if d.get("balance") is not None:
        f["balance"] = d["balance"]


def _notary(d, f, hist):
    """Реестр уведомлений о залоге: кто залогодержатель и с какой даты; «исключение» — залог снят."""
    src = _src(d, "notary")
    rez = [z for z in _list(src.get("rez")) if isinstance(z, dict)]
    if not src:
        return
    for z in rez:
        h = [x for x in _list(z.get("history")) if isinstance(x, dict)]
        removed = any("исключ" in str(x.get("typeTitle") or "").lower() or str(x.get("type")) == "3" for x in h)
        f["pledges"].append({"date": _date(z.get("regDate")) or _isodate(z.get("regDate")),
                             "pledgee": "; ".join(str(p.get("name") or "") for p in _list(z.get("pledgees")) if isinstance(p, dict))[:120],
                             "removed": removed})
    active = [p for p in f["pledges"] if not p["removed"]]
    if f["zalog"] is None and str(src.get("status", "")).lower() in ("ok", "success", "200", "1", "true"):
        f["zalog"] = bool(active)
    elif f["zalog"] is None and rez:
        f["zalog"] = bool(active)


def _fedresurs(d, f, hist):
    rez = _src(d, "fedresurs").get("rez") or {}
    for x in _list(rez.get("data")):
        if isinstance(x, dict):
            les = "; ".join(str((p.get("organization") or {}).get("name") or (p.get("privatePerson") or {}).get("name") or "")
                            for p in _list(x.get("pledgees")) if isinstance(p, dict))
            f["leasing"].append({"date": _date(x.get("regDate")) or _isodate(x.get("regDate")), "who": les[:120],
                                 "link": x["link"] if isinstance(x.get("link"), str) and x["link"].startswith("https://fedresurs.ru/") else None})


def _vindecode(d, f, hist):
    dec = _src(d, "vindecode").get("decode") or {}
    rep = next((r for r in _list(dec.get("reports")) if isinstance(r, dict)), {})
    data = rep.get("data") if isinstance(rep.get("data"), dict) else rep
    for key, label in (("brand", "Марка"), ("model", "Модель"), ("modelID", "Код модели"), ("produceDate", "Дата выпуска"),
                       ("modelYear", "Модельный год"), ("market", "Произведено для рынка"), ("body", "Кузов"),
                       ("trim", "Комплектация"), ("gear", "Привод"), ("fuelType", "Топливо"), ("engineVolume", "Объём"),
                       ("enginePower", "Мощность"), ("assemblyCountry", "Страна сборки"), ("assemblyCity", "Город сборки")):
        x = data.get(key)
        if isinstance(x, (str, int, float)) and str(x).strip() and str(x).strip().lower() not in ("null", "none", "0"):
            f["decode"][label] = str(x).strip()[:60]


def _gost(d, f, hist):
    g = (d.get("result") or {}).get("gost")
    if not isinstance(g, dict) or g.get("error"):
        return
    f["recalls_known"] = True
    items = g.get("result") if isinstance(g.get("result"), list) else ([g] if g.get("reasons") or g.get("date") else [])
    f["recalls"] = [{"date": str(x.get("date") or "")[:20], "reasons": str(x.get("reasons") or "")[:300],
                     "what": str(x.get("recommendation") or "")[:200], "by": str(x.get("organizator") or "")[:80]}
                    for x in items if isinstance(x, dict) and (x.get("reasons") or x.get("date"))]


def _utilization(d, f, hist):
    u = (d.get("result") or {}).get("utilization")
    if not isinstance(u, dict) or u.get("error_code") not in (None, 0, "0", ""):
        return
    rows = [x for x in _list(u.get("result")) if isinstance(x, dict)]
    f["utilization"] = [{"date": str(x.get("Tpodate") or "")[:20], "paid": str(x.get("Payment") or ""),
                         "who": str((x.get("Organization") or {}).get("ShortName") or (x.get("Organization") or {}).get("Name") or "")[:80]}
                        for x in rows]


def _customs(d, f, hist):
    c = (d.get("result") or {}).get("customs")
    if not isinstance(c, dict) or c.get("error"):
        return
    f["customs_known"] = True
    f["customs"] = [{"date": str(x.get("ReleaseDate") or "")[:20], "country": str(x.get("Country") or x.get("CountryShort") or "")[:40]}
                    for x in _list(c.get("result")) if isinstance(x, dict)]


def _elpts(d, f, hist):
    e = (d.get("result") or {}).get("elpts")
    if not isinstance(e, dict) or e.get("error"):
        return
    rez = e.get("rez") if isinstance(e.get("rez"), dict) else {}
    found = e.get("found") if isinstance(e.get("found"), bool) else bool(rez)
    f["elpts"] = {"found": found, "status": str(rez.get("statuspts") or "")[:60], "type": str(rez.get("type") or "")[:60]}


def plate_facts(d, f):
    """Ответ по госномеру (PLATE_SOURCES) → такси, каршеринг, фото Номерограма, объявления по номеру."""
    res = d.get("result") or {}
    tx = res.get("taxi")
    if isinstance(tx, (str, dict, list)) and not (isinstance(tx, dict) and tx.get("error")):
        s = tx if isinstance(tx, str) else json.dumps(tx, ensure_ascii=False)
        nums = re.findall(r'"(?:number|permitNumber)"\s*:\s*"([^"]{2,40})"', s)
        orgs = re.findall(r'"(?:urname|perevoz)"\s*:\s*"([^"]{2,120})"', s)
        stat = re.findall(r'"status"\s*:\s*"([^"]{2,40})"', s)
        f["taxi"] = {"found": bool(nums), "numbers": list(dict.fromkeys(nums))[:3], "orgs": list(dict.fromkeys(orgs))[:2],
                     "status": list(dict.fromkeys(stat))[:2]}
    cs = res.get("carshering")
    if isinstance(cs, dict) and not cs.get("error"):
        r = cs.get("result") if isinstance(cs.get("result"), dict) else {}
        if isinstance(r.get("use_in_carsharing"), bool):
            f["carsharing"] = {"used": r["use_in_carsharing"], "company": str(r.get("company") or "")[:60]}
    nm = res.get("nomerogram")
    if isinstance(nm, dict):
        for x in _list(nm.get("rez")):
            if isinstance(x, dict):
                for u in _list(x.get("img_big")) + _list(x.get("img")):
                    if isinstance(u, str) and NOMEROGRAM.fullmatch(u) and u not in f["plate_photos"]:
                        f["plate_photos"].append(u)
    f["plate_photos"] = f["plate_photos"][:9]
    seen = {o.get("url") for o in f["offers"]}
    tmp = {"result": {"offerbyvin": res.get("offerbygosnum")}} if isinstance(res.get("offerbygosnum"), dict) else None
    if tmp:
        g = facts(tmp)
        for o in g["offers"]:
            if o["url"] not in seen or not o["url"]:
                f["offers"].append(o)
        f["offers"].sort(key=lambda o: o["date"] or datetime.min, reverse=True)
    return f


def _km(x):
    return f"{x:,} км".replace(",", " ")


def text(v, f):
    e = html.escape
    lines = [f"🔎 <b>Проверка по VIN — лот №{v['n']}</b>", f"<code>{e(v.get('vin') or '')}</code>"
             + (f" · госномер {e(f['plate'])}" if f.get("plate") else "")
             + (f" (на {f['plate_asof']:%d.%m.%Y}, мог смениться)" if f.get("plate_asof") else ""), ""]
    last = f["history"][-1] if f["history"] else None
    km = f.get("mileage") or (last[1] if last else None)
    if km:
        lines.append(f"🛣 Пробег: <b>{_km(km)}</b>" + (f" (на {last[0]:%d.%m.%Y})" if last and last[1] == km else ""))
    else:
        lines.append("🛣 Пробег: нет данных")
    if f["rollback"]:
        lines.append("⚠️ <b>Возможна скрутка пробега</b> — позже записан меньший пробег")
    if f["history"]:
        lines.append("История пробега:\n" + "\n".join(f"  {d:%d.%m.%Y} — {_km(k)} ({e(s)})" for _, d, k, s, _n in hist_groups(f["history"])[-8:]))
    if f.get("to"):
        lines.append(f"🔧 Техосмотров: {len(f['to'])}, последний {max(f['to']):%d.%m.%Y}")
    if f["dtp"]:
        lines.append(f"💥 <b>ДТП: {len(f['dtp'])}</b>\n" + "\n".join(
            f"  {e(a['date'])} — {e(a['type'])}" + (f" ({e(a['role'].lower())})" if a.get("role") else "")
            + (f", {e(a['damage'])}" if a.get("damage") else f", {e(a['region'])}" if a["region"] else "") for a in f["dtp"][:6]))
    elif f.get("dtp_has"):
        lines.append("💥 <b>ДТП есть</b>, подробностей источник не дал")
    elif f.get("dtp_live"):
        lines.append("✅ ДТП в базе ГИБДД не найдены (проверено сейчас; без вызова ГИБДД записей не бывает)")
    elif f["dtp_known"]:
        lines.append("⚠️ ДТП не найдены, но база источника неполная" + asof_text(f["dtp_asof"]) + " — проверьте на гибдд.рф")
    else:
        lines.append("❔ ДТП: источник не ответил — проверьте на гибдд.рф")
    for r in (f.get("repairs") or [])[-3:]:
        lines.append(f"🧾 <b>Расчёт ремонта</b> {r['date']:%d.%m.%Y}: {e(r['total'] or 'сумма не указана')}" if r["date"]
                     else f"🧾 <b>Расчёт ремонта</b>: {e(r['total'] or 'сумма не указана')}")
    if f.get("damage"):
        lines.append(f"⚠️ <b>Повреждения и выплаты вне ГИБДД: {len(f['damage'])}</b>\n" + "\n".join(
            f"  {e(x['kind'])}" + (f" {x['date']:%Y}" if x["date"] and x.get("year_only") else f" {x['date']:%d.%m.%Y}" if x["date"] else "")
            + (f" — {e(x['text'])}" if x["text"] else "") for x in f["damage"][:5]))
    if f.get("euro"):
        lines.append(f"📝 <b>Европротоколы: {len(f['euro'])}</b> (" + e(", ".join(f"{x['date']:%d.%m.%Y}" for x in f["euro"][:4] if x["date"])) + ")")
    if f.get("owner_periods") and not f["owners"]:
        lines.append(f"👤 Владельцев по ГИБДД: <b>{len(f['owner_periods'])}</b>"
                     + (f" (периодов регистрации {f['reg_periods']} — встык идущие считаем одним владельцем)"
                        if (f.get("reg_periods") or 0) > len(f["owner_periods"]) else ""))
    if f["owners"]:
        lines.append(f"👤 Владельцев по ГИБДД: <b>{len(f['owners'])}</b>\n" + "\n".join(
            f"  {e(a)}: {e(b)} — {e(c) or 'н.в.'}" for a, b, c in f["owners"][-6:]))
    if f["zalog"] is True:
        lines.append("🔒 <b>Есть запись о залоге</b> (у банкротных лотов залог снимается после торгов — уточните у организатора)")
    elif f["zalog"] is False:
        lines.append("✅ Залогов не найдено")
    else:
        lines.append("❔ <b>Залог не проверен</b>: источник не ответил — проверьте на reestr-zalogov.ru")
    for z in [x for x in f.get("pledges") or [] if not x["removed"]][:2]:
        lines.append(f"   залогодержатель: {e(z['pledgee'] or '?')}" + (f" с {z['date']:%d.%m.%Y}" if z["date"] else ""))
    if f.get("leasing"):
        lines.append(f"📄 <b>Лизинг: {len(f['leasing'])}</b> — " + e("; ".join(x["who"] or "?" for x in f["leasing"][:2])))
    if (f.get("taxi") or {}).get("found"):
        lines.append("🚕 <b>Работал в такси</b>: " + e(", ".join(f["taxi"]["numbers"])))
    if (f.get("carsharing") or {}).get("used"):
        lines.append("🚗 <b>Был в каршеринге</b>" + (f": {e(f['carsharing']['company'])}" if f["carsharing"]["company"] else ""))
    if f.get("recalls"):
        lines.append(f"🛠 Отзывные кампании: {len(f['recalls'])}")
    if f.get("courts"):
        cases = list(dict.fromkeys(c["case"] for c in f["courts"] if c["case"]))
        lines.append(f"⚖️ <b>Арбитражные дела по VIN: {len(cases) or len(f['courts'])}</b> " + e(", ".join(cases[:3])))
    if f.get("osago_known"):
        act = [p for p in f.get("osago") or [] if p["active"]]
        lines.append(f"🛡 ОСАГО действует до {act[0]['end']:%d.%m.%Y} ({e(act[0]['company'])})" if act and act[0]["end"]
                     else "🛡 Действующего полиса ОСАГО нет" + (f", последний закончился {f['osago'][0]['end']:%d.%m.%Y}"
                                                              if f.get("osago") and f["osago"][0]["end"] else ""))
    if f.get("bids"):
        failed = sum(1 for b in f["bids"] if b.get("failed"))
        lines.append(f"🔨 Торги по банкротству: {len(f['bids'])}" + (f", не состоялись: {failed}" if failed else ""))
    if f.get("restrictions") is True:
        lines.append(f"🚫 <b>Запреты на регистрацию: {len(f['restriction_list']) or len(f['ip_numbers']) or 'есть'}</b>"
                     " (у банкротных лотов их снимают по заявлению управляющего после торгов)")
    elif f.get("restrictions") is False:
        lines.append(("⚠️" if is_old(f.get("restr_asof")) else "✅") + " Запретов на регистрацию не найдено" + asof_text(f.get("restr_asof")))
    if f.get("ip_numbers"):
        lines.append("Исполнительные производства (нажмите, чтобы скопировать, и вставьте на "
                     "<a href=\"https://fssp.gov.ru/iss/ip\">fssp.gov.ru</a> → «Поиск по номеру ИП»):\n"
                     + "\n".join(f"  <code>{e(x)}</code>" for x in f["ip_numbers"][:10]))
    if f.get("wanted") is True:
        lines.append("🚨 <b>Числится в розыске!</b>")
    if f["offers"]:
        groups = offer_groups(f["offers"])
        lines.append(f"📰 Прошлые объявления ({len(groups)}):")
        for o in [g[-1] for g in reversed(groups)][:5]:
            bits = [f"{o['date']:%d.%m.%Y}" if o["date"] else "", e(o["city"]),
                    f"{o['price']:,} ₽".replace(",", " ") if o["price"] else "", _km(o["km"]) if o["km"] else ""]
            s = ", ".join(b for b in bits if b)
            lines.append(f"  • <a href=\"{e(o['url'])}\">{s}</a>" if o["url"] else f"  • {s}")
    lines.append("")
    paid = str(f.get("price") or "")
    lines.append("Источник: " + e(f.get("src") or "apipoint.ru") + (" (повторно из истории, бесплатно)" if paid in ("0", "0.00") else f", списано {e(paid)} ₽" if paid else ""))
    return "\n".join(lines)[:4000]


def restriction_facts(d):
    """Ответ gai+zalog → ограничения на регистрацию, розыск, залог. Формат источника gai в документации
    apipoint раскрыт только заглушкой ({"status": "ok"}), поэтому вытаскиваем по известным названиям
    полей, а сырой ответ сохраняем всегда — для проверки «можно ли переоформить» так безопаснее, чем
    молча ошибиться с разбором."""
    f = {"zalog": None, "restrictions": None, "restriction_list": [], "wanted": None, "raw_gai": None}

    def zalog():
        z = _src(d, "zalog").get("result") or {}
        f["zalog"] = z.get("zalog") if isinstance(z.get("zalog"), bool) else None

    def gai():
        g = _src(d, "gai")
        raw = g.get("result")
        if isinstance(raw, str):
            raw = json.loads(raw)
        f["raw_gai"] = raw
        node = raw if isinstance(raw, dict) else {}
        for key in ("restrictions", "Restrictions", "restrictionList", "ограничения"):
            v = node.get(key)
            if isinstance(v, list):
                f["restriction_list"] = v
                # пустой список — «ограничений нет» только при явном признаке успешного ответа,
                # иначе это может быть сбой источника, а не чистая машина
                ok = str(node.get("status", "")).lower() in ("ok", "success", "200") or node.get("found") is True
                f["restrictions"] = True if v else (False if ok else None)
                break
        else:
            for key in ("hasRestriction", "has_restriction", "restriction", "isRestricted", "restricted"):
                if isinstance(node.get(key), bool):
                    f["restrictions"] = node[key]
                    break
        for key in ("wanted", "isWanted", "stolen", "inWanted", "в_розыске"):
            if isinstance(node.get(key), bool):
                f["wanted"] = node[key]
                break

    for name, fn in (("залог", zalog), ("ГИБДД (ограничения/розыск)", gai)):
        _part(name, fn, f)
    return f


def restriction_text(v, f):
    """Текст сообщения по проверке ограничений/залога — всегда с сырым ответом ГИБДД, если готовые
    поля не распознаны: лучше дать проверить глазами, чем выдать неверное «можно переоформлять»."""
    e = html.escape
    lines = [f"🔓 <b>Ограничения и залог — лот №{v['n']}</b>", f"<code>{e(v.get('vin') or '')}</code>", ""]
    if f["restrictions"] is True:
        lines.append("⚠️ <b>Есть ограничения на регистрацию</b> — переоформить на покупателя пока нельзя.")
        for r in f["restriction_list"][:5]:
            if isinstance(r, dict):
                bits = [str(r[k]) for k in ("date", "Date", "type", "Type", "basis", "Basis", "region", "Region") if r.get(k)]
                if bits:
                    lines.append("  • " + e(", ".join(bits)[:200]))
    elif f["restrictions"] is False:
        lines.append("✅ Ограничений на регистрацию не найдено — похоже, можно переоформлять.")
    else:
        lines.append("ℹ️ Ограничения: ответ не распознан.")
    if f["wanted"] is True:
        lines.append("🚨 <b>Числится в розыске!</b>")
    elif f["wanted"] is False:
        lines.append("✅ В розыске не числится.")
    else:
        lines.append("ℹ️ Розыск: нет данных.")
    if f["zalog"] is True:
        lines.append("🔒 <b>Залог всё ещё числится.</b>")
    elif f["zalog"] is False:
        lines.append("✅ Залогов не найдено.")
    else:
        lines.append("ℹ️ Залог: нет данных.")
    if None in (f["restrictions"], f["wanted"], f["zalog"]):
        lines += ["", "⚠️ Часть ответа не распознана — не считайте это разрешением на переоформление, "
                      "проверьте запреты на fssp.gov.ru (по номеру ИП), залог — на reestr-zalogov.ru. Сырой ответ отправлен владельцу в личку."]
    if f.get("bad"):
        lines.append(f"\n⚠️ Не разобрано: {e(', '.join(f['bad']))}")
    lines += ["", "Источник: apipoint.ru (ГИБДД + залог). Перед переоформлением всё равно сверьтесь в ГИБДД/у нотариуса."]
    return "\n".join(lines)[:4000]


def raw_dump(f, limit=3500):
    """Сырой ответ ГИБДД для владельца в личку (не в общую тему): экранирован, <pre> не разрывается."""
    if f.get("raw_gai") is None:
        return None
    body = html.escape(json.dumps(f["raw_gai"], ensure_ascii=False))[:limit]
    return f"Сырой ответ ГИБДД (apipoint gai):\n<pre>{body}</pre>"
