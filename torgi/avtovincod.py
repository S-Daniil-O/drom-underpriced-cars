"""Проверка по VIN через avtovincod.ru: один заказ /report собирает все разделы, ДТП из ГИБДД идут
до 40 минут — заказ хранится в состоянии бота и опрашивается бесплатно, пока не будет готов.
Ответ разбирается в тот же словарь фактов, что раньше давал apipoint, — текст и PDF общие (apipoint.text, apipoint_pdf).
Документация: https://avtovincod.ru/docs/ (метод /report — https://avtovincod.ru/docs/report/).
"""
import ipaddress
import json
import os
import re
import socket
from datetime import datetime
from urllib.parse import urlsplit

import requests

import apipoint

URL = "https://api.avtovincod.ru/report"
BLOCKS = ("score,accidents_rt,accidents,hidden_damage,europrotocol,pledge,probeg,lizing,osago_history,taxi,"
          "offers,nomerogram,decode,elpts,recalls,lawsuits")
MAX_COST = 90            # ₽ за один отчёт, самое большее (сейчас по прайсу ~75 ₽); дороже сервис не выполнит
WAIT_MIN = 45            # дольше ДТП из ГИБДД не ждём (по документации — до 40 минут)
_HDR = re.compile(r"[\w.:-]{8,128}")


def token():
    return os.environ.get("AVTOVINCOD_TOKEN", "").strip()


def _h():
    return {"Authorization": "Bearer " + token()}


def _why(r):
    """Код и текст отказа из ответа сервиса — без токена."""
    try:
        d = r.json()
    except ValueError:
        return ""
    if not isinstance(d, dict):
        return ""
    t = f"{d.get('code') or ''} {d.get('error') or ''}".strip()
    return t.replace(token(), "***")[:200] if token() else t[:200]


def order(vin, key=None):
    """Заказать отчёт. Ждёт до ~100 с; ответ status=done (готов) или running (id — опрашивать poll)."""
    body = {"vin": vin, "blocks": BLOCKS, "max_cost": MAX_COST, "wait": 100}
    h = _h()
    if key and _HDR.fullmatch(key):
        h["Idempotency-Key"] = key        # повтор того же заказа после сбоя сети не списывает второй раз
    r = requests.post(URL, json=body, headers=h, timeout=130)
    if r.status_code not in (200, 202):
        raise ValueError(f"avtovincod: HTTP {r.status_code} {_why(r)}")
    d = r.json()
    if not isinstance(d, dict) or not d.get("id"):
        raise ValueError("avtovincod: ответ без номера отчёта")
    return d


def poll(rid, wait=0):
    """Состояние заказа (бесплатно). None — сервис отчёт не нашёл (устарел)."""
    r = requests.get(URL, params={"id": rid, "wait": wait}, headers=_h(), timeout=wait + 40)
    if r.status_code == 404:
        return None
    if r.status_code not in (200, 202):
        raise ValueError(f"avtovincod: HTTP {r.status_code} {_why(r)}")
    d = r.json()
    return d if isinstance(d, dict) else None


def cancel(rid):
    """Остановить недоделанные разделы (их не спишут) — когда ждать дальше нет смысла."""
    try:
        requests.post(URL, params={"id": rid, "cancel": 1}, headers=_h(), timeout=30)
    except requests.RequestException:
        pass


def photo_ok(url):
    """Картинку можно скачивать: https, обычное имя сайта, адрес в интернете (не внутренняя сеть)."""
    try:
        u = urlsplit(str(url or ""))
        host = u.hostname or ""
        if u.scheme != "https" or "." not in host or u.port not in (None, 443) or u.username or u.password:
            return False
        try:
            ipaddress.ip_address(host)
            return False                       # голый IP-адрес — не картинка с сайта
        except ValueError:
            pass
        return all(ipaddress.ip_address(a[4][0]).is_global for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP))
    except (OSError, ValueError, UnicodeError):
        return False


# ---------------------------------------------------------------- разбор
def _d(x):
    """Дата из «2024-02-16», «16.02.2024 15:44», «2024-03-15 14:30» → datetime или None."""
    s = str(x or "")
    m = re.search(r"(\d{4})-(\d\d)-(\d\d)", s) or None
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"(\d\d)\.(\d\d)\.(\d{4})", s)
        if not m:
            return None
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        dt = datetime(y, mo, d)
    except ValueError:
        return None
    return dt if dt.year >= 1950 else None


def _dt(x):
    """«2024-08-13 13:00» → «13.08.2024 13:00» (как у Дрома); другое — как есть."""
    m = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)(?:[ T](\d\d:\d\d))?.*", str(x or "").strip())
    return f"{m.group(3)}.{m.group(2)}.{m.group(1)}" + (f" {m.group(4)}" if m.group(4) else "") if m else _s(x, 20)


def _s(x, n=120):
    return str(x).strip()[:n] if isinstance(x, (str, int, float)) and str(x).strip() else ""


def _n(x):
    try:
        v = int(float(str(x).replace(" ", "")))
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _l(x):
    return [i for i in x if isinstance(i, dict)] if isinstance(x, list) else []


def blocks(rep):
    """{код раздела: (статус, данные)}; данные — словарь ответа метода или {}."""
    out = {}
    for b in _l((rep or {}).get("blocks")):
        data = b.get("data") if isinstance(b.get("data"), dict) else {}
        out[str(b.get("code"))] = (str(b.get("status") or ""), data)
    return out


def _ok(bl, code):
    """Данные раздела, если сервис ответил (done/not_found и success=1), иначе None."""
    st, data = bl.get(code, ("", {}))
    if st == "not_found":
        return {}
    if st == "done" and data.get("success") in (1, True):
        return data
    return None


def facts(rep):
    """Отчёт /report → словарь фактов в формате apipoint.facts (+ разделы, которых у apipoint не было)."""
    f = {"price": None, "balance": None, "mileage": None, "history": [], "rollback": False,
         "offers": [], "dtp": [], "dtp_known": False, "dtp_live": False, "owners": [], "zalog": None, "photos": [], "vehicle": {}, "to": [],
         "restrictions": None, "restriction_list": [], "wanted": None, "ip_numbers": [],
         "plate": "", "pts": {}, "owner_periods": [], "pledges": [], "leasing": [], "decode": {}, "recalls": [],
         "recalls_known": False, "utilization": None, "customs": [], "customs_known": False, "elpts": None,
         "to_cards": [], "taxi": None, "carsharing": None, "plate_photos": [],
         "to_known": False, "to_from_cache": False, "leasing_known": False, "dtp_asof": None, "restr_asof": None,
         "sources": {}, "src": "avtovincod.ru",
         "repairs": [], "damage": [], "damage_known": False, "euro": [], "euro_known": False,
         "courts": [], "courts_known": False, "osago": [], "osago_known": False}
    bl = blocks(rep)
    f["sources"] = {k: ("ok" if s in ("done", "not_found") else s or "?") for k, (s, _) in bl.items()}
    cost = (rep or {}).get("cost") or {}
    f["price"] = cost.get("charged")
    bal = [x["billing"].get("balance") for _, x in bl.values() if isinstance(x.get("billing"), dict) and x["billing"].get("balance") is not None]
    f["balance"] = min(bal) if bal else None
    hist = []
    plates = []              # (дата, номер) — самый свежий номер из ОСАГО и техосмотров

    def score():
        d = _ok(bl, "score")
        if d is None:
            return
        rec = d.get("record") if isinstance(d.get("record"), dict) else {}
        today = datetime.now()
        if d.get("success") in (1, True) and isinstance(d.get("status"), dict):
            s = d["status"]
            rl = _l(d.get("restrictions"))
            if isinstance(s.get("restricted"), bool):
                f["restrictions"] = s["restricted"] or bool(rl)
                f["restr_asof"] = today
            if isinstance(s.get("wanted"), bool):
                f["wanted"] = s["wanted"] or s.get("spec_wanted") is True or bool(_l(d.get("searches")))
            f["restriction_list"] = [{"date": _dt(r.get("enforcement_date") or r.get("date")), "type": _s(r.get("restriction_name"), 120),
                                      "region": _s(r.get("region"), 60),
                                      "osnOgr": "; ".join(x for x in (_s(r.get("organization_name"), 80), _s(r.get("reasons"), 160)) if x)}
                                     for r in rl]
            f["ip_numbers"] = sorted({_s(r.get("enforcement_number"), 40) for r in rl if _s(r.get("enforcement_number"), 40)}
                                     | set(apipoint.ip_numbers(rl)))
        kinds = {"физическое лицо": "Физическое лицо", "юридическое лицо": "Юридическое лицо"}
        raw = [{"who": kinds.get(_s(p.get("personType"), 40).lower(), _s(p.get("personType"), 40)),
                "from": _d(p.get("from")), "to": _d(p.get("to")), "region": "", "op": ""}
               for p in _l(rec.get("ownershipPeriods"))]
        f["reg_periods"] = len(raw)
        f["owner_periods"] = merge_periods(raw)
        sts, pts = rec.get("sts") if isinstance(rec.get("sts"), dict) else {}, rec.get("pts") if isinstance(rec.get("pts"), dict) else {}
        drive = {"1": "Задний", "2": "Передний", "3": "Полный"}
        for label, x in (("ПТС", _s(pts.get("num"), 30) + (f" от {_s(pts.get('date'), 10)}" if pts.get("date") and pts.get("num") else "")),
                         ("СТС", _s(sts.get("num"), 30)), ("Номер двигателя", rec.get("engineNum")),
                         ("Номер кузова", rec.get("bodyNumber")), ("Марка, модель", rec.get("model")), ("Год выпуска", rec.get("year")),
                         ("Цвет", _s(rec.get("color"), 30).capitalize()), ("Объём двигателя, см³", rec.get("engineVolume")),
                         ("Мощность, л.с.", _s(rec.get("powerHp"), 10).removesuffix(".0")), ("Двигатель", rec.get("engineType")),
                         ("Тип ТС", rec.get("vehicleType")), ("Привод", drive.get(_s(rec.get("driveUnitType"), 3)))):
            if _s(x, 80):
                f["pts"][label] = _s(x, 80)
        for label, x in (("Категория", rec.get("category")), ("Экологический класс", rec.get("ecologyClass")),
                         ("Статус регистрации", rec.get("recordStatus")), ("Последнее рег. действие", rec.get("lastRegAction")),
                         ("Утильсбор", rec.get("utilizStatus"))):
            if _s(x, 80):
                f["vehicle"][label] = _s(x, 80)
        if apipoint.norm_plate(rec.get("regNumber")):
            plates.append((datetime.max, apipoint.norm_plate(rec["regNumber"])))

    def dtp():
        d = _ok(bl, "accidents_rt")
        if d is not None and (d.get("status") in (None, "done")):
            f["dtp_known"] = f["dtp_live"] = True
            f["dtp_asof"] = _d(d.get("checkedAt"))
            for a in _l(d.get("records")):
                others = [" ".join(x for x in (_s(p.get("brand"), 40), _s(p.get("plate"), 12)) if x) + (f" ({_s(p.get('role'), 20).lower()})" if p.get("role") else "")
                          for p in _l(a.get("participants"))]
                f["dtp"].append({"date": _dt(a.get("date")), "type": _s(a.get("type"), 80), "region": _s(a.get("place"), 100),
                                 "car": "", "damage": _s(a.get("damage"), 300), "role": _s(a.get("ownRole"), 30),
                                 "number": _s(a.get("reference"), 30), "injured": _n(a.get("injured")), "deaths": _n(a.get("deaths")),
                                 "others": [o for o in others if o.strip()][:4]})
            return
        d = _ok(bl, "accidents")           # живая проверка не ответила — архив ГИБДД (может быть старым)
        if d is None or d.get("notInArchive"):
            return
        f["dtp_known"] = True
        f["dtp_asof"] = _d(d.get("checkedAt"))
        for a in _l(d.get("records")):
            f["dtp"].append({"date": _dt(a.get("date")), "type": _s(a.get("type"), 80),
                             "region": ", ".join(x for x in (_s(a.get("region"), 60), _s(a.get("place"), 60)) if x),
                             "car": " ".join(x for x in (_s(a.get("brand"), 30), _s(a.get("model"), 30)) if x),
                             "damage": _s(a.get("damageDescription") or a.get("damage") or a.get("damageState"), 300),
                             "role": "", "number": _s(a.get("number"), 30), "injured": None, "deaths": None, "others": []})

    def hidden():
        d = _ok(bl, "hidden_damage")
        if d is None:
            return
        f["damage_known"] = True
        for ev in _l(d.get("events")):
            t = ev.get("type")
            if t == "repair_estimate":
                c = ev.get("costs") if isinstance(ev.get("costs"), dict) else {}
                f["repairs"].append({"date": _d(ev.get("date")), "total": _s(c.get("total"), 60),
                                     "costs": {k: _s(c.get(k), 60) for k in ("parts", "labor", "paint") if _s(c.get(k), 60)},
                                     "works": [(_s(w.get("name"), 80), [_s(i, 120) for i in (w.get("items") or []) if _s(i, 120)][:40])
                                               for w in _l(ev.get("works"))]})
            else:
                kinds = {"accident": "ДТП", "accident_abroad": "ДТП за границей", "insurance_payment": "Страховая выплата",
                         "salvage_auction": "Аварийный аукцион"}
                dmg = ev.get("damage")
                bits = [_s(ev.get("kind"), 60), _s(ev.get("country"), 40), _s(ev.get("region"), 60),
                        ", ".join(_s(x, 40) for x in dmg) if isinstance(dmg, list) else _s(dmg, 200),
                        _s(ev.get("car"), 60), f"пробег {ev['mileage_km']:,} км".replace(",", " ") if _n(ev.get("mileage_km")) else ""]
                f["damage"].append({"date": _d(ev.get("date")) or (datetime(int(ev["year"]), 1, 1) if _n(ev.get("year")) else None),
                                    "year_only": not ev.get("date") and bool(_n(ev.get("year"))),
                                    "kind": kinds.get(t, _s(t, 40)), "text": ", ".join(b for b in bits if b),
                                    "photos": [p["url"] for p in _l(ev.get("photos")) if isinstance(p.get("url"), str)][:6]})
        f["repairs"].sort(key=lambda r: r["date"] or datetime.min)
        f["damage"].sort(key=lambda r: r["date"] or datetime.min)

    def euro():
        d = _ok(bl, "europrotocol")
        if d is None:
            return
        f["euro_known"] = True
        f["euro"] = [{"date": _d(x.get("date")), "insurer": _s(x.get("insurer"), 80), "case": _s(x.get("caseId"), 30)}
                     for x in _l(d.get("items"))]

    def pledge():
        d = _ok(bl, "pledge")
        if d is None:
            return
        recs = _l(d.get("records"))
        for z in recs:
            names = [_s(p.get("name"), 120) for p in _l(z.get("pledgees"))]
            f["pledges"].append({"date": _d(z.get("register_date") or z.get("start_date")), "pledgee": "; ".join(n for n in names if n),
                                 "number": _s(z.get("number"), 40), "removed": z.get("status") != "active"})
        f["zalog"] = any(not p["removed"] for p in f["pledges"]) or (_n(d.get("active_count")) or 0) > 0

    def probeg():
        d = _ok(bl, "probeg")
        if d is None:
            return
        f["to_known"] = True
        for r in _l(d.get("records")):
            dt, km = _d(r.get("date_of_diagnosis")), _n(r.get("car_mileage"))
            if not dt:
                continue
            f["to"].append(dt)
            f["to_cards"].append({"date": dt, "until": _d(r.get("date_of_validity")), "num": _s(r.get("eaisto_number"), 30), "km": km})
            if km:
                hist.append((dt, km, "техосмотр"))
            if apipoint.norm_plate(r.get("car_number")):
                plates.append((dt, apipoint.norm_plate(r["car_number"])))

    def lizing():
        d = _ok(bl, "lizing")
        if d is None:
            return
        f["leasing_known"] = True
        for x in _l(d.get("records")):
            lessor = ", ".join(_s(p.get("name"), 80) for p in _l(x.get("lessors")) if _s(p.get("name"), 80))
            f["leasing"].append({"date": _d(x.get("dateStart")),
                                 "who": (lessor or "лизингодатель не указан") + ("" if x.get("isActive") else " — договор прекращён"),
                                 "link": None})

    def osago():
        d = _ok(bl, "osago_history")
        if d is None:
            return
        f["osago_known"] = True
        for p in _l(d.get("policies")):
            start = _d(p.get("startDate"))
            f["osago"].append({"start": start, "end": _d(p.get("endDate")), "company": _s(p.get("companyName"), 80),
                               "number": " ".join(x for x in (_s(p.get("policySerial"), 5), _s(p.get("policyNumber"), 20)) if x),
                               "active": p.get("isActive") is True, "purpose": _s(p.get("purpose"), 40),
                               "drivers": "ограничен" + (f" ({p['driversCount']})" if _n(p.get("driversCount")) else "") if p.get("driversLimited") is True
                               else "без ограничений" if p.get("driversLimited") is False else "",
                               "owner": _s(p.get("ownerType"), 30), "plate": apipoint.norm_plate(p.get("regNumber")),
                               "region": _s(p.get("region"), 60)})
            if apipoint.norm_plate(p.get("regNumber")) and start:
                plates.append((start, apipoint.norm_plate(p["regNumber"])))
        seen, uniq = set(), []          # один полис бывает в ответе дважды (с разными госномерами)
        for p in sorted(f["osago"], key=lambda p: p["start"] or datetime.min, reverse=True):
            k = (p["number"], p["start"])
            if k not in seen:
                seen.add(k)
                uniq.append(p)
        f["osago"] = uniq

    def taxi():
        d = _ok(bl, "taxi")
        if d is None:
            return
        recs = _l(d.get("records"))
        f["taxi"] = {"found": d.get("isTaxi") is True or bool(recs),
                     "numbers": [x for x in (", ".join(y for y in (f"разрешение № {_s(r.get('permitNumber'), 20)}" if _n(r.get("permitNumber")) else "",
                                                                     _s(r.get("regionName"), 40),
                                                                     f"{_dt(r.get('dateFrom'))}–{_dt(r.get('dateTo'))}" if r.get("dateFrom") else "") if y)
                                             for r in recs) if x][:5],
                     "orgs": []}

    def offers():
        d = _ok(bl, "offers")
        if d is None:
            return
        for o in _l(d.get("records")):
            dt, km = _d(o.get("date")), _n(o.get("mileage"))
            if dt and km:
                hist.append((dt, km, "объявление"))
            url = o.get("url") if isinstance(o.get("url"), str) and re.fullmatch(r"https://[^\s'\"<>]+", o["url"]) else None
            f["offers"].append({"date": dt, "price": _n(o.get("price")), "km": km, "city": _s(o.get("city"), 40), "url": url,
                                "sold": o.get("sold") is True, "damaged": o.get("damaged") is True,
                                "images": [u for u in (o.get("photos") or []) if isinstance(u, str) and u.startswith("https://")][:4],
                                "descr": _s(o.get("description"), 300), "volume": _s(o.get("volume"), 60), "hp": _n(o.get("horsepower"))})
        f["offers"].sort(key=lambda o: o["date"] or datetime.min, reverse=True)
        f["photos"] = [u for o in f["offers"] for u in o["images"]][:9]

    def nomerogram():
        d = _ok(bl, "nomerogram")
        if d is None:
            return
        f["plate_photos"] = [u for u in (d.get("photos") or []) if isinstance(u, str) and u.startswith("https://")][:9]

    def decode():
        d = _ok(bl, "decode")
        if d is None:
            return
        vs = _l(d.get("variants"))
        if not vs:
            return
        x = vs[0]
        eng = x.get("engine") if isinstance(x.get("engine"), dict) else {}
        tr = x.get("transmission") if isinstance(x.get("transmission"), dict) else {}
        asm = x.get("assembly") if isinstance(x.get("assembly"), dict) else {}
        countries = {"Germany": "Германия", "Russia": "Россия", "Japan": "Япония", "Korea": "Корея", "China": "Китай", "USA": "США"}
        cities = sorted({_s((v.get("assembly") or {}).get("city"), 40) for v in vs if isinstance(v.get("assembly"), dict)} - {""})
        for label, val in (("Модель", x.get("title")), ("Кузов", " ".join(y for y in (_s(x.get("bodyName"), 20), _s(x.get("generation"), 10)) if y)),
                           ("Страна сборки", countries.get(_s(asm.get("country"), 30), _s(asm.get("country"), 30))),
                           ("Завод", " или ".join(cities) if len(vs) > 1 and not d.get("confirmed") else _s(asm.get("city"), 40)),
                           ("Двигатель", " ".join(y for y in (_s(eng.get("series"), 20), _s(eng.get("fuelText"), 20),
                                                              f"{eng['volumeCcm']} см³" if _n(eng.get("volumeCcm")) else "",
                                                              f"{round(float(eng['powerPs']))} л.с." if _n(eng.get("powerPs")) else "") if y)),
                           ("Коробка", _s(tr.get("text"), 30)), ("Привод", {"4WD": "полный", "FWD": "передний", "RWD": "задний"}.get(_s(x.get("drive"), 5), "")),
                           ("Экокласс", _s(eng.get("emission"), 20)),
                           ("Годы выпуска модели", f"{(x.get('years') or {}).get('start')}–{(x.get('years') or {}).get('finish')}"
                            if isinstance(x.get("years"), dict) and x["years"].get("start") else ""),
                           ("Контрольная цифра", {"passed": "верна", "absent": "нет (не обязательна)", "failed": "НЕ сходится"}.get(_s(x.get("checkDigit"), 10), ""))):
            if _s(val, 80):
                f["decode"][label] = _s(val, 80)

    def elpts():
        d = _ok(bl, "elpts")
        if d is None:
            return
        r = (_l(d.get("records")) or [{}])[0]
        f["elpts"] = {"found": bool(_l(d.get("records"))), "status": _s(r.get("restrictions_status"), 60), "type": _s(r.get("type"), 60)}

    def recalls():
        d = _ok(bl, "recalls")
        if d is None:
            return
        f["recalls_known"] = True
        f["recalls"] = [{"date": _dt(r.get("date")), "reasons": _s(r.get("reason"), 300), "what": _s(r.get("manufacturer"), 80)}
                        for r in _l(d.get("records"))]

    def courts():
        d = _ok(bl, "lawsuits")
        if d is None:
            return
        f["courts_known"] = True
        for x in _l(d.get("items")):
            f["courts"].append({"date": _d(x.get("RegistrationDate")), "case": _s(x.get("CaseNumber"), 40), "court": _s(x.get("Court"), 80),
                                "type": _s(x.get("Type"), 40),
                                "what": "; ".join(_s(c, 160) for c in (x.get("ContentTypes") or []) if _s(c, 160)),
                                "url": x["CaseUrl"] if isinstance(x.get("CaseUrl"), str) and x["CaseUrl"].startswith("https://kad.arbitr.ru/") else None})
        f["courts"].sort(key=lambda c: c["date"] or datetime.min, reverse=True)

    for name, fn in (("ГИБДД", score), ("ДТП", dtp), ("скрытые повреждения", hidden), ("европротоколы", euro), ("залог", pledge),
                     ("техосмотры", probeg), ("лизинг", lizing), ("ОСАГО", osago), ("такси", taxi), ("объявления", offers),
                     ("Номерограм", nomerogram), ("расшифровка", decode), ("ЭПТС", elpts), ("отзывные", recalls), ("суды", courts)):
        apipoint._part(name, fn, f)
    if plates:
        dt, f["plate"] = max(plates)
        f["plate_asof"] = dt if dt != datetime.max else None
    f["to_cards"].sort(key=lambda c: c["date"])
    hist = sorted(set(hist))
    f["history"] = hist
    f["rollback"] = any(b[1] + 3000 < a[1] for i, a in enumerate(hist) for b in hist[i + 1:])
    if hist:
        f["mileage"] = hist[-1][1]
    f["to"] = sorted(set(f["to"]))
    return f


def merge_periods(raw):
    """Периоды регистрации, идущие встык (конец одного = начало следующего) у того же типа владельца,
    склеиваются: так ГИБДД отмечает замену номера, ПТС или СТС, а не нового владельца (так же считает Дром)."""
    out = []
    for p in sorted(raw, key=lambda p: p["from"] or datetime.min):
        last = out[-1] if out else None
        if last and last["who"] == p["who"] and last["to"] and p["from"] and last["to"] == p["from"]:
            last["to"] = p["to"]
            last["op"] = "с перерегистрацией"
        else:
            out.append(dict(p))
    return out


def pending(rep):
    """Разделы, которые ещё не готовы."""
    return [k for k, (s, _) in blocks(rep).items() if s in ("queued", "waiting", "running")]


def dump(rep):
    """Короткая запись для лога: статусы разделов и списание."""
    return json.dumps({k: s for k, (s, _) in blocks(rep).items()}, ensure_ascii=False) + f" {((rep or {}).get('cost') or {}).get('charged')} ₽"
