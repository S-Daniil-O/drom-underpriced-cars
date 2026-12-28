"""Банкротные торги: легковые авто на публичном предложении (торги на понижение)
с площадок ЦДТ (torgi.cdtrf.ru) и МЭТС (m-ets.ru).

Для каждого лота: начальная цена, конечная (минимальная) цена публичного
предложения и рыночная цена (медиана объявлений Drom по марке/модели/году).
Отбираем лоты, где минимальная цена ниже рыночной более чем на 50%, отсеиваем
битые/проблемные (BAD_PATTERNS), сохраняем в data/ и (с флагом --post) публикуем
в Telegram. Все настройки — в блоке «НАСТРОЙКИ» ниже. Подробно: torgi/README.md

Запуск:
    .venv/bin/python torgi/torgi_monitor.py            # только собрать и показать
    .venv/bin/python torgi/torgi_monitor.py --post     # + опубликовать все новые пачками по BATCH_SIZE
    .venv/bin/python torgi/torgi_monitor.py --post --limit=5   # опубликовать не больше 5
    .venv/bin/python torgi/torgi_monitor.py --post --cached   # без нового сбора
"""
import base64
import collections
import html
import itertools
import json
import os
import re
import shutil
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin

import requests
try:
    from dotenv import load_dotenv
except ImportError:  # на iMac без python-dotenv: токен там не нужен
    def load_dotenv(*a, **k):
        return False

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DEALS_FILE = DATA / ("torgi_nis_deals.json" if "--source=nis" in sys.argv else "torgi_deals.json")
POSTED_FILE = Path(os.environ.get("TORGI_POSTED_FILE") or DATA / "torgi_posted.json")
MARKET_CACHE_FILE = DATA / "torgi_market_cache.json"

# ============================== НАСТРОЙКИ ==============================
# Порог скидки: лот берём, если минимальная цена < MAX_RATIO * рыночной.
# 0.5 = ниже рынка более чем на 50%; 0.4 = более чем на 60% и т.д.
MAX_RATIO = 0.5
# Канал «ТОРГИ НИС»: порог мягче — берём лоты, где минимальная цена ниже рынка хотя бы на 30%.
NIS_MAX_RATIO = 0.7
# Минимальный год выпуска: машины старше не публикуются.
# Если год распознать не удалось — лот публикуется с пометкой «год не указан» (отбор вручную).
MIN_YEAR = 2010
NIS_MIN_YEAR = 2005     # каналы «ТОРГИ НИС» и «Торги Сканлот» — машины от 2005 года
SOFT_SOURCES = {"НИС", "Сканлот"}   # для них мягче порог цены и год


def min_year(lot):
    return NIS_MIN_YEAR if lot.get("source") in SOFT_SOURCES else MIN_YEAR
# Отсев «слишком дешёвых»: мин. цена < MIN_RATIO * рынка — обычно ошибка распознавания.
MIN_RATIO = 0.05
# Публикация: пачками по BATCH_SIZE постов, между пачками пауза BATCH_PAUSE_MIN минут.
# Публикуется всё подходящее, что ещё не выкладывали.
BATCH_SIZE = 20
# Не больше стольких новых постов в основной канал за один день (лучшие — первыми:
# Воронеж, Черноземье, большая скидка); остальное уйдёт в следующие дни. 0 — без лимита.
# Горящие («Крайние предложения торги») не ограничиваются — у них короткий срок.
MAIN_DAILY_LIMIT = 100
BATCH_PAUSE_MIN = 15
# Пауза между отдельными постами, сек (Telegram ограничивает ~20 постов/мин в канал).
POST_PAUSE_SEC = 4
# Признаки битых / проблемных машин. Если в описании лота встречается любое
# из этих выражений — лот НЕ публикуется. Регулярные выражения, нижний регистр.
BAD_PATTERNS = [
    # повреждения, ДТП, пожар, вода
    r"бит(ый|ая|ое|ые)\b", r"\bдтп\b", r"авари", r"поврежд", r"деформ", r"пожар", r"сгор",
    r"обгор", r"горел", r"затоп", r"утоп", r"тотал", r"годные остатки",
    # техническое состояние
    r"не на ходу", r"не заводит", r"неисправ", r"не исправ", r"не работает", r"требу\w* ремонт",
    r"нужда\w* в ремонте", r"требуется замена", r"нужна замена", r"неудовлетворительн",
    r"разукомплект", r"в разобранном", r"на запчаст", r"утилиз", r"не подлежит восстановлению",
    r"коррози", r"гнил", r"ржав", r"стуч", r"дым", r"течь", r"не эксплуатир",
    r"без двигател", r"отсутству\w* (двигател|кпп|коробк|колес|акб|аккумулятор|стекл|сидень)",
    # проблемы с документами/ключами/розыском
    r"без (птс|документ|ключ)", r"отсутству\w* (птс|паспорт|документ|ключ|свидетельств)",
    r"дубликат птс", r"в розыске", r"местонахождение\w* неизвестн", r"не передан", r"не установлен\w* местонахожд",
]
# Фразы-отрицания, которые вырезаются перед проверкой («без повреждений» — не повод отсеивать).
GOOD_PHRASES = [r"без повреждений", r"повреждений нет", r"не имеет повреждений", r"не бит\w*",
                r"дтп не было", r"в дтп не участвовал\w*", r"без дтп", r"в аварии не был\w*",
                r"аварийн\w* вызов\w*", r"возможны (иные )?(скрытые )?повреждения"]
# Сколько часов хранить цены Drom по каждой модели. Drom ограничивает частые запросы,
# поэтому цены обновляются раз в 3 дня, а новые модели запрашиваются сразу.
MARKET_CACHE_HOURS = 72
# Если площадка торгов не отвечает — сколько раз пробовать и с какой паузой (мин).
NET_RETRIES = 4
NET_RETRY_PAUSE_MIN = 10
# «Горящие» лоты (второй канал «Крайние предложения торги»): до конца приёма заявок
# по минимальной цене осталось от HOT_MIN_DAYS до HOT_MAX_DAYS дней, а текущая цена
# не выше HOT_MAX_PRICE_RATIO × минимальной. Отбираются из тех же лотов (2010+, не битые,
# ниже рынка > 50%).
HOT_MAX_DAYS = 14
HOT_MIN_DAYS = 2
HOT_MAX_PRICE_RATIO = 1.2
# «Последний шанс»: горящий лот, у которого до конца приёма заявок ≤ LAST_CALL_DAYS дней
# и заявок по данным площадки нет. Публикуется отдельным постом (даже если лот уже был
# в канале как горящий), с пометкой 🚨 и хэштегом #беззаявок.
LAST_CALL_DAYS = 7
# Расстояние: публикуются только лоты из регионов не дальше MAX_KM км по дороге от Воронежа
# (чтобы машину можно было пригнать своим ходом). Регион не распознан — лот не публикуется.
MAX_KM = 1000
# Примерное расстояние по дороге от Воронежа до областного центра, км. Ключ — основа названия
# региона (в нижнем регистре), как она встречается в карточках площадок.
REGION_KM = {
    "воронеж": 0, "липецк": 125, "тамбов": 225, "белгород": 260, "курск": 230, "орлов": 350,
    "тульск": 380, "рязан": 400, "брянск": 480, "калужск": 520, "москва": 520, "московск": 520,
    "пензенск": 480, "саратов": 520, "ростов": 570, "волгоград": 590, "мордов": 590,
    "луганск": 99999, "донецк": 99999,   # ЛНР, ДНР — исключены по решению (не публикуются)
    "тверск": 690, "владимир": 700, "смоленск": 760,
    "ярослав": 790, "ульянов": 720, "нижегород": 820, "самарск": 800, "ивановск": 820,
    "костром": 860, "чуваш": 860, "марий": 960, "калмык": 850, "краснодар": 850, "адыге": 920,
    "ставрополь": 950, "астрахан": 960, "вологод": 980, "запорож": 99999,   # Запорожская — исключена
    # дальше 1000 км (не публикуются) — для понятных сообщений в логе
    "татарстан": 1030, "новгород": 1050, "карачаево": 1050, "кабардино": 1150, "херсон": 1050,
    "крым": 1100, "севастополь": 1150, "псков": 1150, "ленинград": 1200, "санкт": 1200,
    "петербург": 1200, "оренбург": 1200, "киров": 1200, "удмурт": 1300, "башкорт": 1350,
    "пермск": 1450, "коми": 1600, "карел": 1500, "архангел": 1500, "мурман": 2000,
}


assert {"тверск", "владимир", "смоленск", "воронеж", "москва", "запорож"} <= set(REGION_KM), "таблица REGION_KM повреждена"


def region_km(d):
    """Расстояние до региона лота по дороге от Воронежа (км) или None, если регион не распознан."""
    txt = ((d.get("region_name") or "") + " | " + (d.get("region") or "")).lower().replace("ё", "е")
    if "нижегород" in txt or "нижний новгород" in txt or "н. новгород" in txt:   # не путать с Новгородской
        return REGION_KM["нижегород"]
    if re.search(r"(^|[\s,(|])г\.?\s*москва\b|^москва\b|\|\s*москва\b", txt):
        return REGION_KM["москва"]
    best = None
    for stem, km in REGION_KM.items():
        m = re.search(r"(?<![а-я])" + stem, txt)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), km)
    return best[1] if best else None


# Хэштеги в постах. Порог «суперцены»: минимальная цена ниже рынка не меньше чем на SUPER_DISCOUNT.
SUPER_DISCOUNT = 0.80
HOME_REGION = "Воронежская"   # #Воронеж
NEAR_REGIONS = ["Воронежская", "Белгородская", "Липецкая", "Курская", "Тамбовская", "Орловская"]  # #Черноземье
# Площадки и категории
USE_CDT = True     # torgi.cdtrf.ru
USE_METS = True    # m-ets.ru
USE_TG = True      # bankrot.torggroup.org (ТоргГрупп)
USE_PROFIT = True  # etp-profit.ru (Профит)
USE_APRO = True  # АукционПРО (au-pro.ru)
USE_ITENDER = True  # АрбБитЛот и Южная ЭТП (площадки на движке iTender)
# ======================================================================

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
# Сканлот обрывает соединение, если программа выдаёт себя за Chrome; честное имя программы пропускает
SCAN_UA = "torgi-monitor/1.0 (+private bankruptcy auction monitor)"
TG_TOKEN = os.environ.get("TORGI_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TORGI_CHAT_ID", "-1004451259528")


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def money(v):
    return f"{int(round(v)):,}".replace(",", " ") + " ₽"


def to_float(s):
    if s is None:
        return None
    s = str(s).replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


# ---------------------------------------------------------------- ЦДТ (cdtrf)
CDT_API = "https://torgi.cdtrf.ru/api/"


_cdt_regions = {}
_cdt_regions_tries = [0]


def cdt_region_name(region_id):
    """Название региона ЦДТ по id (справочник Catalog/Region; не больше 3 попыток за запуск)."""
    if not _cdt_regions and _cdt_regions_tries[0] < 3:
        _cdt_regions_tries[0] += 1
        try:
            r = requests.get(CDT_API + "Catalog/Region", headers={"User-Agent": UA}, timeout=30).json()
            items = r.get("items", []) if isinstance(r, dict) else []
            _cdt_regions.update({x["id"]: x["displayText"] for x in items
                                 if isinstance(x, dict) and "id" in x and "displayText" in x})
        except Exception as e:  # noqa: BLE001 — справочник не должен ронять сбор
            log(f"ЦДТ: справочник регионов недоступен ({e})")
    try:
        return _cdt_regions.get(int(region_id), "")   # в карточке лота id региона — строка
    except (TypeError, ValueError):
        return ""


def cdt_list():
    s = requests.Session()
    s.headers["User-Agent"] = UA
    items, page = [], 1
    while True:
        r = s.get(CDT_API + "Trade/trades", params={
            "Declare": "true", "RecieveReq": "true", "TradeGo": "true",
            "Categories": 1,       # Легковой транспорт
            "TradeTypeIds": 3,     # Публичное предложение
            "TradeKind": 1,        # Банкротные торги
            "PageSize": 100, "PageNum": page}, timeout=120)   # с 11.2026 ЦДТ принимает не больше 100
        r.raise_for_status()
        d = r.json()
        items += d["items"]
        if len(items) >= d.get("totalCount", 0) or not d["items"]:
            break
        page += 1
    log(f"ЦДТ: {len(items)} лотов (легковые, публичное предложение, текущие)")
    return items


def _nuxt_lot(page):
    """Данные лота из блока __NUXT_DATA__ (с 11.2026 ЦДТ на Nuxt): плоский массив, где значения полей —
    номера других элементов. Разворачивает объект с ключом «lot»; нет его — None."""
    m = re.search(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        return None
    arr = json.loads(m.group(1))

    def val(i, depth=0):
        if not isinstance(i, int) or isinstance(i, bool) or i < 0 or i >= len(arr) or depth > 12:
            return None                       # отрицательные номера — undefined/NaN и т. п.
        x = arr[i]
        if isinstance(x, dict):
            return {k: val(v, depth + 1) for k, v in x.items()}
        if isinstance(x, list):
            if x and isinstance(x[0], str):   # обёртки Nuxt: ["Reactive", n], ["Date", "..."], ["Set", ...]
                return val(x[1], depth + 1) if len(x) == 2 and isinstance(x[1], int) else (x[1] if len(x) == 2 else None)
            return [val(v, depth + 1) for v in x]
        return x
    for i, x in enumerate(arr):
        if isinstance(x, dict) and "lot" in x:
            obj = val(i)
            if isinstance(obj.get("lot"), dict) and "lotScheduleItems" in obj["lot"]:
                return obj
    return None


LOT_CLOSED = re.compile(r"заверш|окончен|продан|отмен|не\s*состоял|состоял|подведен|аннулир|итог|"
                        r"при[её]м заявок (?:окончен|завершен)|договор", re.I)
LOT_PAUSED = re.compile(r"обработк|приостан|рассмотр|определени\w* участник", re.I)


def lot_state(status):
    """Статус лота на площадке → "closed" (торги прошли: завершены, продано, отменены, не состоялись),
    "paused" (приём заявок остановлен: обработка заявок, приостановлены) или None (идёт приём / не известно)."""
    s = (status or "").strip()
    if not s:
        return None
    if LOT_PAUSED.search(s):
        return "paused"
    if LOT_CLOSED.search(s):
        return "closed"
    return None


def lot_over(lot):
    """Последний период графика уже закончился (приём заявок по лоту завершён)."""
    from datetime import datetime
    end = lot_end(lot)
    return bool(end) and datetime.fromisoformat(end) < datetime.now()


def cdt_requests(obj):
    """Число заявок, как его показывает площадка: сумма по периодам (partRequestsPublic495).
    Общий счётчик allPartReqCount считает и отозванные/неподанные заявки (лот 397643: там 1, по периодам 0),
    поэтому он — только запасной вариант, если таблицы периодов нет. None — площадка не знает (-1)."""
    per = obj.get("partRequestsPublic495")
    if isinstance(per, list) and per:
        try:
            return sum(int(p.get("partRequestCount") or 0) for p in per)
        except (TypeError, ValueError, AttributeError):
            pass
    n = obj.get("allPartReqCount")
    return n if isinstance(n, int) and n >= 0 else None


def cdt_detail(item):
    url = f"https://torgi.cdtrf.ru/trades/{item['tradeId']}"
    for attempt in range(3):
        try:
            obj = _nuxt_lot(requests.get(url, headers={"User-Agent": UA}, timeout=60).text)
            if not obj:
                raise ValueError("в странице нет данных лота")
            break
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                log(f"ЦДТ {item['tradeId']}: не удалось разобрать карточку ({e})")
                return None
            time.sleep(2)
    lot = obj["lot"]
    prices = [to_float(x["price"]) for x in lot.get("lotScheduleItems") or []]
    prices = [p for p in prices if p]
    start = to_float(lot.get("priceBegin")) or item.get("priceBegin")
    if not prices:
        return None
    img = None
    imgs = sorted(lot.get("images") or [], key=lambda x: not x.get("isMain"))
    if imgs:
        img = (f"{CDT_API}LotImage/public?LotImageSize=Medium&ImageId={imgs[0]['id']}"
               f"&LotId={lot['tradeLotId']}&TradeId={lot['tradeId']}&_v={imgs[0]['version']}")
    return {
        "source": "ЦДТ", "id": f"cdt-{item['tradeId']}", "url": url,
        "title": strip_html(lot.get("lotInfo")) or item["name"],
        "description": strip_html((lot.get("description") or "") + " " + (lot.get("lotProcedure") or "")),
        "start_price": start, "current_price": item.get("currentPrice") or prices[0],
        "min_price": min(prices),
        "end_date": (lot.get("lotScheduleItems") or [{}])[-1].get("endTime", "")[:10],
        "status": obj.get("tradeStatusDescription"),
        "region": lot.get("location") or cdt_region_name(lot.get("regionID") or item.get("regionId")),
        "region_name": cdt_region_name(lot.get("regionID") or item.get("regionId")),
        "photos": [f"{CDT_API}LotImage/public?LotImageSize=Large&ImageId={i['id']}"
                   f"&LotId={lot['tradeLotId']}&TradeId={lot['tradeId']}&_v={i['version']}" for i in imgs],
        "image": img,
        "schedule": [[x.get("startTime", "")[:16], x.get("endTime", "")[:16], to_float(x.get("price"))]
                     for x in lot.get("lotScheduleItems") or [] if to_float(x.get("price"))],
        "deposit_info": (obj.get("requestDepositInfo") or "")[:200],
        "requests": cdt_requests(obj),
    }


# ---------------------------------------------------------------- МЭТС
def mets_list():
    s = requests.Session()
    s.headers["User-Agent"] = UA
    # С 10.2026 поиск МЭТС — GET /search?q=<base64(JSON фильтра)>&page=N (форма POST больше
    # не фильтрует категорию). Ключи как в SearchForm.js: отсортированы, категория — строка.
    flt = {"isbankr": "on", "ispub": "on", "search_category": "1", "stat[]": ["0", "1", "2"]}
    q = base64.b64encode(json.dumps(dict(sorted(flt.items())), separators=(",", ":")).encode()).decode().rstrip("=")
    first = s.get("https://m-ets.ru/search", params={"q": q}, timeout=120).text
    html_pages = [first]
    last = max([int(x) for x in re.findall(r"[?&]page=(\d+)", first)] or [1])
    if last > 200:   # фильтр категории не сработал — не тащим всю площадку
        raise requests.RequestException(f"МЭТС: фильтр категории не применился ({last} страниц)")
    p = 2
    while p <= last:
        html_pages.append(s.get("https://m-ets.ru/search", params={"q": q, "page": p}, timeout=120).text)
        last = max([last] + [int(x) for x in re.findall(r"[?&]page=(\d+)", html_pages[-1])])
        p += 1
    lots, seen = [], set()
    for page in html_pages:
        for card in re.split(r'<div data-topid=', page)[1:]:
            m = re.search(r'<a\s+href="(\d+-\d+)"', card)
            if not m or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            ctype = strip_html((re.search(r'class="comp-type">(.*?)</div>', card, re.S) or [None, ""])[1])
            cur = re.search(r'itemprop="price" content="([\d.]+)"', card)
            mn = re.search(r'class="price min"[^>]*>([\d \xa0]+)', card)
            st = re.search(r'class="cost tooltip"[^>]*>\s*<span>([\d\s\xa0]+)</span>', card)
            if not (cur and mn):
                continue  # не публичное предложение (нет минимальной цены)
            title = strip_html((re.search(r'class="comp-title"[^>]*>(.*?)</div>', card, re.S) or [None, ""])[1])
            desc = strip_html((re.search(r'class="description">(.*?)</div>', card, re.S) or [None, ""])[1])
            img = re.search(r'(?:data-src|src)="([^"]+\.(?:jpe?g|png|webp)[^"]*)"', card)
            lots.append({
                "source": "МЭТС", "id": f"mets-{m.group(1)}", "url": f"https://m-ets.ru/{m.group(1)}",
                "title": title, "description": desc[:3000],
                "start_price": to_float(st.group(1)) if st else None,
                "current_price": float(cur.group(1)),
                "min_price": to_float(mn.group(1)),
                "end_date": strip_html((re.search(r'class="comp-dates">.*?class="value">(.*?)</span>', card, re.S) or [None, ""])[1])[:10],
                "status": ctype.replace("Торги по банкротству. ", ""),
                "region": strip_html((re.search(r'search-item-location"><span>(.*?)</span>', card) or [None, ""])[1]),
                "image": urljoin("https://m-ets.ru/", img.group(1)) if img else None,
            })
    log(f"МЭТС: {len(lots)} лотов (легковые, публичное предложение, текущие), страниц {len(html_pages)}")
    return lots


def _mets_block(page, lot_url):
    """Кусок страницы МЭТС со своим лотом: на странице торгов показаны сразу все лоты (первый — не обязательно наш).
    None — лот на странице с несколькими лотами не нашёлся."""
    page = page.split('id="analog-lots-container"')[0]            # «похожие лоты» — чужие цены и фото
    m = re.search(r"/(\d+)-(\d+)$", lot_url)
    parts = page.split('<div class="lot-generalinfoblock')
    if len(parts) <= 2 or not m:
        return page
    key = re.compile(rf"lot-id-num>\s*{m.group(1)}-МЭТС-{m.group(2)}\s*<")
    return next((x for x in parts[1:] if key.search(x)), None)


def mets_start_price(lot):
    """Начальная цена на МЭТС есть только в карточке лота (в списке — цена периода)."""
    try:
        t = requests.get(lot["url"], headers={"User-Agent": UA}, timeout=60).text
    except requests.RequestException:
        return
    og = re.search(r'og:title" content="(?:Купить\s+)?([^"]*?)(?:\.\s*Лот:[^"]*)?"', t)      # заголовок — в шапке страницы
    t = _mets_block(t, lot["url"])
    if t is None:
        log(f"МЭТС {lot['id']}: лот не найден на странице торгов — цены из карточки не берём")
        return
    # полные фото лота: download/<id>/<файл>.jpg (файлы *_thumb_* — миниатюры)
    lot["photos"] = [urljoin("https://m-ets.ru/", u) for u in dict.fromkeys(
        re.findall(r'["\'(]((?:https?://m-ets\.ru/|/)?download/\d+/[^"\')\s]+\.(?:jpe?g|png|webp))', t, re.I))
        if "_thumb_" not in u]
    if og and not lot.get("title"):
        lot["title"] = strip_html(og.group(1))
    t = strip_html(re.sub(r"<script.*?</script>", "", t, flags=re.S))
    lot["page_vin"] = parse_vin(t)[0]
    km = re.search(r"Пробег, км[^0-9]{0,30}(\d[\d \xa0]{2,9})", t)
    if km:
        lot["mileage"] = int(re.sub(r"\D", "", km.group(1)))
    m = re.search(r"Начальная цена продажи имущества, руб\.\s*([\d\s\xa0]+)", t) or \
        re.search(r"([\d\xa0 ]{4,})\s*₽\s*Начальная цена", t)
    if m:
        lot["start_price"] = to_float(m.group(1))
    if not lot.get("description"):
        lot["description"] = t[:600]
    # график снижения: № | начало | окончание | цена | задаток
    sched = []
    for m in re.finditer(r"\b\d{1,3} (\d\d\.\d\d\.\d{4} \d\d:\d\d) \S+ \S+ (\d\d\.\d\d\.\d{4} \d\d:\d\d) \S+ \S+ "
                         r"(\d[\d ]*,\d\d) (\d[\d ]*,\d\d)", t[t.find("График снижения цены"):] if "График снижения цены" in t else ""):
        sched.append([m.group(1), m.group(2), to_float(m.group(3)), to_float(m.group(4))])
    if sched:
        lot["schedule"] = sched
    m = re.search(r"Количество заявок:?\s*(\d+)", t)
    if m:
        lot["requests"] = int(m.group(1))
    status_re = (r"(Продано!|Торги завершены|Торги отменены|Торги приостановлены|Торги не состоялись|"
                 r"Торги признаны несостоявшимися|Подведение итогов|Обработка заявок|Пр[иё]ём заявок завершен|"
                 r"Торги в стадии [а-яё]+(?: [а-яё]+)?(?: заявок| торгов)?)")
    # на странице торгов с несколькими лотами есть общая таблица «Номер лота … Статус» — статус берём
    # только из строки своего лота (иначе подхватывался статус лота №1, например «Торги завершены»)
    num = re.search(r"/\d+-(\d+)$", lot["url"].rstrip("/"))
    tbl = re.search(r"Номер\s+лота\s+Наименование.{0,40}?Статус", t)
    if tbl:                       # своя строка не нашлась — статус неизвестен (не берём чужой)
        row = re.search(rf"Лот №{num.group(1)}\s(.*?)(?=\sЛот №\d|$)", t[tbl.start():], re.S) if num else None
        m = re.search(status_re, row.group(1)) if row else None
    else:
        m = re.search(status_re, t)
    if m:
        lot["status"] = m.group(1).rstrip("!")


# ---------------------------------------------------------------- ТоргГрупп
TG_BASE = "https://bankrot.torggroup.org"
APRO_BASE = "https://au-pro.ru"
TG_STATUSES = {"32": "Объявлены", "34": "Приём заявок"}   # LotStateId: подтверждён / приём заявок


TG_RETRY_PAUSE = 15   # пауза между повторами, с; бот «Моих лотов» ставит меньше, чтобы не зависать


class AntiBot(requests.RequestException):
    """Площадка показала проверку браузера (DDoS-Guard) — обходить её не пытаемся, только ждём и повторяем."""


def _tg_get(s, url, **kw):
    guard = False
    for attempt in range(3):
        try:
            r = s.get(url, timeout=90, **kw)
            if r.ok and "ddos-guard" not in r.text[:3000].lower():
                return r.text
            guard = guard or "ddos-guard" in (r.headers.get("server", "") + r.text[:3000]).lower()
        except requests.RequestException:
            pass
        time.sleep(TG_RETRY_PAUSE * (attempt + 1))     # сайт под защитой от частых запросов — паузы длиннее
    if guard:
        raise AntiBot(f"ТоргГрупп: проверка браузера DDoS-Guard ({url})")
    raise requests.RequestException(f"ТоргГрупп не ответил: {url}")


def tg_list():
    """Публичные предложения ТоргГрупп (по 20 на страницу, категории в списке нет —
    машины отбираем по названию лота, точно — по категории «Легковые» в карточке)."""
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "X-Requested-With": "XMLHttpRequest"})
    rows, seen = [], set()
    for st, st_name in TG_STATUSES.items():
        page, pages = 1, 1
        while page <= pages:
            t = _tg_get(s, TG_BASE + "/Trade/AllSearch", params={
                "pageSize": 20, "currentPage": page, "sortBy": "TradeId", "asc": "False",
                "types": 33, "LotStateId": st, "HasSearchCriteria": "True"})
            pages = max([pages] + [int(x) for x in re.findall(r"TotalPages=(\d+)", t)])
            for r in re.findall(r"<tr.*?</tr>", t, re.S):
                m = re.search(r'href="/TradeLot/View/(\d+)">([^<]{6,})</a>', r)
                if not m or m.group(1) in seen:
                    continue
                seen.add(m.group(1))
                rows.append({"lot_id": m.group(1), "name": html.unescape(m.group(2)).strip(), "status": st_name})
            page += 1
            time.sleep(2)        # реже: при частых запросах сайт включает проверку браузера
    log(f"ТоргГрупп: {len(rows)} лотов публичного предложения (все категории)")
    return rows


def tg_detail(row, any_lot=False):
    """Карточка лота ТоргГрупп: категория, регион, график, заявки, фото, задаток."""
    if not any_lot and not parse_car(row["name"]):
        return None              # не машина по названию — карточку не грузим
    url = f"{TG_BASE}/TradeLot/View/{row['lot_id']}"
    try:
        time.sleep(1)            # не чаще раза в секунду — иначе сайт включает проверку браузера
        s = _tg_get(requests, url, headers={"User-Agent": UA})
    except requests.RequestException:
        return None
    return _tradelot_parse(s, row, url, any_lot)


APRO_STATUSES = {"34": "Прием заявок", "32": "Подтвержден"}    # подтверждён — приём заявок ещё не начался
APRO_MAX_PAGES = 60


def _apro_get(path, **kw):
    r = requests.get(APRO_BASE + path, headers={"User-Agent": SCAN_UA, "X-Requested-With": "XMLHttpRequest"}, timeout=60, **kw)
    r.raise_for_status()
    r.encoding = "utf-8"
    return r.text


def apro_list():
    """Публичные предложения АукционПРО (движок ТоргГрупп, по 20 на страницу, машины — по названию)."""
    rows, seen = [], set()
    for st, st_name in APRO_STATUSES.items():
        page, pages = 1, 1
        while page <= min(pages, APRO_MAX_PAGES):
            t = _apro_get("/Trade/AllSearch", params={"pageSize": 20, "currentPage": page, "sortBy": "TradeId", "asc": "False",
                                                      "types": 33, "LotStateId": st, "HasSearchCriteria": "True"})
            pages = max([pages] + [int(x) for x in re.findall(r"currentPage=(\d+)", t)])
            for tr in re.findall(r"<tr.*?</tr>", t, re.S):
                m = re.search(r'href="/TradeLot/View/(\d+)">([^<]{6,})</a>', tr)
                if not m or m.group(1) in seen:
                    continue
                if st_name not in strip_html(tr):      # фильтр не сработал — не тащим весь архив площадки
                    raise requests.RequestException("АукционПРО: фильтр по статусу не применился")
                seen.add(m.group(1))
                trade = re.search(r'href="/Trade/View/(\d+)"', tr)
                rows.append({"lot_id": m.group(1), "name": html.unescape(m.group(2)).strip(), "status": st_name,
                             "trade": trade.group(1) if trade else None})
            page += 1
            time.sleep(1)
    log(f"АукционПРО: {len(rows)} лотов публичного предложения (все категории)")
    return rows


def apro_detail(row, any_lot=False):
    """Карточка лота АукционПРО (au-pro.ru): страница — как у ТоргГрупп. Числа заявок площадка не показывает."""
    if not any_lot and not parse_car(row["name"]):
        return None
    lid = str(row["lot_id"])
    try:
        s = _apro_get(f"/TradeLot/View/{lid}")
        # на странице — первые 10 ступеней графика, остальные — на следующих страницах таблицы: берём её целиком
        full = ""
        if re.search(r"LotIntervalViewTable/[^\"']*currentPage=2\b", s):
            full = _apro_get(f"/TradeLot/LotIntervalViewTable/{lid}", params={
                "pageSize": 200, "currentPage": 1, "sortBy": "StartPriceDate", "asc": "True", "lotId": lid})
    except requests.RequestException:
        return None                    # половину графика не отдаём: минимальная цена была бы неверной
    d = _tradelot_parse(s, row, f"{APRO_BASE}/TradeLot/View/{lid}", True, APRO_BASE, full)
    if not d:
        return None
    trade = row.get("trade") or (re.search(r'href="/Trade/View/(\d+)"', s) or [None, None])[1]
    region = d["region"] or _court_region(APRO_BASE, f"/Trade/View/{trade}" if trade else "")
    return {**d, "source": "АукционПРО", "id": f"apro-{lid}", "title": row["name"] if row["name"] and not any_lot else d["title"], "region": region, "region_name": region}


def _tradelot_parse(s, row, url, any_lot, base=TG_BASE, full=""):
    t = strip_html(re.sub(r"<script.*?</script>|<style.*?</style>", "", s, flags=re.S))
    trade_no = (re.search(r"публичном предложении\s*№\s*(\d+)", t) or [None, None])[1]
    if base != TG_BASE:         # сначала на странице — сведения о торгах со своим «Наименованием» (часто имя должника)
        t = t[max(t.find("Информация о лоте №"), 0):]
    field = lambda name: (re.search(re.escape(name) + r":?\s*(.*?)\s+(?=[А-ЯЁ][а-яё ,()]{3,60}:)", t) or [None, ""])[1]
    if not any_lot and "легков" not in field("Категория").lower():
        return None
    sched = []
    blk = t[t.find("Интервалы снижения цены"):t.find("Документы", t.find("Интервалы снижения цены"))]
    if full:                    # таблица графика целиком (на странице лота — только первые ступени)
        blk = strip_html(full)
    blk = re.sub(r"(\d\d\.\d\d\.\d{4}) (\d{1,2}):(\d\d):\d\d", lambda m: f"{m[1]} {int(m[2]):02d}:{m[3]}", blk)   # АукционПРО: «0:00:00»
    for m in re.finditer(r"(\d\d\.\d\d\.\d{4} \d\d:\d\d) (\d\d\.\d\d\.\d{4} \d\d:\d\d) (\d\d\.\d\d\.\d{4} \d\d:\d\d) "
                         r"(\d\d\.\d\d\.\d{4} \d\d:\d\d) ([\d ]+,\d\d) ([\d ]+,\d\d)(?: ([\d ]+,\d\d))?", blk):
        # начало приёма заявок на интервале, окончание приёма, цена, задаток
        # колонки «снижение, %» может не быть: цена — всегда последнее число, задаток — перед ней
        nums = [x for x in (m.group(5), m.group(6), m.group(7)) if x]
        sched.append([m.group(2), m.group(3), to_float(nums[-1]), to_float(nums[-2])])
    if not sched:
        return None
    sched.sort(key=lambda x: _dt(x[0]) or datetime.max)
    prices = [x[2] for x in sched]
    cur = (hot_info({"schedule": sched}) or {}).get("current_price")
    req = re.search(r"Количество предоставленных заявок на участие в торгах:\s*(\d+)", t)
    pics = re.findall(r'/Picture/Show/(\d+)', s)
    # файлы лота: тип «Изображение» или «фото» в названии (часто фото выложены одним PDF)
    files = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", s[s.find('id="divDocuments"'):], re.S):
        m = re.search(r"""href=['"](/Document/Details/[0-9a-f-]+)['"][^>]*>([^<]+)</a>""", tr)
        if m and re.search(r"Изображени|фото|photo", strip_html(tr), re.I):
            files.append({"url": base + m.group(1), "name": html.unescape(m.group(2)).strip()})
    desc = field("Сведения об имуществе, его составе, характеристиках, описание")
    m = re.search(r"Статус:\s*([А-ЯЁа-яё ]{3,40}?)\s+(?:Категория|Порядок оформления)", t)
    status = m.group(1).strip() if m else row["status"]
    return {
        "source": "ТоргГрупп", "id": f"tg-{row['lot_id']}", "url": url,
        "title": re.split(r"\s+Дата и время", field("Наименование"))[0] if any_lot else row["name"],
        "trade": trade_no,
        "description": (desc + " " + field("Порядок ознакомления с имуществом"))[:3000],
        "start_price": to_float(field("Начальная цена продажи имущества, руб")) or prices[0],
        "current_price": cur or prices[0], "min_price": min(prices),
        "end_date": sched[-1][1][:10], "status": status,
        "region": field("Регион местонахождения имущества"),
        "region_name": field("Регион местонахождения имущества"),
        "image": f"{base}/Picture/Show/{pics[0]}" if pics else None,
        "photos": [f"{base}/Picture/Show/{i}" for i in dict.fromkeys(pics)],
        "files": files,
        "schedule": sched,
        "requests": int(req.group(1)) if req else None,
        "deposit_info": (field("Размер задатка, %") + "% от цены на интервале") if field("Размер задатка, %") else "",
    }


# ---------------------------------------------------------------- Профит (etp-profit.ru)
PROFIT_BASE = "https://etp-profit.ru"
PROFIT_STATUSES = {"2": "Объявлены", "3": "Приём заявок", "701": "Идут торги"}
PROFIT_TYPES = ("301", "1101")   # открытые / закрытые торги посредством публичного предложения
PROFIT_MAX_PAGES = 60
_profit_ca = []


def profit_verify():
    """Сайт «Профита» не отдаёт промежуточный сертификат GlobalSign: добавляем его (etp_profit_ca.pem рядом
    со скриптом) к стандартному набору. Проверка сертификата остаётся включённой."""
    if not _profit_ca:
        extra = Path(__file__).resolve().parent / "etp_profit_ca.pem"
        try:
            import certifi
            bundle = DATA / "etp_profit_bundle.pem"
            bundle.parent.mkdir(parents=True, exist_ok=True)
            bundle.write_text(Path(certifi.where()).read_text() + "\n" + extra.read_text())
            _profit_ca.append(str(bundle))
        except (ImportError, OSError):
            _profit_ca.append(True)
    return _profit_ca[0]


def tls_for(url):
    """Проверка сертификата для скачивания файла: у «Профита» — с его промежуточным сертификатом."""
    return profit_verify() if "etp-profit.ru" in (url or "") else True


PROFIT_LOT = re.compile(r'href="(/[a-z]+/(\d+)/lots/(\d+))"\s+class="blue-text bold">\s*(.*?)\s*</a>', re.S)


def profit_list():
    """Публичные предложения ЭТП «Профит» (по ~15 на страницу, все виды имущества —
    машины отбираем по названию, точнее — по карточке)."""
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    s.verify = profit_verify()
    rows, seen = [], set()
    for kind in PROFIT_TYPES:
        for st, st_name in PROFIT_STATUSES.items():
            page, pages = 1, 1
            while page <= min(pages, PROFIT_MAX_PAGES):
                r = s.get(PROFIT_BASE + "/lots", params={"search": "true", "competition_type": kind,
                                                         "status_id": st, "page": page}, timeout=60)
                r.raise_for_status()
                pages = max([pages] + [int(x) for x in re.findall(r"[?&;]page=(\d+)", r.text)])
                for m in PROFIT_LOT.finditer(r.text):
                    if m.group(3) in seen:
                        continue
                    seen.add(m.group(3))
                    rows.append({"path": m.group(1), "trade": m.group(2), "lot_id": m.group(3),
                                 "name": strip_html(m.group(4)), "status": st_name})
                page += 1
                time.sleep(1)
    log(f"Профит: {len(rows)} лотов публичного предложения (все категории)")
    return rows


def profit_id(path):
    """/otpp/23881/lots/42086 → profit-otpp-23881-42086 (по номеру всегда можно собрать ссылку)."""
    m = re.search(r"/([a-z]+)/(\d+)/lots/(\d+)", path or "")
    return f"profit-{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def profit_path(lid):
    """profit-otpp-23881-42086 → /otpp/23881/lots/42086."""
    m = re.fullmatch(r"profit-([a-z]+)-(\d+)-(\d+)", lid or "")
    return f"/{m.group(1)}/{m.group(2)}/lots/{m.group(3)}" if m else None


_profit_courts = {}


def profit_court(trade):
    """«Арбитражный суд Воронежской области» со страницы торгов (один запрос на торги)."""
    if not trade:
        return ""
    if trade not in _profit_courts:
        court = ""
        try:
            r = requests.get(f"{PROFIT_BASE}/otpp/{trade}", headers={"User-Agent": UA}, timeout=60, verify=profit_verify())
            m = re.search(r"Наименование арбитражного суда\s*</[^>]+>\s*(?:<[^>]+>\s*)*([^<]{5,120})", r.text)
            court = html.unescape(m.group(1)).strip() if m else ""
        except requests.RequestException:
            pass
        court = re.sub(r"\b(?:города|г\.)\s*Москвы\b", "г. Москва", court)
        court = re.sub(r"\b(?:города|г\.)\s*Санкт-Петербурга\b", "Санкт-Петербург", court)
        court = re.sub(r"^Арбитражный суд\s+", "", court)
        _profit_courts[trade] = court + " (по суду)" if court else ""
    return _profit_courts[trade]


def profit_detail(row, any_lot=False):
    """Карточка лота «Профита»: описание, график снижения (вкладка «Периоды»), фото."""
    if not any_lot and not parse_car(row.get("name") or ""):
        return None
    if not row.get("path"):
        return None
    url = PROFIT_BASE + row["path"]
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=60, verify=profit_verify())
        r.raise_for_status()
    except requests.RequestException:
        return None
    s = r.text
    body = re.sub(r"<script.*?</script>|<style.*?</style>", "", s, flags=re.S)
    parts = [html.unescape(html.unescape(x)).strip() for x in re.split(r"<[^>]+>", body)]
    parts = [re.sub(r"\s+", " ", x) for x in parts if x.strip()]

    def field(name, n=1):
        for i, x in enumerate(parts):
            if x.startswith(name) and i + 1 < len(parts):
                return " ".join(parts[i + 1:i + 1 + n])
        return ""
    title = field("Наименование лота") or row.get("name") or ""
    kind = field("Тип имущества")
    if not any_lot and kind and not re.search(r"автомоб|транспорт|легков", kind, re.I):
        return None
    sched = []
    tbl = s[s.find('id="stepsTable"'):]
    tbl = tbl[:tbl.find("</table>")]
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tbl, re.S):
        td = [strip_html(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(td) >= 4 and _dt(td[1]) and _dt(td[2]):
            sched.append([td[1][:16], td[2][:16], to_float(td[3]), to_float(td[4]) if len(td) > 4 else None])
    sched = [x for x in sched if x[2]]
    if not sched:
        return None
    prices = [x[2] for x in sched]
    desc = field("Сведения об имуществе", 2)
    # регион: адрес осмотра / местонахождения из описания, иначе — арбитражный суд со страницы торгов
    addr = re.search(r"(?:по адресу|местонахожд\w*|находится)[:\s]+(.{5,150})", desc, re.I)
    if addr:
        addr = re.match(r".{5,90}?(?=\s+(?:с момента|по предвар|тел\w*|в рабоч|ежедневн)|[;(]|$)", addr.group(1))
    trade = row.get("trade") or (re.search(r"/[a-z]+/(\d+)/lots/", row.get("path") or "") or [None, None])[1]
    region = next((x for x in (addr.group(0).strip(" ,.") if addr else "", profit_court(trade)) if x and region_km({"region": x}) is not None), "")
    pics = [urljoin(url, x) for x in re.findall(r'(?:src|href|data-src)="([^"]+\.(?:jpe?g|png|webp)[^"]*)"', s, re.I)
            if "/images/" not in x and "icons" not in x and "logo" not in x]
    pics = list(dict.fromkeys(pics))
    m = re.search(r'lot-status-text-\d+">([^<]+)<', s)
    status = html.unescape(m.group(1)).strip() if m else row.get("status", "")
    return {
        "source": "Профит", "id": profit_id(row["path"]), "url": url,
        "title": title, "trade": trade,
        "description": desc[:3000],
        "start_price": to_float(field("Начальная цена продажи имущества")) or prices[0],
        "current_price": (hot_info({"schedule": sched}) or {}).get("current_price") or prices[0],
        "min_price": min(prices), "end_date": sched[-1][1][:10], "status": status,
        "region": region, "region_name": region,
        "image": pics[0] if pics else None, "photos": pics, "files": [],
        "schedule": sched, "requests": None, "deposit_info": "",
    }


# ---------------------------------------------------------------- АрбБитЛот и Южная ЭТП (один движок — iTender)
ITENDER = {"arb": ("АрбБитЛот", "https://torgi.arbbitlot.ru"), "ug": ("Южная ЭТП", "https://torgibankrot.ru")}
ITENDER_STATUSES = ("Прием заявок", "Извещение опубликовано", "Прием заявок на интервале не активен")
ITENDER_MAX_PAGES = 80
ITENDER_LOT = re.compile(r'href=["\'](/public/public-offers/lots/view/(\d+)/)["\']')
_itender_courts = {}


def itender_url(lid):
    """arb-47432 → https://torgi.arbbitlot.ru/public/public-offers/lots/view/47432/ (не наш номер — None)."""
    m = re.fullmatch(r"([a-z]+)-(\d+)", lid or "")
    return f"{ITENDER[m.group(1)][1]}/public/public-offers/lots/view/{m.group(2)}/" if m and m.group(1) in ITENDER else None


def _itender_form(page):
    """Поля формы страницы — движок листает и фильтрует отправкой всей формы."""
    data = {}
    for tag in re.findall(r"<input[^>]*>", page):
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if a.get("name") and a.get("type", "text") in ("hidden", "text"):
            data[html.unescape(a["name"])] = html.unescape(a.get("value", ""))
    for name, opts in re.findall(r'<select[^>]*name="([^"]*)"[^>]*>(.*?)</select>', page, re.S):
        m = re.search(r'<option[^>]*selected="[^"]*"[^>]*value="([^"]*)"', opts) or re.search(r'<option[^>]*value="([^"]*)"', opts)
        data[html.unescape(name)] = html.unescape(m.group(1)) if m else ""
    return data


def itender_list(site):
    """Живые публичные предложения площадки (по 20 на страницу, все виды имущества; машины — по названию)."""
    src, base = ITENDER[site]
    url = base + "/public/public-offers-all/"
    s = requests.Session()
    s.headers["User-Agent"] = SCAN_UA

    def post(data):
        time.sleep(1)
        r = s.post(url, data=data, timeout=60)
        r.raise_for_status()
        return r.text
    r = s.get(url, timeout=60)
    r.raise_for_status()
    start = r.text
    sel = re.search(r'<select[^>]*name="([^"]*PurchaseStatusID[^"]*)"[^>]*>(.*?)</select>', start, re.S | re.I)
    btn = re.search(r'<input type="submit" name="([^"]*SearchButton)" value="([^"]*)"', start)
    if not sel or not btn:
        raise requests.RequestException(f"{src}: на странице нет фильтра по статусу")
    opts = {strip_html(n): v for v, n in re.findall(r'<option[^>]*value="([^"]*)"[^>]*>([^<]*)', sel.group(2))}
    rows, seen = [], set()
    for status in ITENDER_STATUSES:
        if not opts.get(status):
            continue
        t = post({**_itender_form(start), html.unescape(sel.group(1)): opts[status], html.unescape(btn.group(1)): html.unescape(btn.group(2))})
        for page in range(1, ITENDER_MAX_PAGES + 1):
            new = 0
            for tr in re.findall(r'<tr class="gridRow">.*?</tr>', t, re.S):
                m = ITENDER_LOT.search(tr)
                td = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
                if not m or len(td) < 9 or m.group(2) in seen:
                    continue
                if strip_html(td[8]) != status:        # фильтр не сработал — не тащим весь архив площадки
                    raise requests.RequestException(f"{src}: фильтр по статусу не применился")
                seen.add(m.group(2))
                new += 1
                trade = re.search(r"/public/public-offers/view/(\d+)/", tr)
                rows.append({"site": site, "lot_id": m.group(2), "trade": trade.group(1) if trade else None,
                             "name": strip_html(td[3]), "status": status})
            links = {strip_html(n): html.unescape(a) for a, n in
                     re.findall(r"__doPostBack\(&#39;([^&]*PurchasesSearchResult[^&]*)&#39;[^>]*>([^<]*)</a>", t)}
            nxt = links.get(str(page + 1)) or (links.get(">>") if page % 10 == 0 else None)
            if not nxt or not new:
                break
            t = post({**_itender_form(t), "__EVENTTARGET": nxt, "__EVENTARGUMENT": ""})
        else:
            log(f"{src}: больше {ITENDER_MAX_PAGES} страниц «{status}» — остальные не прочитаны")
    log(f"{src}: {len(rows)} лотов публичного предложения (все категории)")
    return rows


def itender_court(site, trade):
    """Регион по арбитражному суду со страницы торгов (один запрос на торги)."""
    return _court_region(ITENDER[site][1], f"/public/public-offers/view/{trade}/" if trade else "")


# номер дела начинается с кода суда: А62-6747/2025 — Смоленская область (только регионы в пределах нашего сбора)
COURT_CODES = {"06": "Астраханская область", "07": "Республика Башкортостан", "08": "Белгородская область", "09": "Брянская область",
               "11": "Владимирская область", "12": "Волгоградская область", "13": "Вологодская область", "14": "Воронежская область",
               "17": "Ивановская область", "23": "Калужская область", "31": "Костромская область", "32": "Краснодарский край",
               "35": "Курская область", "36": "Липецкая область", "38": "Республика Марий Эл", "39": "Республика Мордовия",
               "40": "Москва", "41": "Московская область", "43": "Нижегородская область", "44": "Новгородская область",
               "48": "Орловская область", "49": "Пензенская область", "52": "Псковская область", "53": "Ростовская область",
               "54": "Рязанская область", "55": "Самарская область", "56": "Санкт-Петербург", "57": "Саратовская область",
               "62": "Смоленская область", "63": "Ставропольский край", "64": "Тамбовская область", "65": "Республика Татарстан",
               "66": "Тверская область", "68": "Тульская область", "72": "Ульяновская область", "79": "Чувашская Республика",
               "82": "Ярославская область"}


def _court_name(page):
    """Регион арбитражного суда из текста страницы торгов: название суда или, если его нет, код в номере дела."""
    first = ""
    for m in itertools.chain(re.finditer(r"Наименование арбитражного суда:\s*(?:Арбитражн\w+ суд\w*\s+)?([А-ЯЁа-яё .\-–]{5,80})", page, re.I),
                             re.finditer(r"Арбитражн\w+ суд\w*\s+([А-ЯЁа-яё .\-–]{5,80})", page, re.I)):
        c = re.split(r"\s+(?:ИНН|Номер|Дата|Должник|Сведения|Основание|Наименование|от|по)(?=\s|$)", " " + m.group(1))[0].strip(" .-–")
        c = c.title() if c.isupper() else c
        c = re.sub(r"(?i)\b(?:города|г\.)\s*Москв[ыа]", "г. Москва", c)
        c = re.sub(r"(?i)\b(?:города|г\.)\s*Санкт-Петербурга?.*", "Санкт-Петербург", c)
        if region_km({"region": c}) is not None:
            return c
        if not first and re.search(r"област|кра[йя]|республик|округ|город", c, re.I):
            first = c                          # дальний регион: в канал не пойдёт, но виден в «/хочу»
    m = re.search(r"Номер дела о банкротстве:\s*[АA](\d\d)-", page)
    return first or (COURT_CODES.get(m.group(1), "") if m else "")


def _court_region(base, path):
    if not path:
        return ""
    if (base, path) not in _itender_courts:
        court = ""
        try:
            r = requests.get(base + path, headers={"User-Agent": SCAN_UA}, timeout=60)
            r.encoding = "utf-8"
            if r.ok:
                court = _court_name(strip_html(re.sub(r"<script.*?</script>|<style.*?</style>", "", r.text, flags=re.S)))
        except requests.RequestException:
            pass
        _itender_courts[base, path] = court + " (по суду)" if court else ""
    return _itender_courts[base, path]


def itender_detail(row, any_lot=False):
    """Карточка лота АрбБитЛот / Южной ЭТП: описание, график снижения, статус, число заявок."""
    name = row.get("name") or ""
    if not any_lot and not parse_car(name):
        return None
    src, base = ITENDER[row["site"]]
    lid = f"{row['site']}-{row['lot_id']}"
    url = itender_url(lid)
    try:
        r = requests.get(url, headers={"User-Agent": SCAN_UA}, timeout=60)
        r.raise_for_status()
    except requests.RequestException:
        return None
    body = re.sub(r"<script.*?</script>|<style.*?</style>", "", r.text, flags=re.S)
    text = strip_html(body)
    trade_no = (re.search(r"Информация о публичном предложении №\s*(\d+)", text) or [None, None])[1]   # номер, который называют площадке
    text = text[max(text.find("Информация о лоте №"), 0):]

    def field(label, until):
        m = re.search(re.escape(label) + r":?\s*(.*?)\s*(?:" + until + ")", text, re.S)
        return m.group(1).strip() if m else ""
    title = field("Наименование:", "Дата окончания последнего интервала|Статус:|Текущая цена|Начальная цена") or name
    desc = field("Сведения об имуществе должника, его составе, характеристиках, описание, порядок ознакомления",
                 "Классификатор ЕФРСБ|Интервалы снижения цены")
    kind = field("Классификатор ЕФРСБ", "Интервалы снижения цены|Обеспечение заявки")
    status = field("Статус:", "Текущая цена|Начальная цена|Дата") or row.get("status", "")
    if not any_lot and not parse_car(title):
        return None
    sched = []
    i = body.find("Интервалы снижения цены")
    tbl = body[i:body.find("</table>", i)] if i >= 0 else ""
    head, col = [], {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tbl, re.S):
        td = [strip_html(x) for x in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
        if not head:
            head = [x.lower() for x in td]
            for key, words in (("a", "дата начала приема"), ("b", "дата окончания приема"), ("p", "цена на интервале"), ("d", "задаток")):
                col[key] = next((n for n, x in enumerate(head) if x.startswith(words)), None)
            if None in (col["a"], col["b"], col["p"]):
                break
            continue
        if len(td) == len(head) and _dt(td[col["a"]]) and _dt(td[col["b"]]):
            sched.append([td[col["a"]][:16], td[col["b"]][:16], to_float(td[col["p"]]),
                          to_float(td[col["d"]]) if col["d"] is not None else None])
    sched = [x for x in sched if x[2]]
    req = re.search(r"Всего подано заявок на участие:\s*(\d+)", text)
    requests_n = int(req.group(1)) if req else None
    if not sched:
        return {"status": status, "requests": requests_n} if any_lot and lot_state(status) else None
    prices = [x[2] for x in sched]
    trade = row.get("trade") or (re.search(r"/public/public-offers/view/(\d+)/", r.text) or [None, None])[1]
    # адрес самой машины; просто «по адресу …» часто адрес управляющего — тогда регион по суду
    addr = re.search(r"(?:мест\w*\s*(?:нахожден|хранен)\w*(?:\s+(?:имущества|лота|тс|автомобиля|транспортного средства))?(?:\s+по адресу)?|"
                     r"(?:находится|расположен\w*|хранится)\s+по адресу)[:\s]+(.{5,90})", title + " " + desc, re.I)
    place = re.split(r"\s*(?:,\s*(?:в период|по предвар|тел)|согл|по предвар|тел[.:е]|либо|ежеднев|в рабоч|в период|[;(])",
                     addr.group(1), maxsplit=1)[0].strip(" ,.") if addr else ""
    court = itender_court(row["site"], trade) if region_km({"region": place}) is None else ""
    region = place if not court else court          # дальний регион (Сибирь и т.п.) остаётся — виден в «/хочу»
    return {
        "source": src, "id": lid, "url": url, "title": title[:600], "trade": trade_no or trade,
        "description": (title + ". " + desc)[:3000] if len(title) > 600 else desc[:3000],
        "start_price": prices[0], "current_price": (hot_info({"schedule": sched}) or {}).get("current_price") or prices[0],
        "min_price": min(prices), "end_date": sched[-1][1][:10], "status": status, "category": kind,
        "region": region, "region_name": region, "image": None, "photos": [], "files": [],
        "schedule": sched, "requests": requests_n, "deposit_info": "",
    }


# ---------------------------------------------------------------- НИС (nistp.ru)
NIS_BASE = "https://nistp.ru/bankrot"
# Публичное предложение по банкротству + торги юрлиц с понижением цены (коммерческие)
NIS_FILTER = [("trade_type[]", "Публичное предложение"), ("trade_type[]", "Коммерческое публичное предложение"),
              ("trade_type[]", "Аукцион на понижение и повышение цены (Голландский аукцион)"),
              ("trade_state[]", "Торги объявлены"),
              ("trade_state[]", "Прием заявок"), ("trade_state[]", "Идут торги"), ("view_type", "lot")]


NIS_MAYBE_CAR = re.compile(r"легков|автомоб|транспортн\w* средств|\bтс\b|\bvin\b|седан|хэтчбек|хетчбек|универсал|внедорожник|кроссовер|кузов", re.I)
# Фото у НИС — вложения вида «Фото ТС.pdf», «Фото автомобиля.zip», обычно в шапке торгов, а не в блоке лота.
# Файлы, где заявлены документы, не берём: в СТС и ПТС есть ФИО и адрес владельца.
NIS_PHOTO_NAME = re.compile(r"фото|foto|photo|снимк|изображени", re.I)
NIS_NOT_PHOTO = re.compile(r"договор|задат|положени|решени|определени|постановлени|заявлени|оценк|отч[её]т|"
                           r"документ|птс|стс|паспорт|свидетельств|\bакт\b", re.I)
NIS_PHOTO_EXT = (".pdf", ".zip", ".jpg", ".jpeg", ".png", ".webp")
_nis_incomplete = [False]   # не все карточки загрузились: «лот пропал» в этот запуск не считается
_nis_unknown = set()        # лоты есть в списке площадки, но не найдены в карточке — их посты не трогаем


def nis_photo_docs(part):
    """Вложения с фото из куска страницы НИС: [{"url", "name"}]."""
    out = []
    for url, name in re.findall(r"<a class='file_link' href='(https://nistp\.ru/files/[^']+)'[^>]*>(.*?)</a>", part, re.S):
        name = strip_html(name)
        if url.lower().endswith(NIS_PHOTO_EXT) and NIS_PHOTO_NAME.search(name) and not NIS_NOT_PHOTO.search(name):
            out.append({"url": url, "name": name})
    return out


def _same_car(file_name, lot_text):
    """Файл из шапки торгов с несколькими лотами относится к этому лоту: совпали марка и модель."""
    a, b = parse_car(re.sub(r"\.\w+$", "", file_name)), parse_car(lot_text)
    if not a or not b or a[0] != b[0]:
        return False
    models = lambda m: {m} if isinstance(m, str) else set(m)
    return bool(models(a[1]) & models(b[1]))


def nis_lot_docs(block, head, lot_text, single_lot):
    """Фото лота: из его блока и из шапки. В шапке торгов с несколькими лотами общий «Фото ТС.pdf»
    непонятно к какой машине относится — такой файл не берём."""
    docs = nis_photo_docs(block) + [d for d in nis_photo_docs(head) if single_lot or _same_car(d["name"], lot_text)]
    return list({d["url"]: d for d in docs}.values())


def nis_list():
    """Лоты публичного предложения НИС. Фильтры по категории и региону у площадки только для
    премиум-аккаунта, поэтому машины отбираем по описанию лота, точно — по категории в карточке."""
    rows, seen, page = [], set(), 1
    s = requests.Session()
    s.headers["User-Agent"] = UA
    while page < 300:
        r = s.get(NIS_BASE + "/trade_list.php", params=NIS_FILTER + [("pagenum", str(page))], timeout=90)
        r.raise_for_status()
        found = 0
        for row in re.findall(r"<tr><td>.*?</tr>", r.text, re.S):
            m = re.search(r"trade_nid=(\d+)#lot(\d+)", row)
            if not m or m.groups() in seen:
                continue
            seen.add(m.groups())
            found += 1
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
            rows.append({"trade": m.group(1), "lot": m.group(2), "code": strip_html(cells[0]) if cells else "",
                         "text": strip_html(cells[2]) if len(cells) > 2 else strip_html(row),
                         "status": strip_html(cells[-1]) if cells else ""})
        if not found:
            if "Не найдено торгов по заданным условиям" not in r.text:     # пустая страница без пометки конца — сбой, а не конец списка
                log(f"НИС: страница списка {page} пустая без пометки конца — список мог оборваться")
                _nis_incomplete[0] = True
            break
        page += 1
        time.sleep(0.5)
    if page >= 300:
        log("НИС: достигнут предел страниц списка — список неполный")
        _nis_incomplete[0] = True
    log(f"НИС: {len(rows)} лотов публичного предложения (все категории), страниц {page - 1}")
    return rows


def nis_cards(rows):
    """Карточки торгов с машинами. На одной странице торгов может быть несколько лотов."""
    by_trade = {}
    for row in rows:
        # В списке описание обрезано («Легковой автомобиль марки НИССАН . . .»), поэтому открываем
        # и всё похожее на машину; точно решает категория «Легковой транспорт» в карточке.
        if parse_car(row["text"]) or NIS_MAYBE_CAR.search(row["text"]):
            by_trade.setdefault(row["trade"], []).append(row)
    lots = []
    for trade, items in by_trade.items():
        page = _nis_trade_page(trade, 1)
        if page is None or "id='table_lot_" not in page:
            log(f"НИС: карточка торгов {trade} не загрузилась")
            _nis_incomplete[0] = True
            continue
        head = page[:page.find("id='table_lot_")]
        region = strip_html((re.search(r"<td class='label'>Регион</td><td>(.*?)</td>", page, re.S) or [None, ""])[1])
        blocks = _nis_blocks(page)
        # В больших торгах (сотни лотов) на странице только 100 лотов — остальные на следующих страницах.
        pages = max([1] + [int(x) for x in re.findall(r"pagenum_send\((\d{1,3})\)", page)])
        n = 2
        while n <= min(pages, 30) and any(row["lot"] not in blocks for row in items):
            more = _nis_trade_page(trade, n)
            if more is None:
                log(f"НИС: торги {trade}, страница лотов {n} не загрузилась")
                _nis_incomplete[0] = True
                break
            blocks.update(_nis_blocks(more))
            n += 1
        missing = [row["lot"] for row in items if row["lot"] not in blocks]
        if missing:     # не нашли лот — не считаем его снятым с торгов (только эти лоты, не всю площадку)
            log(f"НИС: торги {trade} — не найдены лоты {missing[:10]}")
            _nis_unknown.update(f"nis-{trade}-{x}" for x in missing)
            if len(missing) > 5 or len(missing) * 5 > len(items):   # много пропало — карточка разобрана плохо
                _nis_incomplete[0] = True
        if n > 2:
            log(f"НИС: торги {trade} — {len(blocks)} лотов на {n - 1} стр.")
        for row in items:
            b = blocks.get(row["lot"])
            lot = nis_detail(row, b, region) if b else None
            if b and not lot:   # лот ещё на торгах, но не легковой или без графика — «снятым» не считаем
                _nis_unknown.add(f"nis-{trade}-{row['lot']}")
            if lot:
                lot["photo_docs"] = nis_lot_docs(b, head, lot["title"], len(blocks) == 1)
                lots.append(lot)
    log(f"НИС: легковых с графиком снижения: {len(lots)}, с файлом фото: {sum(1 for x in lots if x['photo_docs'])}")
    return lots


def _nis_trade_page(trade, n):
    """Страница торгов НИС; n — номер страницы списка лотов."""
    params = {"trade_nid": trade} if n == 1 else {"trade_nid": trade, "lots_pagenum": str(n)}
    for attempt in range(3):
        try:
            r = requests.get(f"{NIS_BASE}/trade_view.php", params=params, headers={"User-Agent": UA}, timeout=60)
            time.sleep(0.5)
            if r.ok and "id='table_lot_" in r.text:
                return r.text
            time.sleep(5)
        except requests.RequestException:
            time.sleep(5)
    return None


def _nis_blocks(page):
    return {m.group(1): m.group(0) for m in re.finditer(
        r"<table class='data ' id='table_lot_\d+'>.*?<a name='lot(\d+)'>.*?(?=<table class='data ' id='table_lot_|\Z)", page, re.S)}


def nis_detail(row, b, region):
    field = lambda name: strip_html((re.search(r"<td class='label'>" + name + r"[^<]*</td>\s*<td[^>]*>(.*?)</td>", b, re.S) or [None, ""])[1])
    # Категорию организатор иногда ставит не ту («UAZ PATRIOT, легковой» в «Спецтехнике») —
    # тогда верим слову «легковой» в описании самого лота.
    if "легков" not in field("Категории лота").lower() and not re.search(
            r"легков", field("Наименование имущества") + " " + field("Cведения об имуществе"), re.I):
        return None
    sched = []
    for m in re.finditer(r"class='discount_row'[^>]*><td>([\d. :]+)</td><td>([\d. :]+)</td><td>([\d .]+)</td><td>([\d .]*)</td>", b):
        price = to_float(m.group(3))
        if price:
            sched.append([m.group(1).strip(), m.group(2).strip(), price, to_float(m.group(4))])
    if not sched:
        return None
    title = field("Наименование имущества")
    desc = field("Cведения об имуществе")
    prices = [x[2] for x in sched]
    now = time.time()
    cur = next((x[2] for x in sched if _dt(x[0]) and _dt(x[1]) and _dt(x[0]).timestamp() <= now < _dt(x[1]).timestamp()), prices[0])
    return {
        "source": "НИС", "id": f"nis-{row['trade']}-{row['lot']}",
        "url": f"{NIS_BASE}/trade_view.php?trade_nid={row['trade']}#lot{row['lot']}",
        # марка бывает только в «Наименовании имущества», а описание начинается, например, с обременений
        "title": (desc if parse_car(desc) else f"{title}. {desc}".strip(" .") if title else desc)[:300], "description": (desc + " " + field("Порядок ознакомления с имуществом"))[:3000],
        "start_price": to_float(field("Начальная цена")) or prices[0], "current_price": cur, "min_price": min(prices),
        "end_date": sched[-1][1][:10], "status": row.get("status"), "region": region, "region_name": region,
        "schedule": sched, "code": row["code"],
    }


# ---------------------------------------------------------------- ScanLot (scanlot.ru)
# Сайт-агрегатор автомобилей с торгов по банкротству (лоты десятков площадок).
# Берём только адреса, разрешённые robots.txt: каталог «Публичное предложение» по страницам
# и страницы лотов; фильтры региона/цены и /api/ сайт роботам не разрешает — их не трогаем.
SCAN_BASE = "https://scanlot.ru"
SCAN_CACHE_FILE = DATA / "scan_cache.json"
SCAN_ROWS_FILE = DATA / "scan_rows.json"   # каталог целиком: один обход на «Торги Сканлот» и «дорогие лоты»
SCAN_ROWS_HOURS = 5
SCAN_CACHE_DAYS = 3        # карточку лота перечитываем раз в 3 дня (график снижения не меняется)
SCAN_PAUSE = 1.0           # пауза между запросами к сайту, с
SCAN_MARKET_MINUTES = 45  # сверка цен с Дромом для ScanLot — не дольше (остальное в следующий раз, цены в кэше)
SCAN_FETCH_PER_RUN = 800   # не больше стольких страниц лотов за запуск (первый проход каталога — за несколько дней)
_scan_incomplete = [False]
# ScanLot держит в каталоге и проданные лоты: «Торги состоялись — итоговая цена …», «Торги отменены»
SCAN_FINISHED = re.compile(r"состоял|заверш|отмен|приостан|подведен|аннулир", re.I)


def scan_list():
    """Карточки каталога ScanLot «Публичное предложение»: id, путь, цена, «Марка Модель, год», регион."""
    if SCAN_ROWS_FILE.exists() and time.time() - SCAN_ROWS_FILE.stat().st_mtime < SCAN_ROWS_HOURS * 3600:
        rows = json.loads(SCAN_ROWS_FILE.read_text())
        log(f"ScanLot: каталог уже прочитан сегодня — {len(rows)} лотов")
        return rows
    rows, seen, page, last = [], set(), 1, None
    s = requests.Session()
    s.headers["User-Agent"] = SCAN_UA
    while page <= 1000:
        for attempt in range(5):           # обрыв на одной из сотен страниц не должен срывать весь обход
            try:
                r = s.get(SCAN_BASE + "/", params={"auction_type": "публичн", "page": str(page)}, timeout=60)
                r.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 4:
                    raise
                time.sleep(15 * (attempt + 1))
        if last is None:
            last = max([1] + [int(x) for x in re.findall(r"[?&]page=(\d{1,4})", r.text)])
        found = 0
        for card in r.text.split('<div class="card">')[1:]:
            m = re.search(r'<a href="(/torgi/auto/[a-z0-9_-]+/[a-z0-9_-]+/(\d{1,9})/)" class="card-content">(.*?)</a>', card, re.S)
            if not m or m.group(2) in seen:
                continue
            seen.add(m.group(2))
            found += 1
            body = m.group(3)
            g = lambda cls: strip_html((re.search(r'class="' + cls + r'"[^>]*>(.*?)</(?:div|h3)>', body, re.S) or [None, ""])[1])
            place = re.search(r'class="card-place" title="([^"]*)"', body)
            # на карточке текущая цена и, если идёт снижение, зачёркнутая начальная: «526 500 ₽<s …>585 000 ₽</s>»
            nums = [to_float(re.sub(r"\D", "", x)) for x in re.findall(r"[\d\s\xa0]*\d[\d\s\xa0]*(?=₽)", g("card-price"))]
            rows.append({"id": m.group(2), "path": m.group(1), "price": nums[0] if nums else None,
                         "start": max(nums) if nums else None,
                         "title": g("card-title"), "specs": g("card-specs"),
                         "place": html.unescape(place.group(1)).split("·")[0].strip() if place else ""})
        if not found:
            break
        page += 1
        if page > last:
            break
        time.sleep(SCAN_PAUSE)
    if page <= last:
        log(f"ScanLot: каталог оборвался на странице {page} из {last}")
        _scan_incomplete[0] = True
    log(f"ScanLot: {len(rows)} лотов публичного предложения, страниц {min(page, last)}")
    if not _scan_incomplete[0]:
        SCAN_ROWS_FILE.write_text(json.dumps(rows, ensure_ascii=False))
    return rows


def _scan_year(title):
    m = re.search(r",\s*((?:19|20)\d\d)\s*$", title or "")
    return int(m.group(1)) if m else None


def scan_detail(row):
    """Страница лота ScanLot → лот в общем формате (график снижения, минимальная цена, регион, фото)."""
    r = requests.get(SCAN_BASE + row["path"], headers={"User-Agent": SCAN_UA}, timeout=60)
    if not r.ok:
        return None
    s = r.text
    ld = {}
    for m in re.findall(r'<script type="application/ld\+json">(.*?)</script>', s, re.S):
        try:
            x = json.loads(m)
        except ValueError:
            continue
        if isinstance(x, dict) and x.get("@type") == "Vehicle":
            ld = x
    period = re.search(r'class="period"><span>с (\d\d)\.(\d\d)\.(\d{4})[^<]*</span>\s*<span>по ([\d.]{10} [\d:]{5})', s)
    sched_html = (re.search(r'<details class="price-sched">(.*?)</details>', s, re.S) or [None, ""])[1]
    rows = re.findall(r"<td>(\d\d)\.(\d\d) (\d\d:\d\d)</td><td>(\d\d)\.(\d\d) (\d\d:\d\d)</td><td>([\d\s\xa0 ]+)", sched_html)
    if not rows or not period:
        return None
    # в графике даты без года — восстанавливаем от начала приёма заявок (переход через Новый год)
    year, prev_m, sched = int(period.group(3)), int(period.group(2)), []
    def with_year(d, mth):
        nonlocal year, prev_m
        if int(mth) < prev_m:
            year += 1
        prev_m = int(mth)
        return f"{d}.{mth}.{year}"
    for d1, m1, t1, d2, m2, t2, price in rows:
        a = with_year(d1, m1) + " " + t1
        b = with_year(d2, m2) + " " + t2
        p = to_float(price)
        if p:
            sched.append([a, b, p, None])
    if not sched:
        return None
    field = lambda name: (re.search(r"<tr><td>" + name + r"</td><td[^>]*>(.*?)</td></tr>", s, re.S) or [None, ""])[1]
    region = strip_html(re.sub(r'<div class="full-name">.*', "", field("Где машина"), flags=re.S))
    etp = strip_html(re.sub(r'<div class="full-name">.*', "", field(r"Площадка \(ЭТП\)"), flags=re.S))
    etp_url = (re.search(r'<a href="(https://[^"]+)" class="btn btn-primary"', s) or [None, ""])[1]
    desc = strip_html((re.search(r'<div class="description-box">(.*?)</div>', s, re.S) or [None, ""])[1])
    status = strip_html((re.search(r'<div class="trade-status[^"]*">(.*?)</div></div>', s, re.S) or [None, ""])[1])
    image = ld.get("image") if isinstance(ld.get("image"), str) and "/s3-images/" in ld["image"] else None   # без фото сайт отдаёт свой логотип
    name = ld.get("name") or row["title"]
    prices = [x[2] for x in sched]
    now = time.time()
    cur = next((x[2] for x in sched if _dt(x[0]) and _dt(x[1]) and _dt(x[0]).timestamp() <= now < _dt(x[1]).timestamp()), prices[0])
    return {
        "source": "Сканлот", "id": f"scan-{row['id']}", "url": SCAN_BASE + row["path"],
        "title": f"{name}. {desc}".strip(" .")[:300],
        "description": (desc + (f" VIN {ld.get('vehicleIdentificationNumber')}" if ld.get("vehicleIdentificationNumber")
                                and ld["vehicleIdentificationNumber"] not in desc else ""))[:3000],
        "start_price": prices[0], "current_price": cur, "min_price": min(prices),
        "end_date": sched[-1][1][:10], "status": status, "region": region, "region_name": region,
        "schedule": sched, "code": strip_html(field("Номер торгов")), "image": image,
        "engine": strip_html(field("Двигатель"))[:80], "gearbox_text": strip_html(field("Коробка передач"))[:40],
        "etp": etp, "etp_url": etp_url if re.fullmatch(r"https://[A-Za-z0-9.-]+\.[a-z]{2,}(/[A-Za-z0-9_./?=&%#:-]*)?", etp_url or "") else "",
    }


def scan_cards(rows):
    """Лоты ScanLot, подходящие по году и расстоянию (по карточке списка); страницы лотов — с кэшем."""
    cache = {}
    if SCAN_CACHE_FILE.exists():
        try:
            cache = json.loads(SCAN_CACHE_FILE.read_text())
        except ValueError:
            cache = {}
    want = []
    for row in rows:
        y = _scan_year(row["title"])
        km = region_km({"region": row["place"]})
        if (y and y < NIS_MIN_YEAR) or km is None or km > MAX_KM or not parse_car(row["title"]):
            _nis_unknown.add(f"scan-{row['id']}")   # лот жив, просто не наш — «снятым» не считаем
            continue
        want.append(row)
    log(f"ScanLot: по году (от {NIS_MIN_YEAR}) и расстоянию (до {MAX_KM} км) подходят {len(want)} из {len(rows)}")
    lots, fetched, failed, finished = [], 0, 0, 0
    for row in want:
        c = cache.get(row["id"])
        if c and (time.time() - c.get("t", 0) < SCAN_CACHE_DAYS * 86400 or fetched >= SCAN_FETCH_PER_RUN):
            lot = c.get("lot")        # свежий кэш, или лимит запуска исчерпан — берём сохранённое
        elif fetched >= SCAN_FETCH_PER_RUN:
            _nis_unknown.add(f"scan-{row['id']}")   # прочитаем в следующий раз
            continue
        else:
            try:
                lot = scan_detail(row)
            except requests.RequestException:
                failed += 1
                _scan_incomplete[0] = True
                continue
            fetched += 1
            cache[row["id"]] = {"t": time.time(), "lot": lot}
            time.sleep(SCAN_PAUSE)
            if fetched % 100 == 0:
                log(f"  ScanLot: прочитано страниц лотов {fetched}")
                SCAN_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False))
        if not lot:     # лот на сайте есть, но без графика — его пост «снятым» не считаем
            _nis_unknown.add(f"scan-{row['id']}")
        if lot and SCAN_FINISHED.search(lot.get("status") or ""):
            finished += 1             # в «живые» не попадает — его пост очистка пометит #завершено
            continue
        if lot:
            lot = dict(lot)
            now = time.time()
            lot["current_price"] = next((x[2] for x in lot["schedule"] if _dt(x[0]) and _dt(x[1])
                                         and _dt(x[0]).timestamp() <= now < _dt(x[1]).timestamp()), lot["current_price"])
            lots.append(lot)
    if rows and not _scan_incomplete[0]:       # каталог прочитан целиком: снятые с торгов — из кэша
        live = {r["id"] for r in rows}
        cache = {k: v for k, v in cache.items() if k in live}
    SCAN_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False))
    if failed:
        log(f"ScanLot: не загрузились страницы {failed} лотов")
    log(f"ScanLot: торги уже завершены или отменены — пропущено {finished}")
    left = sum(1 for r in want if r["id"] not in cache)
    log(f"ScanLot: с графиком снижения {len(lots)} (страниц прочитано {fetched}, ещё не прочитано {left})")
    return lots


def scan_recheck(deals, posted, limit):
    """Перед публикацией заново открыть лоты, которые сейчас уйдут в канал: в кэше статус до 3 дней старый."""
    out, checked, gone = [], 0, 0
    for d in deals:
        if d["id"] not in posted and checked < limit:
            checked += 1
            try:
                fresh = scan_detail({"id": d["id"][5:], "path": d["url"][len(SCAN_BASE):], "title": d["title"]})
            except requests.RequestException:
                continue              # не открылся — опубликуем в другой раз
            time.sleep(SCAN_PAUSE)
            if not fresh or SCAN_FINISHED.search(fresh["status"] or ""):
                gone += 1
                continue
            d = {**d, **{k: fresh[k] for k in ("status", "current_price", "min_price", "schedule", "end_date")}}
        out.append(d)
    log(f"ScanLot: перед публикацией перепроверено {checked}, уже завершены {gone}")
    return out


# ---------------------------------------------------------------- марка/модель/год
BRANDS = {
    # slug drom: варианты написания
    "lada": ["lada", "лада", "ваз", "vaz"], "renault": ["renault", "рено"],
    "toyota": ["toyota", "тойота"], "kia": ["kia", "киа"], "hyundai": ["hyundai", "хендай", "хундай", "хёндай", "хюндай"],
    "volkswagen": ["volkswagen", "vw", "фольксваген"], "skoda": ["skoda", "škoda", "шкода"],
    "nissan": ["nissan", "ниссан"], "mitsubishi": ["mitsubishi", "мицубиси", "митсубиси"],
    "mazda": ["mazda", "мазда"], "ford": ["ford", "форд"], "chevrolet": ["chevrolet", "шевроле"],
    "daewoo": ["daewoo", "дэу", "деу"], "opel": ["opel", "опель"], "honda": ["honda", "хонда"],
    "bmw": ["bmw", "бмв"], "mercedes-benz": ["mercedes-benz", "mercedes", "мерседес-бенц", "мерседес"],
    "audi": ["audi", "ауди"], "lexus": ["lexus", "лексус"],
    "subaru": ["subaru", "субару"], "suzuki": ["suzuki", "сузуки"], "peugeot": ["peugeot", "пежо"],
    "citroen": ["citroen", "citroën", "ситроен"], "volvo": ["volvo", "вольво"],
    "land_rover": ["land rover", "range rover", "ленд ровер", "лэнд ровер", "рейндж ровер"], "porsche": ["porsche", "порше"],
    "haval": ["haval", "хавал", "хавейл"], "chery": ["chery", "черри", "чери"], "geely": ["geely", "джили"],
    "changan": ["changan", "чанган"], "exeed": ["exeed", "эксид"], "omoda": ["omoda", "омода"],
    "jac": ["jac"], "faw": ["faw"], "great_wall": ["great wall", "грейт волл"], "lifan": ["lifan", "лифан"],
    "datsun": ["datsun", "датсун"], "uaz": ["уаз", "uaz"], "gaz": ["газ ", "gaz"], "tank": ["tank "],
    "jetour": ["jetour"], "jeep": ["jeep", "джип"], "cadillac": ["cadillac"], "genesis": ["genesis"],
    "ssangyong": ["ssangyong", "ссангйонг", "санг йонг"], "dongfeng": ["dongfeng"], "zotye": ["zotye"],
    "ravon": ["ravon", "равон"], "dodge": ["dodge", "додж"], "fiat": ["fiat", "фиат"], "livan": ["livan", "ливан"], "infiniti": ["infiniti", "инфинити"], "vortex": ["vortex", "вортекс"], "kaiyi": ["kaiyi"], "brilliance": ["brilliance"], "moskvich": ["москвич", "moskvich"],
    "belgee": ["belgee"], "tesla": ["tesla"],
}
LADA_MODELS = {"гранта": "granta", "granta": "granta", "веста": "vesta", "vesta": "vesta", "приора": "priora",
               "priora": "priora", "калина": "kalina", "kalina": "kalina", "ларгус": "largus", "largus": "largus",
               "x-ray": "xray", "xray": "xray", "нива": "niva_legend", "niva": "niva_legend", "4x4": "4x4_2121_niva",
               "самара": "2114", "samara": "2114", "iskra": "iskra"}
CYR_MODELS = {"дустер": "duster", "астра": "astra", "ноут": "note", "галант": "galant", "ланос": "lanos", "альбеа": "albea",
              "рейндж": "range_rover", "гольф": "golf", "пассат": "passat", "джетта": "jetta", "тигуан": "tiguan", "мазда": "mazda",
              "вектра": "vectra", "корса": "corsa", "мокка": "mokka", "инсигния": "insignia", "симбол": "symbol", "меган": "megane",
              "флюенс": "fluence", "каптюр": "kaptur", "аккорд": "accord", "цивик": "civic", "сивик": "civic", "пежо": "peugeot",
              "солярис": "solaris", "рио": "rio", "логан": "logan", "дастер": "duster", "сандеро": "sandero",
              "поло": "polo", "октавия": "octavia", "рапид": "rapid", "фокус": "focus", "камри": "camry",
              "королла": "corolla", "аутлендер": "outlander", "лансер": "lancer", "спортейдж": "sportage",
              "крета": "creta", "туссан": "tucson", "кашкай": "qashqai", "икс-трейл": "x-trail", "альмера": "almera",
              "нексия": "nexia", "матиз": "matiz", "джентра": "gentra", "кобальт": "cobalt", "нива": "niva",
              "лачетти": "lacetti", "авео": "aveo", "круз": "cruze", "сид": "ceed", "оптима": "optima"}
STOP = {"модели", "марки", "марка:", "модель:", "год", "года", "г", "гв", "г.в", "vin", "цвет", "легковой", "автомобиль", "седан", "хэтчбек",
        "универсал", "модель", "марка", "тип", "лс", "л.с"}


_LOOK = str.maketrans("авекмнорстухi", "abekmhopctyxi")          # русские буквы, похожие на латинские
_LOOK_BACK = str.maketrans("abekmhopctyx", "авекмнорстух")
_TRANSLIT = str.maketrans({"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "й": "y",
                           "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
                           "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ы": "y", "э": "e", "ю": "yu", "я": "ya",
                           "ь": "", "ъ": ""})


def fix_mixed(t):
    """Слова, где смешаны русские и латинские буквы («lада», «ланoс»), приводит к одному алфавиту."""
    def one(m):
        w = m.group(0)
        lat, cyr = len(re.findall(r"[a-z]", w)), len(re.findall(r"[а-я]", w))
        if not lat or not cyr:
            return w
        back = w.translate(_LOOK_BACK)
        return back if cyr > lat and not re.search(r"[a-z]", back) else w.translate(_LOOK)
    return re.sub(r"[a-zа-я0-9]+", one, t)


def parse_car(text):
    t = " " + fix_mixed(text.lower().replace("ё", "е")) + " "
    year = None
    for m in re.finditer(r"(?<!\d)(19[89]\d|20[0-2]\d)(?!\d)", t):
        ctx = t[max(0, m.start() - 40): m.end() + 15]
        if re.search(r"год|г\.в|выпуск|изготов|г\.|года|гв", ctx):
            year = int(m.group(1))
            break
    if year is None:
        m = re.search(r"(?<!\d)(199\d|20[0-2]\d)(?!\d)", t)
        year = int(m.group(1)) if m else None
    best = None
    for slug, variants in BRANDS.items():
        for v in variants:
            m = re.search(r"(?<![a-zа-я])" + re.escape(v.strip()) + r"(?![a-zа-я])", t)
            if m and (best is None or m.start() < best[1]):
                best = (slug, m.start(), m.end())
    if not best:
        return None
    slug, _, end = best
    rest = re.sub(r"[()«»\"';:,]", " ", t[end:end + 80])
    rest = re.sub(r"\b(модель|model)\s*[-–—:]?\s*", " ", rest)
    tokens = [w.strip(".-–—/") for w in rest.split()]
    tokens = [w for w in tokens if w and w not in STOP and w not in {"-", "–", "—", "(lada)", "lada", "лада", "ваз"}]
    if not tokens:
        return None
    if slug == "lada":
        for w in tokens[:4]:
            if w in LADA_MODELS:
                return slug, LADA_MODELS[w], year
            if re.fullmatch(r"\d{4,6}\w*", w):
                code = w[:4]
                if code in {"2190", "2191", "2192", "2194", "2181", "2182"}:
                    return slug, "granta", year
                if code in {"2170", "2171", "2172"}:
                    return slug, "priora", year
                if code in {"1117", "1118", "1119", "2192", "2194"}:
                    return slug, "kalina", year
                if code.startswith("21"):
                    return slug, code, year
        return None
    model = CYR_MODELS.get(tokens[0], tokens[0])
    if re.search(r"[а-я]", model):      # «примера» → primera; неверное название просто не найдётся на Дроме
        model = model.translate(_TRANSLIT)
    if slug == "mazda" and re.fullmatch(r"\d", model):
        model = "mazda" + model
    if slug == "land_rover":
        slug, model = "land_rover", "range_rover" if "range" in t else model
    if not re.fullmatch(r"[a-z0-9_\-]+", model):
        return None
    cands = [model]
    for w in tokens[1:3]:
        if not re.fullmatch(r"[a-z]+|[a-z0-9]{1,3}", w) or re.fullmatch(r"\d{3}", w):
            break
        cands.insert(0, cands[0] + "_" + w)
    return slug, tuple(cands), year


# ---------------------------------------------------------------- характеристики и VIN
VIN_YEAR = {c: y for c, y in zip("ABCDEFGHJKLMNPRSTVWXY123456789",
                                  list(range(2010, 2031)) + list(range(2001, 2010)))}


def parse_vin(text):
    """VIN из текста лота; год выпуска по 10-му символу (A=2010 … Y=2030, 1…9=2001…2009)."""
    t = text.upper().replace("О", "O").replace("Х", "X").replace("Т", "T").replace("А", "A") \
        .replace("В", "B").replace("Е", "E").replace("К", "K").replace("М", "M").replace("Н", "H") \
        .replace("Р", "P").replace("С", "C").replace("У", "Y")
    m = re.search(r"(?<![A-Z0-9])([A-HJ-NPR-Z0-9]{17})(?![A-Z0-9])", t)
    if not m or not re.search(r"\d", m.group(1)) or not re.search(r"[A-Z]", m.group(1)):
        return None, None
    vin = m.group(1)
    y = VIN_YEAR.get(vin[9])
    if y and y > int(time.strftime("%Y")) + 1:
        y = None
    return vin, y


def vin_typo(text):
    """VIN с опечаткой (16 или 18 знаков после слова VIN) — чтобы бот показал его, а не «нет VIN»."""
    t = text.upper().translate(str.maketrans("ОХТАВЕКМНРСУ", "OXTABEKMHPCY"))
    m = re.search(r"(?:VIN|ВИН).{0,30}?(?<![A-Z0-9])([A-Z0-9]{16}|[A-Z0-9]{18})(?![A-Z0-9])", t)
    return m.group(1) if m and re.search(r"\d", m.group(1)) and re.search(r"[A-Z]", m.group(1)) else ""


def parse_specs(text):
    """Объём (л), мощность (л.с.), коробка (auto/manual), пробег (км) из текста лота."""
    t = text.lower().replace("ё", "е").replace("\xa0", " ")
    sp = {}
    m = re.search(r"(?<![\d.,])([0-9][.,][0-9])\s*(л\b|л\.|литр|l\b|at|mt|cvt|amt|mpi|tsi|tfsi|tdi|i\b|\(|-|\s)", t)
    m2 = re.search(r"объ[её]м\w*([^0-9]{0,50}?)(\d{3,4})(?![\d.,]\d)(\s*(?:куб|см|cm))?", t)
    if m2 and not (re.search(r"куб|см", m2.group(1)) or m2.group(3)):
        m2 = None
    if m2 and 600 <= int(m2.group(2)) <= 7000:
        sp["volume"] = round(int(m2.group(2)) / 1000, 1)
    elif m and 0.6 <= float(m.group(1).replace(",", ".")) <= 7.0 and re.search(
            r"двиг|объ[её]м|л\.?\s*с|лс|\bл\b|литр|at|mt|cvt|i\b", t[max(0, m.start() - 30): m.end() + 30]):
        sp["volume"] = float(m.group(1).replace(",", "."))
    m = re.search(r"(\d{2,3})(?:[.,]\d+)?\s*(?:\(\s*\d+[.,]?\d*\s*\)\s*)?(?:л\.?\s*с\.?|лс\b|hp\b|л/с)", t) or \
        re.search(r"мощн\w*[^0-9]{0,40}(\d{2,3})(?:[.,]\d+)?", t)
    if m and 40 <= int(m.group(1)) <= 800:
        sp["power"] = int(m.group(1))
    if re.search(r"акпп|автомат|вариатор|\bcvt\b|робот|\bat\b|\bamt\b|dsg", t):
        sp["gearbox"] = "auto"
    elif re.search(r"мкпп|механик|механич\w* (короб|кпп|трансм)|\bmt\b", t):
        sp["gearbox"] = "manual"
    m = re.search(r"пробег\w*[^0-9]{0,40}(\d[\d\s]{1,8})\s*(тыс|км)", t) or \
        re.search(r"(?<![\d])(\d{1,3}(?:\s\d{3})|\d{4,7})\s*км\b", t)
    if m:
        km = int(re.sub(r"\D", "", m.group(1)))
        if len(m.groups()) > 1 and m.group(2) == "тыс":
            km *= 1000
        if 1000 <= km <= 1_500_000:
            sp["mileage"] = km
    return sp


# ---------------------------------------------------------------- рыночная цена (Drom)
DROM_PAGES = 2   # сколько страниц Drom (по 20 объявлений) брать для сравнения
DROM_DELAY_SEC = 2.5   # пауза между запросами к Drom (с сервера Drom ограничивает частые запросы)
# Прокси для Drom (на сервере: socks5h://127.0.0.1:10800 — туннель на NL, т.к. Drom режет IP сервера).
# Задаётся переменной окружения TORGI_DROM_PROXY (в /etc/cron.d/torgi); пусто — напрямую.
DROM_PROXY = os.environ.get("TORGI_DROM_PROXY", "")
_market_cache = {}   # кэш страниц Drom: url -> список объявлений


_route_blocked = {}   # маршрут -> время, до которого Drom его ограничил


def drom_get(url, params):
    """Запрос к Drom. Маршруты: напрямую и через DROM_PROXY (если задан). На 429
    («слишком много запросов») маршрут откладывается на 15 мин и берётся другой;
    если ограничены все — ждём ближайший."""
    routes = [""] + ([DROM_PROXY] if DROM_PROXY else [])
    for attempt in range(8):
        now = time.time()
        free = [x for x in routes if _route_blocked.get(x, 0) <= now]
        if not free:
            wait = min(_route_blocked.values()) - now + 5
            log(f"Drom ограничил все маршруты, жду {int(wait)} с")
            time.sleep(wait)
            continue
        route = free[attempt % len(free)]
        try:
            r = requests.get(url, params=params, headers={"User-Agent": UA}, timeout=60,
                             proxies={"http": route, "https": route} if route else None)
        except requests.RequestException:
            time.sleep(20)
            continue
        time.sleep(DROM_DELAY_SEC)
        if r.status_code != 429:
            return r
        _route_blocked[route] = time.time() + 15 * 60
        log(f"Drom: 429 на маршруте {'через прокси' if route else 'напрямую'}, откладываю его на 15 мин")
    log("Drom так и не ответил — пропускаю эту модель")
    return None


def drom_listings(brand, model, year, volume=None):
    """Объявления Drom: цена, объём, мощность, коробка, пробег. По всей России."""
    params = {"minyear": year, "maxyear": year} if year else {}
    if volume:
        params.update({"mv": volume, "xv": volume})
    out = []
    for page in range(1, DROM_PAGES + 1):
        url = f"https://auto.drom.ru/{brand}/{model}/" + (f"page{page}/" if page > 1 else "")
        key = url + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        if key in _market_cache:
            items = _market_cache[key]["v"]
        else:
            r = drom_get(url, params)
            if r is None:          # Drom не ответил / ограничил запросы — без кэша, попробуем в след. раз
                return out or None
            if r.status_code != 200 or f"/{brand}/{model}/" not in r.url:
                _market_cache[key] = {"t": time.time(), "v": None}   # модели нет — drom редиректит на страницу марки
                return out or None
            r.encoding = "cp1251"
            items = []
            for b in re.split(r'data-ftid="bulls-list_bull"', r.text)[1:]:
                p = re.search(r'data-ftid="bull_price">([\d\s\xa0 ]+)<', b)
                if not p:
                    continue
                desc = strip_html(" , ".join(re.findall(r'data-ftid="bull_description-item"[^>]*>(.*?)</span>', b, re.S)))
                it = {"price": int(re.sub(r"\D", "", p.group(1)))}
                it.update(parse_specs(desc))
                if it["price"] > 30000:
                    items.append(it)
            _market_cache[key] = {"t": time.time(), "v": items}
        if items is None:
            return out or None
        out += items
        if len(items) < 20:
            break
    return out


def _similar(items, specs, use):
    res = items
    if "volume" in use:
        res = [i for i in res if i.get("volume") and abs(i["volume"] - specs["volume"]) < 0.15]
    if "power" in use:
        res = [i for i in res if i.get("power") and abs(i["power"] - specs["power"]) <= specs["power"] * 0.1]
    if "gearbox" in use:
        res = [i for i in res if i.get("gearbox") == specs["gearbox"]]
    if "mileage" in use:
        lo, hi = specs["mileage"] * 0.5, specs["mileage"] * 1.5 + 30000
        res = [i for i in res if i.get("mileage") and lo <= i["mileage"] <= hi]
    return res


def market_price(car, specs=None):
    """Медиана цен похожих объявлений Drom. Сначала ищем по всем известным
    параметрам лота; если похожих меньше 3 — ослабляем условия
    (сначала пробег, потом мощность, коробку, объём)."""
    brand, models, year = car
    specs = specs or {}
    models = [m for m in (models if isinstance(models, tuple) else (models,)) if m]
    # Запасные написания модели для адреса Дрома: rav_4 → rav4, jf_optima → optima, BMW 3 → 3-series
    for m in list(models):
        for alt in (m.replace("_", ""), m.split("_")[-1], f"{m}-series" if m.isdigit() else ""):
            if alt and alt not in models:
                models.append(alt)
    for model in models:
        items = drom_listings(brand, model, year, specs.get("volume"))
        if specs.get("volume") and not items:      # с фильтром объёма ничего — пробуем без него
            items = drom_listings(brand, model, year)
        if not items:
            continue
        order = [k for k in ("volume", "gearbox", "power", "mileage") if k in specs]
        for drop in range(len(order) + 1):
            use = order[:len(order) - drop]
            sim = _similar(items, specs, use)
            if len(sim) >= 3:
                labels = {"volume": f"{specs.get('volume')} л", "gearbox": "АКПП" if specs.get("gearbox") == "auto" else "МКПП",
                          "power": f"{specs.get('power')} л.с.", "mileage": f"пробег ~{(specs.get('mileage') or 0) // 1000} тыс. км"}
                return {"price": statistics.median(i["price"] for i in sim), "n": len(sim),
                        "matched": ", ".join(labels[k] for k in use),
                        "url": f"https://auto.drom.ru/{brand}/{model}/" + (f"?minyear={year}&maxyear={year}" if year else "")}
    return None


# ---------------------------------------------------------------- рынок по Авто.ру
AUTORU_MARK = {"lada": "vaz", "mercedes-benz": "mercedes", "great_wall": "great_wall"}


def autoru_slugs(brand, model):
    mark = AUTORU_MARK.get(brand, brand).replace("-", "_")
    model = re.sub(r"^mazda(?=\d)", "", str(model)).replace("-", "_")
    return mark, model


def autoru_state(url):
    """Данные выдачи Авто.ру: несколько <script class="RIS">, первый начинается с «{»,
    остальные — продолжения в неизвестном порядке. Закрыто для серверов, работает с домашнего IP."""
    r = requests.get(url, headers={"User-Agent": UA}, timeout=40)
    if "showcaptcha" in r.url or r.status_code != 200:
        return None
    parts = dict(re.findall(r'<script[^>]*class="RIS"[^>]*data-webpack-chunk-id="(\d+)"[^>]*>(.*?)</script>', r.text, re.S))
    heads = [k for k, v in parts.items() if v.startswith("{")]
    if not heads or len(parts) > 6 or sum(map(len, parts.values())) > 8_000_000:
        return None
    rest = [k for k in parts if k != heads[0]]
    deadline = time.time() + 15       # перебор порядка кусков не должен затягиваться
    for perm in itertools.permutations(rest):
        if time.time() > deadline:
            return None
        try:
            return json.loads(parts[heads[0]] + "".join(parts[k] for k in perm))
        except ValueError:
            continue
    return None


def rub(x):
    """Цена из чужих данных: только правдоподобное число."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if 30_000 <= f <= 100_000_000 else None


def trimmed(values):
    """Без выбросов: цены вне 0.4–2.5 от медианы (ошибки, битые, «цена для обмена»)."""
    med = statistics.median(values)
    return [x for x in values if 0.4 * med <= x <= 2.5 * med]


def autoru_market(brand, models, year):
    """Рынок по Авто.ру: медиана цен и собственная оценка Авто.ру (predicted_price_ranges.q4060)
    по объявлениям той же марки, модели и года по всей России."""
    models = [models] if isinstance(models, str) else list(models)
    for model in models:
        mark, code = autoru_slugs(brand, model)
        url = f"https://auto.ru/cars/{mark}/{code}/" + (f"{year}-year/" if year else "") + "used/"
        try:
            st = autoru_state(url)
        except requests.RequestException:
            return None
        offers = ((st or {}).get("listing") or {}).get("data", {}).get("offers") or []
        prices, est = [], []
        for o in offers:
            vi = o.get("vehicle_info") or {}
            if str((vi.get("model_info") or {}).get("code", "")).lower() != code.lower():
                continue                 # Авто.ру подмешивает похожие модели
            if year and (o.get("documents") or {}).get("year") != year:
                continue
            rur = rub((o.get("price_info") or {}).get("RUR"))
            if rur:
                prices.append(rur)
            rng = (o.get("predicted_price_ranges") or {}).get("q4060") or {}
            lo, hi = rub(rng.get("from")), rub(rng.get("to"))
            if lo and hi:
                est.append((lo + hi) / 2)
        prices = trimmed(prices) if prices else []
        if len(prices) >= 5:
            return {"price": statistics.median(prices), "estimate": statistics.median(est) if est else None,
                    "n": len(prices), "url": url}
        time.sleep(2)
    return None


def lot_market(d):
    """Рыночная цена лота: Дром (похожие по двигателю, коробке, пробегу) и Авто.ру."""
    text = (d.get("title") or "") + " " + (d.get("description") or "")
    car = parse_car(d.get("title") or "") or parse_car(text)
    if not car:
        return None
    if not car[2]:
        car = (car[0], car[1], parse_vin(text)[1])
    specs = parse_specs(text)
    out = {}
    try:
        drom = market_price(car, specs)
    except Exception as e:  # noqa: BLE001 — сбой одного источника не мешает другому
        log(f"рынок Дром: {type(e).__name__}")
        drom = None
    if drom:
        out["drom"] = {k: drom.get(k) for k in ("price", "n", "matched", "url")}
    try:
        au = autoru_market(car[0], car[1], car[2])
    except Exception as e:  # noqa: BLE001
        log(f"рынок Авто.ру: {type(e).__name__}")
        au = None
    if au:
        out["autoru"] = au
    if not out:
        return None
    vals = [x["price"] for x in out.values() if isinstance(x.get("price"), (int, float))]
    if not vals:
        return None
    out["avg"] = sum(vals) / len(vals)
    out["spread"] = round((max(vals) / min(vals) - 1) * 100)   # насколько расходятся площадки, %
    return out


# ---------------------------------------------------------------- фильтр битых
def bad_reason(lot):
    """Возвращает найденное «плохое» выражение или None."""
    text = (lot.get("title", "") + " " + lot.get("description", "")).lower().replace("ё", "е")
    for g in GOOD_PHRASES:
        text = re.sub(g, " ", text)
    for p in BAD_PATTERNS:
        m = re.search(p, text)
        if m:
            return m.group(0)
    return None


# ---------------------------------------------------------------- хэштеги
def discount(d):
    return 1 - d["min_price"] / d["market"]["price"]


BUY_MAX_RATIO = 0.6     # «ТОРГИ»: цена выкупа ниже рынка на 40% и больше
BUY_MAX_RATIO_NIS = 0.7  # НИС — мягче: ниже рынка на 30% и больше
BUY_STEP_FROM_END = 3   # «ТОРГИ»: обычно выкупают на 3-й с конца ступени — до самой нижней цены не доходит


def buy_price(d):
    """Цена, по которой лот реально выкупают: 3-я с конца ступень графика; в коротких торгах
    (не больше 3 ступеней) и без графика — минимальная."""
    levels = sorted({r[2] for r in d.get("schedule") or [] if len(r) > 2 and r[2]}, reverse=True)
    if len(levels) <= BUY_STEP_FROM_END:
        return d.get("min_price") or (levels[-1] if levels else None)
    return levels[-BUY_STEP_FROM_END]


def buy_ok(d):
    """Для «ТОРГИ»: цена выкупа ниже рынка на 40%+ (НИС — на 30%+)."""
    bp = buy_price(d)
    return bool(bp) and bp < d["market"]["price"] * (BUY_MAX_RATIO_NIS if d["source"] == "НИС" else BUY_MAX_RATIO)


def min_ok(d):
    """Прежний отбор по минимальной цене — для «Крайних предложений»."""
    return d["min_price"] < d["market"]["price"] * (NIS_MAX_RATIO if d["source"] in SOFT_SOURCES else MAX_RATIO)


def _region_hits(d, names):
    """Регион лота среди names: точно по названию региона площадки, иначе по адресу —
    только «<Имя> обл…» или «г <город>» (а не любое вхождение, вроде «ул Орловская»)."""
    rn = (d.get("region_name") or "").lower()
    if rn:
        return any(rn.startswith(n.lower()) for n in names)
    addr = (d.get("region") or "").lower().replace("ё", "е")
    stems = [n.lower()[:-3] for n in names]   # «воронежская» → «воронеж»
    return bool(re.search(r"\b(" + "|".join(stems) + r")\w*\s+(обл|область)\b", addr) or
                re.search(r"(^|[\s,])г\.?\s*(" + "|".join(CITY_STEMS.get(n, n.lower()[:-3]) for n in names) + r")\w*\b", addr))


CITY_STEMS = {"Воронежская": "воронеж", "Белгородская": "белгород", "Липецкая": "липецк",
              "Курская": "курск", "Тамбовская": "тамбов", "Орловская": "орел"}


PRICE_TAGS = [(100_000, "#до100тыс"), (300_000, "#до300тыс"), (500_000, "#до500тыс"), (1_000_000, "#до1млн")]
SOURCE_TAGS = {"ЦДТ": "#ЦДТ", "МЭТС": "#МЭТС", "ТоргГрупп": "#ТоргГрупп", "НИС": "#НИС", "Сканлот": "#Сканлот", "Профит": "#Профит",
               "АрбБитЛот": "#АрбБитЛот", "Южная ЭТП": "#ЮжнаяЭТП", "АукционПРО": "#АукционПРО"}


def _is_moscow_city(d):
    rn = (d.get("region_name") or "").lower().replace(" ", "")
    if rn:
        return rn.startswith(("г.москва", "москва"))
    return bool(re.search(r"(^|[\s,])г\.?\s*москва\b", (d.get("region") or "").lower()))


def tags(d, hot=False):
    """Хэштеги поста (по ним работает поиск из закреплённого сообщения):
    регион, ценовой диапазон (в «ТОРГИ» — цены выкупа, в горящих — минимальной), площадка, суперцена;
    для горящих — #горящие, #беззаявок (заявок нет), #последнийшанс."""
    out = []
    if _region_hits(d, [HOME_REGION]):
        out.append("#Воронеж")
    if _region_hits(d, NEAR_REGIONS):
        out.append("#Черноземье")
    if _is_moscow_city(d):
        out.append("#Москва")
    elif _region_hits(d, ["Московская"]):
        out.append("#МосковскаяОбласть")
    price = d["min_price"] if hot else (buy_price(d) or d["min_price"])   # «ТОРГИ» — по цене выкупа
    if 1 - price / d["market"]["price"] >= SUPER_DISCOUNT:
        out.append("#суперцена")
    out.append(next((t for lim, t in PRICE_TAGS if price <= lim), "#от1млн"))
    if d.get("source") in SOURCE_TAGS:
        out.append(SOURCE_TAGS[d["source"]])
    if hot:
        out.append("#горящие")
        if d.get("requests") == 0:
            out.append("#беззаявок")
        if d.get("last_call"):
            out.append("#последнийшанс")
    return out


def super_line(d):
    return f"💎 СУПЕРЦЕНА −{round(discount(d) * 100)}% к рынку" if discount(d) >= SUPER_DISCOUNT else None


# ---------------------------------------------------------------- горящие лоты
def _dt(x):
    from datetime import datetime
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            return datetime.strptime(x.strip(), fmt)
        except (ValueError, AttributeError):
            pass
    return None


def hot_info(d):
    """Окно минимальной цены по графику снижения: когда начинается, когда кончается,
    сколько дней осталось подать заявку, текущая цена. None — если график не разобран."""
    from datetime import datetime
    rows = [r for r in d.get("schedule") or [] if _dt(r[0]) and _dt(r[1]) and r[2]]
    if not rows:
        return None
    now = datetime.now()
    mn = min(r[2] for r in rows)
    mins = [r for r in rows if r[2] == mn]
    start, end = _dt(mins[0][0]), _dt(mins[-1][1])
    cur = next((r for r in rows if _dt(r[0]) <= now < _dt(r[1])), None)
    return {"min_price": mn, "start": start, "end": end,
            "days_left": (end - now).total_seconds() / 86400,
            "current_price": cur[2] if cur else (rows[0][2] if now < _dt(rows[0][0]) else None),
            "current_end": _dt(cur[1]) if cur else None,
            "deposit": mins[0][3] if len(mins[0]) > 3 else None}


def is_hot(d):
    h = hot_info(d)
    if not h or h["current_price"] is None:
        return False
    return (HOT_MIN_DAYS <= h["days_left"] <= HOT_MAX_DAYS
            and h["current_price"] <= h["min_price"] * HOT_MAX_PRICE_RATIO)


def is_last_call(d):
    """Горящий, до конца ≤ LAST_CALL_DAYS дней и заявок нет."""
    if not is_hot(d) or d.get("requests") is None or d["requests"] > 0:
        return False
    return hot_info(d)["days_left"] <= LAST_CALL_DAYS


def deposit_short(text):
    """«…задаток в размере 10% начальной цены… реквизиты…» → «10% от начальной цены продажи».
    Исходный текст никогда не выводится (там бывают ФИО получателя и номера счетов)."""
    text = re.sub(r"\s+", " ", text or "")
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:\([^)]*\)\s*)?(?:%|процент\w*)\s*(?:\([^)]*\)\s*)?(?:от\s+)?((?:начальн|текущ|цен)[а-яё]*(?:\s+[а-яё]+){0,2})?", text, re.I)
    if m:
        return f"{m.group(1)}% от " + (m.group(2) or "цены")
    return "по условиям торгов (см. карточку лота)"


# Платёжные реквизиты и данные получателей в посты не попадают никогда.
PII_LINE = re.compile(r"\b\d{20}\b|\bр/с\b|\bБИК\b|\bИНН\b|получател|на имя|реквизит|"
                      r"корр?\.?\s*сч|л/с|наименование банка|назначение платеж", re.I)


def scrub(text):
    """Убрать из текста поста строки с реквизитами (страховка поверх deposit_short)."""
    out = []
    for l in text.split("\n"):
        m = PII_LINE.search(l)
        if not m or l.startswith(("Лот:", "VIN:")):
            out.append(l)
        elif l.startswith("📝") and m.start() > 25:     # описание — обрезать до реквизитов
            out.append(l[:m.start()].rstrip(" ,;:–-") + "…")
    return "\n".join(out)


def requests_line(d):
    n = d.get("requests")
    if n is None:
        return None
    return "📭 Заявок пока нет" if n == 0 else f"📨 Заявок: {n}"


def hot_caption(d):
    h = hot_info(d)
    disc = round((1 - h["min_price"] / d["market"]["price"]) * 100)
    in_min = h["start"] <= __import__("datetime").datetime.now()
    lines = [
        (f"🚨 ПОСЛЕДНИЙ ШАНС: заявок нет, до конца приёма {max(0, int(hot_info(d)['days_left']))} дн."
         if d.get("last_call") else "⏰ КРАЙНЕЕ ПРЕДЛОЖЕНИЕ — торги скоро закончатся"),
        super_line(d),
        f"🔨 {d['car_name']}",
        f"📍 {d['region']}" if d.get("region") else None,
        " ".join(tags(d, hot=True)) or None,
        "",
        f"🛣 Пробег: {d['specs']['mileage']:,} км".replace(",", " ") if (d.get("specs") or {}).get("mileage") else None,
        f"Минимальная цена: {money(h['min_price'])}",
        (f"✅ Действует сейчас — заявку можно подать до {h['end']:%d.%m.%Y %H:%M}"
         if in_min else
         f"Действует с {h['start']:%d.%m.%Y %H:%M} до {h['end']:%d.%m.%Y %H:%M}"),
        f"⏳ До конца приёма заявок: {int(h['days_left'])} дн.",
        requests_line(d),
        (f"Сейчас цена: {money(h['current_price'])}" + (f" (до {h['current_end']:%d.%m %H:%M})" if h["current_end"] else ""))
        if not in_min else None,
        f"Задаток на минимальной цене: {money(h['deposit'])}" if h.get("deposit") else
        (f"Задаток: {deposit_short(d['deposit_info'])}" if d.get("deposit_info") else None),
        "",
        f"Рыночная цена: ~{money(d['market']['price'])} (Drom, медиана {d['market']['n']} похожих"
        + (f": {d['market']['matched']})" if d["market"].get("matched") else ")"),
        f"🔥 Минимальная цена ниже рынка на {disc}%",
        f"Начальная цена была: {money(d['start_price'])}" if d.get("start_price") else None,
        "",
        "📝 " + (d.get("description") or d["title"] if d["source"] == "МЭТС" else d["title"])[:300],
        "",
        f"VIN: {d['vin']}" if d.get("vin") else None,
        (f"Площадка: {d['etp'] or 'см. в лоте'} (найдено на ScanLot)" if d["source"] == "Сканлот" else f"Площадка: {d['source']}"),
        f"Лот: {d['url']}",
        f"На площадке торгов: {d['etp_url']}" if d.get("etp_url") else None,
    ]
    return scrub("\n".join(x for x in lines if x is not None))[:1024]


# ---------------------------------------------------------------- Telegram
def caption(d):
    bp = buy_price(d) or d["min_price"]
    disc = round((1 - bp / d["market"]["price"]) * 100)
    lines = [
        super_line(d),
        f"🔨 {d['car_name']}" + ("" if d.get("year") else " (год не указан — проверьте в лоте)"),
        f"📍 {d['region']}" if d.get("region") else None,
        " ".join(tags(d)) or None,
        "",
        f"🛣 Пробег: {d['specs']['mileage']:,} км".replace(",", " ") if (d.get("specs") or {}).get("mileage") else None,
        f"Начальная цена: {money(d['start_price'])}" if d.get("start_price") else None,
        f"Текущая цена: {money(d['current_price'])}" if d.get("current_price") else None,
        f"Минимальная (конечная) цена: {money(d['min_price'])}",
        f"🎯 Ориентир выкупа (3-я цена с конца): {money(bp)}" if bp != d["min_price"] else None,
        f"Рыночная цена: ~{money(d['market']['price'])} (Drom, медиана {d['market']['n']} похожих"
        + (f": {d['market']['matched']})" if d["market"].get("matched") else ", только марка/модель/год)"),
        f"🔥 Ниже рынка на {disc}%" + (" по цене выкупа" if bp != d["min_price"] else ""),
        "",
        "📝 " + (d.get("description") or d["title"] if d["source"] == "МЭТС" else d["title"])[:350],
        "📷 На площадке нет фото — спросите у организатора торгов (контакты в карточке лота)"
        if d["source"] == "НИС" and not d.get("photo_docs") else None,
        "",
        f"Тип: публичное предложение (торги на понижение), {d['status'] or ''}".rstrip(", "),
        (f"{'Текущий период цены до' if d['source'] == 'МЭТС' else 'Приём заявок до'}: {d['end_date']}"
         if d.get("end_date") else None),
        f"VIN: {d['vin']}" if d.get("vin") else None,
        (f"Площадка: {d['etp'] or 'см. в лоте'} (найдено на ScanLot)" if d["source"] == "Сканлот" else f"Площадка: {d['source']}"),
        f"Лот: {d['url']}",
        f"На площадке торгов: {d['etp_url']}" if d.get("etp_url") else None,
    ]
    return scrub("\n".join(x for x in lines if x is not None))[:1024]


def _tg_error(e):
    """Текст ошибки сети без токена бота (он есть в URL запроса)."""
    return str(e).replace(TG_TOKEN, "<token>")[:200]


def tg_send(d):
    """Публикует лот. Возвращает message_id или None. Сетевые ошибки не роняют скрипт:
    до 3 попыток с паузой 1 мин; неопубликованное уйдёт при следующем запуске."""
    base = f"https://api.telegram.org/bot{TG_TOKEN}"
    cap = caption(d)
    photo = None
    if d.get("image") and image_url_ok(d["image"]):
        try:
            img = requests.get(d["image"], headers={"User-Agent": UA}, timeout=60, verify=tls_for(d["image"]))
            if img.ok and img.headers.get("content-type", "").startswith("image") and len(img.content) < 5_000_000:
                photo = img.content
        except requests.RequestException as e:
            log(f"фото не скачалось: {e}")
    for attempt in range(3):
        try:
            if photo:
                r = requests.post(f"{base}/sendPhoto", data={"chat_id": TG_CHAT, "caption": cap},
                                  files={"photo": ("lot.jpg", photo)}, timeout=60)
                if r.ok:
                    return r.json()["result"]["message_id"]
                log(f"sendPhoto: {r.status_code} {r.text[:200]}")
            r = requests.post(f"{base}/sendMessage", data={"chat_id": TG_CHAT, "text": cap,
                                                           "disable_web_page_preview": "true"}, timeout=60)
            if r.ok:
                return r.json()["result"]["message_id"]
            log(f"sendMessage: {r.status_code} {r.text[:200]}")
            return None
        except requests.RequestException as e:
            log(f"Telegram недоступен (попытка {attempt + 1}/3): {_tg_error(e)}")
            time.sleep(60)
    return None


# ---------------------------------------------------------------- фото лотов
IMAGE_HOSTS = ("torgi.cdtrf.ru", "m-ets.ru", "bankrot.torggroup.org", "nistp.ru", "scanlot.ru", "etp-profit.ru", "au-pro.ru")


def image_url_ok(url):
    """Фото качаем только с самих площадок (адрес берётся из HTML чужого сайта)."""
    from urllib.parse import urlparse
    u = urlparse(url or "")
    if u.hostname == "scanlot.ru" and not u.path.startswith("/s3-images/"):   # /static/… — логотип сайта вместо фото
        return False
    return u.scheme == "https" and (u.hostname or "") in IMAGE_HOSTS


# ---------------------------------------------------------------- живые лоты (для автоудаления постов)
def lot_end(d):
    """Окончание приёма заявок по лоту (последний период графика) — ISO-строка или None."""
    rows = [r for r in d.get("schedule") or [] if _dt(r[1])]
    if rows:
        return max(_dt(r[1]) for r in rows).isoformat(timespec="minutes")
    e = _dt(d.get("end_date") or "") if d.get("source") != "МЭТС" else None   # у МЭТС в списке — конец периода
    return e.isoformat(timespec="minutes") if e else None


def parse_fuel(text):
    """Топливо из текста лота: diesel / petrol / hybrid / electric / gas или None."""
    t = (text or "").lower().replace("ё", "е")
    if re.search(r"гибрид|hybrid", t):
        return "hybrid"
    if re.search(r"электромоб|электрич\w* (двиг|авто)|\bev\b|электро\b", t):
        return "electric"
    if re.search(r"дизел|diesel|\btdi\b|\bcrdi\b|\bdci\b|\bhdi\b|\bcdi\b|\d{3}d\b|\d\.\dd\b|xdrive\d{2}d", t):
        return "diesel"
    if re.search(r"бензин|petrol|gasoline|\btsi\b|\btfsi\b|\bmpi\b|\bgdi\b", t):
        return "petrol"
    if re.search(r"газ\b|\bгбо\b|метан|пропан", t):
        return "gas"
    return None


def want_info(lot):
    """Короткая карточка лота для поиска по запросам («/хочу BMW 2017-2022 3.0 дизель»)."""
    text = " ".join(str(lot.get(k) or "") for k in ("title", "engine", "gearbox_text", "description"))
    car = parse_car(text) or (None, (), None)
    models = [car[1]] if isinstance(car[1], str) else [m for m in car[1] or () if m]
    sp = parse_specs(text)
    if "volume" not in sp:                                  # ScanLot: «2,0 л / 150 л.с. / Дизель»
        m = re.search(r"(\d[.,]\d)\s*л\b", str(lot.get("engine") or ""))
        if m:
            sp["volume"] = float(m.group(1).replace(",", "."))
    return {"t": (car_title(text) or str(lot.get("title") or ""))[:80], "b": car[0], "m": " ".join(models)[:60], "y": car[2],
            "vol": sp.get("volume"), "hp": sp.get("power"), "gear": sp.get("gearbox"), "fuel": parse_fuel(text),
            "p": lot.get("current_price"), "min": lot.get("min_price"), "url": lot.get("url"),
            "etp_url": lot.get("etp_url") or "", "etp": lot.get("etp") or "", "reg": str(lot.get("region_name") or "")[:40],
            "bad": bool(bad_reason(lot))}


def _safe_want_info(lot):
    try:
        return want_info(lot)
    except Exception as e:  # noqa: BLE001 — карточка для поиска не должна ломать автоудаление постов
        log(f"поиск по запросам: лот {lot.get('id')} не разобран ({type(e).__name__})")
        return {}


def write_active(lots, path):
    """Все собранные лоты (до фильтров): окончание торгов и расстояние. По этому файлу
    GitHub удаляет посты: торги закончились, лот снят с площадки, регион дальше MAX_KM.
    sources_ok — площадки, которые ответили (по остальным «лот пропал» не считается)."""
    data = {"created": time.strftime("%Y-%m-%dT%H:%M"), "max_km": MAX_KM,
            "sources_ok": sorted({lot["source"] for lot in lots} - ({"НИС"} if _nis_incomplete[0] else set())
                                 - ({"Сканлот"} if _scan_incomplete[0] else set())),
            "unknown": sorted(_nis_unknown),
            "lots": {lot["id"]: {"end": lot_end(lot), "km": lot.get("km"), "source": lot["source"],
                                 "vin": parse_vin((lot.get("title") or "") + " " + (lot.get("description") or ""))[0],
                                 **_safe_want_info(lot)}
                     for lot in lots}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False))
    log(f"Живые лоты для автоудаления: {len(lots)} ({', '.join(data['sources_ok'])}) → {path}")


# ---------------------------------------------------------------- FRESH (freshauto.ru) — сравнение для «Моих лотов»
FRESH_BASE = "https://freshauto.ru"
FRESH_PAGES = 4          # страниц каталога по модели (по 30 машин)
FRESH_EXAMPLES = 3       # сколько объявлений показать в сообщении
_fresh_brands = {}


def _norm(s):
    return re.sub(r"[^a-z0-9а-я]", "", re.sub(r"\(.*?\)", "", (s or "").lower()))


def fresh_offers(page_html):
    """Машины из страницы каталога FRESH (данные лежат JSON-ом в странице)."""
    out = []
    starts = [m.start() for m in re.finditer(r'\{"id":\d+,"avito_video"', page_html)]
    for i, a in enumerate(starts):
        seg = page_html[a:starts[i + 1] if i + 1 < len(starts) else a + 20000]
        get = lambda k: (re.search(r'"%s":("(?:[^"\\]|\\.)*"|-?\d+|null)' % k, seg) or [None, "null"])[1]
        val = lambda k: (json.loads(get(k)) if get(k) else None)
        try:
            o = {k: val(k) for k in ("brand_name", "model_name", "year", "price", "mileage", "modification_name", "slug", "city")}
        except ValueError:
            continue
        if o["price"] and o["year"] and o["slug"]:
            out.append(o)
    return out


def fresh_brand(brand):
    """Наш код марки (lada, mercedes-benz, land_rover) → адрес марки на FRESH (lada-vaz, mercedes-benz…)."""
    if not _fresh_brands:
        r = requests.get(FRESH_BASE + "/cars/used/", headers={"User-Agent": UA}, timeout=60)
        r.raise_for_status()
        _fresh_brands["-"] = "-"
        for sub, name in re.findall(r'"subdomain":"([a-z0-9-]+)","brand_name":"([^"]+)"', r.text):
            _fresh_brands.setdefault(_norm(name), sub)
            _fresh_brands.setdefault(_norm(sub), sub)
    return (_fresh_brands.get(_norm(brand.replace("_", " "))) or _fresh_brands.get(_norm(brand.split("_")[0]))
            or brand.replace("_", "-"))


def fresh_slug(name):
    """«3 серии» → 3-serii, «E-Класс» → e-klass (так FRESH строит адрес модели)."""
    s = name.lower().replace("ё", "е").translate(_TRANSLIT)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def fresh_model(sub, models):
    """Модель лота → (название на FRESH, адрес каталога) по списку моделей со страницы марки."""
    r = requests.get(f"{FRESH_BASE}/cars/used/{sub}/", headers={"User-Agent": UA}, timeout=60)
    r.raise_for_status()
    m = re.search(r'"models_by_brand":\[\{"brand_name":"[^"]+","models":(\[.*?\])', r.text)
    names = [x["name"] for x in json.loads(m.group(1))] if m else []
    for want in models[::-1] + models:
        for cand in (want, want.replace("_", " "), want.split("_")[-1]):
            w = _norm(cand)
            if not w:
                continue
            exact = [n for n in names if _norm(n) == w]
            # «3» → «3 серии», «e» → «E-Класс», «x5» → «X5» (но не «X5 M», если есть точное совпадение)
            first = [n for n in names if _norm(re.split(r"[\s-]", n.lower().replace("ё", "е"))[0]) == w
                     and not re.search(r"\b(amg|m|gran|coupe|cross)\b", n.lower())]
            hit = (exact or first or [None])[0]
            if hit:
                return hit, f"{FRESH_BASE}/cars/used/{sub}/{fresh_slug(hit)}/"
    return None, None


def fresh_market(car, specs=None):
    """Машины той же марки, модели и года у FRESH (дилер с пробегом, Москва): медиана, разброс, примеры.
    {"n": 0, …} — таких машин сейчас нет; исключение requests — сайт не ответил."""
    brand, models, year = car
    specs = specs or {}
    models = [m for m in (models if isinstance(models, (tuple, list)) else (models,)) if m]
    sub = fresh_brand(brand)
    model_name, url = fresh_model(sub, models) if models else (None, None)
    offers = []
    if url:
        for page in range(1, FRESH_PAGES + 1):
            r = requests.get(url, params={"page": page} if page > 1 else None, headers={"User-Agent": UA}, timeout=60)
            if not r.ok:
                break
            part = [o for o in fresh_offers(r.text) if _norm(o["model_name"]) == _norm(model_name)]
            new = [o for o in part if o["slug"] not in {x["slug"] for x in offers}]
            if not new:
                break
            offers += new
            if not re.search(r"[?&]page=%d\b" % (page + 1), r.text):
                break
            time.sleep(1)
    name = (offers[0]["brand_name"] + " " + offers[0]["model_name"]) if offers else \
        f"{brand.replace('_', ' ').title()} {(model_name or models[-1] if models else '').replace('_', ' ').title()}"
    if not offers:
        return {"n": 0, "url": url or f"{FRESH_BASE}/cars/used/{sub}/", "query": name + (f", {year}" if year else "")}
    pick, span = offers, ""
    if year:
        pick = [o for o in offers if o["year"] == year]
        span = str(year)
        if len(pick) < 2:
            pick = [o for o in offers if abs(o["year"] - year) <= 1]
            span = f"{year - 1}–{year + 1}"
    vol = specs.get("volume")
    if vol and len(pick) > 2:
        same = [o for o in pick if (m := re.match(r"(\d\.\d)", o.get("modification_name") or "")) and abs(float(m.group(1)) - vol) <= 0.1]
        if len(same) >= 2:
            pick, span = same, span + f", {vol:.1f} л"
    if not pick:
        return {"n": 0, "url": url, "query": name + (f", {year - 1}–{year + 1}" if year else ""), "total": len(offers)}
    prices = sorted(o["price"] for o in pick)
    med = statistics.median(prices)
    ex = sorted(pick, key=lambda o: abs(o["price"] - med))[:FRESH_EXAMPLES]
    return {"n": len(pick), "price": med, "min": prices[0], "max": prices[-1], "url": url,
            "query": name + (f", {span}" if span else ""),
            "examples": [{"title": f"{o['brand_name']} {o['model_name']} {o['year']}", "price": o["price"],
                          "mileage": o.get("mileage"), "mod": o.get("modification_name"),
                          "url": f"{FRESH_BASE}/cars/{o['slug']}/"} for o in sorted(ex, key=lambda o: o["price"])]}


# ---------------------------------------------------------------- «Мои лоты»
FAV_MAX_FILE = 40_000_000  # файл лота больше этого не скачиваем (бот может отправить до 50 МБ)
FAV_MAX_PHOTOS = 20      # сколько фото лота загружать в «Мои лоты» (Telegram: по 10 в альбоме)


def car_title(text):
    """«Lada Priora, 2011» из текста лота."""
    car = parse_car(text or "")
    if not car:
        return None
    brand, models, year = car
    models = [models] if isinstance(models, str) else [m for m in models if m]
    model = models[-1]
    if model in ("land", "grand", "range") and len(models) > 1:
        model = models[-2]
    return f"{brand.replace('_', ' ').title()} {model.replace('_', ' ').replace('-', ' ').title()}" + (f", {car[2]}" if car[2] else "")


def tg_via_scan(lid, v):
    """ТоргГрупп часто не пускает сбор (DDoS-Guard). Сканлот копирует её лоты вместе с графиком:
    ищем там по VIN и берём лот, у которого ссылка на площадку — этот самый лот ТоргГрупп."""
    vin = v.get("vin")
    if not vin:
        return None
    try:
        r = requests.get(SCAN_BASE + "/", params={"q": vin}, headers={"User-Agent": SCAN_UA}, timeout=60)
    except requests.RequestException:
        return None
    ids = list(dict.fromkeys(re.findall(r'/torgi/auto/[a-z0-9_-]+/[a-z0-9_-]+/(\d{1,9})/', r.text)))[:5] if r.ok else []
    for sid in ids:
        d = scan_fav_detail(f"scan-{sid}")
        if d and re.fullmatch(rf"https://bankrot\.torggroup\.org/TradeLot/View/0*{int(lid[3:])}/?", d.get("etp_url") or "") and d.get("schedule"):
            log(f"ТоргГрупп {lid}: график взят со Сканлота (scan-{sid})")
            return {**d, "source": "ТоргГрупп", "url": f"{TG_BASE}/TradeLot/View/{lid[3:]}", "requests": None}
    return None


def scan_cached(lid):
    """График из сохранённых на iMac карточек Сканлота: сам график по ходу торгов не меняется, а сайт или
    площадка могут не открываться. Статус и заявки в сохранённой карточке старые — их не берём."""
    try:
        cache = json.loads(SCAN_CACHE_FILE.read_text())
    except (OSError, ValueError):
        return None
    for sid, c in cache.items():
        lot = (c or {}).get("lot")
        if not lot or not lot.get("schedule"):
            continue
        if lid == f"scan-{sid}" or (lid.startswith("tg-") and re.fullmatch(
                rf"https://bankrot\.torggroup\.org/TradeLot/View/0*{int(lid[3:])}/?", lot.get("etp_url") or "")):
            log(f"«Мои лоты»: {lid} — график из сохранённой карточки Сканлота")
            return {**lot, "status": None, "requests": None, "photos": [lot["image"]] if lot.get("image") else []}
    return None


def nis_fav_detail(lid):
    """Лот НИС для «Моих лотов»: страница торгов → блок лота (график, статус, файлы с фото)."""
    trade, lot = lid[4:].split("-")
    page = _nis_trade_page(trade, 1)
    if page is None:
        return None
    blocks, n = _nis_blocks(page), 2
    pages = max([1] + [int(x) for x in re.findall(r"pagenum_send\((\d{1,3})\)", page)])
    while lot not in blocks and n <= min(pages, 30):
        more = _nis_trade_page(trade, n)
        if more is None:
            break
        blocks.update(_nis_blocks(more))
        n += 1
    b = blocks.get(lot)
    if not b:
        return None
    status = strip_html((re.search(r"<td class='label'>Статус торгов</td>\s*<td[^>]*>(.*?)</td>", b, re.S) or [None, ""])[1])
    region = strip_html((re.search(r"<td class='label'>Регион</td><td>(.*?)</td>", page, re.S) or [None, ""])[1])
    d = nis_detail({"trade": trade, "lot": lot, "code": "", "status": status}, b, region)
    if not d:                   # график уже убран (торги закончились) — нужен хотя бы статус
        return {"status": status}
    head = page[:page.find("id='table_lot_")]
    docs = nis_lot_docs(b, head, d["title"], len(blocks) == 1)
    d["files"] = [x for x in docs if not x["url"].lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
    d["photos"] = [x["url"] for x in docs if x["url"].lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
    num = re.search(r"Идентификационный номер\s*(\d+-[А-ЯA-Z]{2,6})", strip_html(head))
    d["trade"] = num.group(1) if num else trade
    return d


def scan_fav_detail(lid):
    """Лот Сканлота для «Моих лотов». Адрес с любой маркой/моделью сайт перенаправляет на настоящий."""
    path = f"/torgi/auto/car/lot/{lid[5:]}/"
    d = scan_detail({"id": lid[5:], "path": path, "title": ""})
    if d:
        d["photos"] = [d["image"]] if d.get("image") else []
        d["trade"] = d.get("code")
        return d
    try:                        # графика нет — торги, скорее всего, закончились: берём статус
        r = requests.get(SCAN_BASE + path, headers={"User-Agent": SCAN_UA}, timeout=60)
    except requests.RequestException:
        return None
    m = re.search(r'<div class="trade-status[^"]*">(.*?)</div></div>', r.text, re.S) if r.ok else None
    return {"status": strip_html(m.group(1))} if m else None


def _lot_plate(text):
    """Госномер из текста лота — для платного отчёта (такси, каршеринг, фото по номеру)."""
    try:
        import apipoint
        return apipoint.plate_from_text(text)
    except ImportError:
        return ""


def fav_fetch(lid, v, img_dir, market=True, files=False):
    """Всё по одному лоту: график, заявки, название, VIN, фото (если ещё не отправлены)."""
    d = None
    if lid.startswith("cdt-"):
        d = cdt_detail({"tradeId": lid[4:], "priceBegin": None})
    elif lid.startswith("mets-"):
        d = {"url": f"https://m-ets.ru/{lid[5:]}", "source": "МЭТС"}
        mets_start_price(d)
    elif lid.startswith("tg-"):
        try:
            d = tg_detail({"lot_id": lid[3:], "name": v.get("name", ""), "status": ""}, any_lot=True)
        except Exception as e:  # noqa: BLE001 — защита ТоргГрупп (DDoS-Guard) — дальше пробуем Сканлот
            log(f"ТоргГрупп {lid}: {type(e).__name__}")
            d = None
        if not d or not d.get("schedule"):
            d = tg_via_scan(lid, v) or scan_cached(lid) or d
    elif lid.startswith("apro-"):
        d = apro_detail({"lot_id": lid[5:], "name": v.get("name", ""), "status": ""}, any_lot=True)
    elif lid.startswith("profit-"):
        d = profit_detail({"lot_id": lid.rsplit("-", 1)[-1], "path": profit_path(lid), "name": v.get("name", "")}, any_lot=True)
    elif itender_url(lid):
        d = itender_detail({"site": lid.split("-")[0], "lot_id": lid.split("-")[1], "name": v.get("name", "")}, any_lot=True)
    elif lid.startswith("nis-"):
        d = nis_fav_detail(lid)
    elif lid.startswith("scan-"):
        try:
            d = scan_fav_detail(lid)
        except requests.RequestException:
            d = None
        d = d or scan_cached(lid)
    if d and not d.get("schedule") and lot_state(d.get("status")):
        return {"status": d["status"], "closed": lot_state(d["status"]), "requests": d.get("requests")}   # торги прошли
    if not d or not d.get("schedule"):
        return None
    text = (d.get("title") or "") + " " + (d.get("description") or "")
    vin, vin_year = parse_vin(text)
    if d.get("page_vin"):
        vin, vin_year = parse_vin(d["page_vin"])
    name = car_title(d.get("title") or "") or car_title(text)
    if name and vin_year and not re.search(r", \d{4}$", name):   # год не указан текстом — по VIN
        name += f", {vin_year}"
    out = {"schedule": [list(r[:4]) for r in d["schedule"]], "requests": d.get("requests"),
           "name": name, "vin": vin, "trade": d.get("trade"),
           "status": d.get("status"), "closed": lot_state(d.get("status")),
           "plate": _lot_plate(text), "vin_typo": "" if vin else vin_typo(text),
           "mileage": d.get("mileage") or parse_specs(text).get("mileage")}
    if files and not v.get("files_done"):    # файлы лота (большие PDF) — только бот: ТоргГрупп открывается с GitHub
        got = []
        for i, f in enumerate((d.get("files") or [])[:8]):
            buf = bytearray()
            try:
                with requests.get(f["url"], headers={"User-Agent": UA}, timeout=120, stream=True) as r:
                    if not r.ok or int(r.headers.get("content-length") or 0) > FAV_MAX_FILE:
                        continue
                    for chunk in r.iter_content(65536):
                        buf += chunk
                        if len(buf) > FAV_MAX_FILE:     # слишком большой файл — смотреть на площадке
                            buf = None
                            break
            except (requests.RequestException, ValueError):    # в т.ч. неверный content-length
                continue
            if buf and len(buf) > 1_000:
                img_dir.mkdir(parents=True, exist_ok=True)
                safe = f"{re.sub(r'[^A-Za-z0-9_-]', '_', lid)}_file{i}.bin"
                (img_dir / safe).write_bytes(bytes(buf))
                got.append({"file": safe, "name": f["name"][:100]})
        out["files"] = got
        out["files_total"] = len(d.get("files") or [])
    if market:            # долго (паузы между запросами), поэтому только на iMac, не в боте
        out["market"] = lot_market(d)
        car = parse_car(d.get("title") or "") or parse_car(text)
        if car:
            if not car[2]:
                car = (car[0], car[1], vin_year)
            try:
                out["fresh"] = fresh_market(car, parse_specs(text))
            except (requests.RequestException, ValueError) as e:
                log(f"FRESH: {type(e).__name__}")
    if v.get("photos_done"):
        return out
    names = []
    for url in (d.get("photos") or [])[:FAV_MAX_PHOTOS]:
        if not image_url_ok(url):
            continue
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=60, verify=tls_for(url))
        except requests.RequestException:
            continue
        if r.ok and r.headers.get("content-type", "").startswith("image") and 5_000 < len(r.content) < 9_000_000:
            img_dir.mkdir(parents=True, exist_ok=True)
            name = f"{re.sub(r'[^A-Za-z0-9_-]', '_', lid)}_{len(names):02d}.jpg"
            (img_dir / name).write_bytes(r.content)
            names.append(name)
    out["photos"] = names
    out["photos_total"] = len(d.get("photos") or [])   # сколько фото указано на площадке
    return out


def fav_vincheck(vin):
    """Проверка VIN без капчи (лизинг, прошлые торги, расшифровка) — torgi/vin_check.py рядом со скриптом."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import vin_check
    except ImportError:
        log("«Мои лоты»: vin_check.py не найден — проверка VIN пропущена")
        return None
    try:
        return vin_check.check(vin)
    except Exception as e:  # noqa: BLE001 — проверка VIN не должна ронять сбор
        log(f"«Мои лоты»: проверка VIN {vin} не удалась ({e})")
        return None


def fav_lots(favs_path, out_path):
    """График, заявки, название и фото по лотам из «Моих лотов» (ветка state: torgi_fav/favs.json).
    Нужно прежде всего для МЭТС: она не открывается с серверов GitHub. ЦДТ и ТоргГрупп бот
    может загрузить и сам. Фото скачиваются, пока бот не отметил лот как photos_done."""
    global TG_RETRY_PAUSE
    TG_RETRY_PAUSE = 5          # долгие повторы уже были в основном сборе
    favs = json.loads(Path(favs_path).read_text()).get("lots", {}) if Path(favs_path).exists() else {}
    out = {}
    img_dir = Path(out_path).parent / "img"
    shutil.rmtree(img_dir, ignore_errors=True)
    for lid, v in favs.items():
        # закрытый по статусу площадки, а график ещё идёт — перепроверяем: статус мог быть прочитан ошибочно
        recheck = lid.startswith("mets-") and v.get("closed_status") and not v.get("removed") and (v.get("end") or "") > time.strftime("%Y-%m-%dT%H:%M")
        if v.get("ended") and not recheck:
            continue
        try:
            d = fav_fetch(lid, v, img_dir)
        except Exception as e:  # noqa: BLE001
            log(f"«Мои лоты»: {lid} не загрузился ({e})")
            continue
        if d:
            out[lid] = d
        vin = (d or {}).get("vin") or v.get("vin")
        if vin:
            vc = fav_vincheck(vin)
            if vc:
                out.setdefault(lid, {})["vincheck"] = vc
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps({"created": time.strftime("%Y-%m-%dT%H:%M"), "lots": out}, ensure_ascii=False))
    log(f"«Мои лоты»: обновлено {len(out)} из {len(favs)}, фото: {sum(len(x.get('photos') or []) for x in out.values())}, "
        f"проверено по VIN: {sum(1 for x in out.values() if x.get('vincheck'))}")


# ---------------------------------------------------------------- очередь для GitHub
def write_queue(deals, qdir, limit=0, posted_file=None, cap=None, stats=None):
    """Режим iMac: Telegram из дома недоступен, поэтому посты (текст + фото) кладутся
    в папку очереди, iMac отправляет её в ветку inbox, а GitHub Actions публикует.
    В очередь попадают только ещё не опубликованные лоты (по TORGI_POSTED_FILE)."""
    posted_file = posted_file or POSTED_FILE
    cap = cap or caption
    posted = json.loads(posted_file.read_text()) if posted_file.exists() else {}
    todo = [d for d in deals if d["id"] not in posted]
    if limit:
        todo = todo[:limit]
    img_dir = qdir / "img"
    img_dir.mkdir(parents=True, exist_ok=True)
    for f in img_dir.iterdir():
        f.unlink()
    items = []
    for d in todo:
        img = None
        if d.get("image") and image_url_ok(d["image"]):
            for attempt in range(3):      # картинка иногда «зависает», а со второго раза отдаётся сразу
                try:
                    r = requests.get(d["image"], headers={"User-Agent": UA}, timeout=20, verify=tls_for(d["image"]))
                    if r.ok and image_url_ok(r.url) and r.headers.get("content-type", "").startswith("image") and len(r.content) < 5_000_000:
                        img = f"img/{re.sub(r'[^A-Za-z0-9_-]', '_', d['id'])}.jpg"
                        (qdir / img).write_bytes(r.content)
                    break
                except requests.RequestException as e:
                    if attempt == 2:
                        log(f"фото не скачалось ({d['id']}): {type(e).__name__}")
                    time.sleep(2)
        items.append({"id": d["id"], "url": d["url"], "caption": cap(d), "image": img,
                      "photo_docs": d.get("photo_docs", []), "also_ids": d.get("also_ids", [])})
    (qdir / "queue.json").write_text(json.dumps(
        {"created": time.strftime("%Y-%m-%d %H:%M"), "stats": stats or {}, "items": items}, ensure_ascii=False, indent=1))
    log(f"Очередь для GitHub: {len(items)} постов (фото: {sum(1 for i in items if i['image'] or i['photo_docs'])}) → {qdir}")


# ---------------------------------------------------------------- main
SOURCE_STATUS = {}    # площадка → {"ok", "count", "kind", "status"} — для проверки здоровья (status.json)


def with_retries(name, fn):
    """Площадка недоступна (нет сети, VPN с зарубежным IP) — ждём и пробуем ещё,
    потом пропускаем её, не роняя весь запуск. Итог записывается в SOURCE_STATUS."""
    err, kind, code, kinds = "", "other", None, []
    for attempt in range(1, NET_RETRIES + 1):
        try:
            res = fn()
            # ошибка сертификата важна, даже если следующая попытка прошла (возможна подмена соединения)
            SOURCE_STATUS[name] = {"ok": True, "count": len(res or []), "kind": "tls" if "tls" in kinds else None}
            return res
        except requests.RequestException as e:
            err = str(e)[:150]
            code = getattr(getattr(e, "response", None), "status_code", None)
            kind = ("antibot" if isinstance(e, AntiBot) else
                    "tls" if isinstance(e, requests.exceptions.SSLError) else
                    "timeout" if isinstance(e, requests.Timeout) else
                    "http" if code else
                    "connection" if isinstance(e, requests.ConnectionError) else "other")
            kinds.append(kind)
            log(f"{name}: нет связи (попытка {attempt}/{NET_RETRIES}): {err}")
            if attempt < NET_RETRIES:
                time.sleep(NET_RETRY_PAUSE_MIN * 60)
    log(f"{name}: площадка недоступна — пропускаю")
    SOURCE_STATUS[name] = {"ok": False, "count": 0, "kind": "tls" if "tls" in kinds else kind, "status": code}
    return None


def write_status(path):
    """Итоги сбора для проверки здоровья на GitHub: какие площадки ответили и сколько лотов."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"created": time.strftime("%Y-%m-%dT%H:%M"), "sources": SOURCE_STATUS}, ensure_ascii=False))



def main():
    fav = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--fav-lots=")), None)
    if fav:
        fav_lots(*fav.split(","))
        return
    if "--log" in sys.argv:  # для launchd: лог пишет сам скрипт (launchd не может писать в ~/Downloads)
        f = open(DATA / "torgi.log", "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stderr = f
        log("==== запуск по расписанию ====")
    post = "--post" in sys.argv
    limit = int(next((a.split("=")[1] for a in sys.argv if a.startswith("--limit=")), 0))  # 0 = без лимита
    global _market_cache
    # кэш цен Drom: каждая страница хранится MARKET_CACHE_HOURS часов, потом запрашивается заново
    if MARKET_CACHE_FILE.exists():
        try:
            raw = json.loads(MARKET_CACHE_FILE.read_text())
        except ValueError:
            raw = {}
        _market_cache = {k: v for k, v in raw.items()
                         if isinstance(v, dict) and time.time() - v.get("t", 0) < MARKET_CACHE_HOURS * 3600}

    if "--cached" in sys.argv:  # публикация из ранее собранного списка, без сбора
        deals = json.loads(DEALS_FILE.read_text())
        for d in deals:
            d["km"] = region_km(d)
        deals = [d for d in deals if d["km"] is not None and d["km"] <= MAX_KM]
        deals = [d for d in deals if not re.search(r"\bдол[ьяиеюей]\b|\d/\d\s*дол", (d["title"] + " " + d.get("description", "")).lower())]
    else:
        lots = []
        only_nis = "--source=nis" in sys.argv      # отдельный канал «ТОРГИ НИС»
        only_scan = "--source=scan" in sys.argv    # отдельный канал «Торги Сканлот»
        if only_nis:
            lots = nis_cards(with_retries("НИС", nis_list) or [])
        if only_scan:
            lots = scan_cards(with_retries("Сканлот", scan_list) or [])
            only_nis = True                         # остальные площадки в этот канал не собираем
        if USE_CDT and not only_nis:
            items = with_retries("ЦДТ", cdt_list)
            if items:
                with ThreadPoolExecutor(6) as ex:
                    full = [x for x in ex.map(cdt_detail, items) if x]
                if len(full) < len(items) / 2:     # список есть, а карточки не читаются — площадка сменила страницы
                    SOURCE_STATUS["ЦДТ"] = {"ok": False, "count": len(full), "kind": "parse"}
                lots += full
        if USE_METS and not only_nis:
            lots += with_retries("МЭТС", mets_list) or []
        if USE_TG and not only_nis:
            rows = with_retries("ТоргГрупп", tg_list) or []
            with ThreadPoolExecutor(4) as ex:
                tg = [x for x in ex.map(tg_detail, rows) if x]
            log(f"ТоргГрупп: легковых с графиком снижения: {len(tg)}")
            lots += tg
        if USE_PROFIT and not only_nis:
            rows = with_retries("Профит", profit_list) or []
            with ThreadPoolExecutor(4) as ex:
                pf = [x for x in ex.map(profit_detail, rows) if x]
            log(f"Профит: легковых с графиком снижения: {len(pf)}")
            lots += pf
        if USE_APRO and not only_nis:
            rows = with_retries("АукционПРО", apro_list) or []
            with ThreadPoolExecutor(2) as ex:
                ap = [x for x in ex.map(apro_detail, rows) if x]
            log(f"АукционПРО: легковых с графиком снижения: {len(ap)}")
            lots += ap
        if USE_ITENDER and not only_nis:
            for site, (src, _) in ITENDER.items():
                rows = with_retries(src, lambda site=site: itender_list(site)) or []
                with ThreadPoolExecutor(2) as ex:
                    it = [x for x in ex.map(itender_detail, rows) if x]
                log(f"{src}: легковых с графиком снижения: {len(it)}")
                lots += it
        # один лот — одна запись (списки площадок постраничные и могут повторять лоты)
        uniq = {}
        for lot in lots:
            uniq.setdefault(lot["id"], lot)
        if len(uniq) != len(lots):
            log(f"Убраны повторы лотов: {len(lots) - len(uniq)}")
        lots = list(uniq.values())
        # только живые торги: статус площадки «завершены / продано / отменены / не состоялись» или график
        # уже кончился — не публикуем, и в active.json их нет (уже вышедшие посты очистка пометит #завершено)
        over = [lot for lot in lots if lot_state(lot.get("status")) == "closed" or lot_over(lot)]
        if over:
            log(f"Торги уже прошли (статус площадки или конец графика): {len(over)} — не публикуются; "
                f"{collections.Counter(lot['source'] for lot in over)}")
        over_ids = {lot["id"] for lot in over}
        lots = [lot for lot in lots if lot["id"] not in over_ids]
        # снимок собранного — для «дорогих лотов» (lux.py), чтобы не опрашивать площадки второй раз
        if not only_scan:
            (DATA / f"last_lots_{'nis' if only_nis else 'main'}.json").write_text(json.dumps(lots, ensure_ascii=False))
        # расстояние до региона
        for lot in lots:
            lot["km"] = region_km(lot)
        far = sum(1 for lot in lots if lot["km"] is None or lot["km"] > MAX_KM)
        log(f"Дальше {MAX_KM} км от Воронежа или регион не распознан: {far} из {len(lots)}")
        active_path = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--active=")), None)
        if active_path:
            write_active(lots, Path(active_path))
            write_status(Path(active_path).parent / "status.json")
        paused = [lot for lot in lots if lot_state(lot.get("status")) == "paused"]
        if paused:     # приём заявок остановлен (рассматривают заявку) — пост сейчас не нужен, но лот не снят
            log(f"Приём заявок остановлен (обработка заявок / приостановлены): {len(paused)} — не публикуются")
            lots = [lot for lot in lots if lot_state(lot.get("status")) != "paused"]
        lots = [lot for lot in lots if lot["km"] is not None and lot["km"] <= MAX_KM]
        if not lots:
            log("Ни одна площадка не ответила — сбор пропущен. Проверьте интернет/VPN "
                "(площадки торгов не открываются с зарубежных IP).")
        log(f"Всего лотов с графиком снижения: {len(lots)}")

        cars = []
        for lot in lots:
            text = lot["title"] + " " + lot.get("description", "")
            lot["vin"], vin_year = parse_vin(text)
            lot["specs"] = parse_specs(text)
            car = parse_car(text)
            if car:
                if car[2] is None and vin_year:   # год не указан текстом — берём из VIN
                    car = (car[0], car[1], vin_year)
                cars.append((lot, car))
        log(f"Распознаны марка/модель: {len(cars)}")

        # рынок проверяем только у тех, кто пройдёт фильтры по году и состоянию (меньше запросов к Drom)
        cars = [(lot, car) for lot, car in cars
                if (not car[2] or car[2] >= min_year(lot)) and not bad_reason(lot)]
        log(f"Подходят по году и состоянию, проверяем рынок: {len(cars)}")
        deals, checked = [], 0
        market_deadline = time.time() + SCAN_MARKET_MINUTES * 60 if "--source=scan" in sys.argv else None
        if market_deadline:      # на всех времени может не хватить — горящие проверяем первыми
            cars.sort(key=lambda x: not is_hot(x[0]))
        for lot, car in cars:
            if market_deadline and time.time() > market_deadline:
                log(f"ScanLot: время на сверку цен вышло — проверено {checked} из {len(cars)}, остальные в следующий раз")
                break
            mk = market_price(car, lot["specs"])
            checked += 1
            if checked % 50 == 0:
                log(f"  рынок проверен для {checked}/{len(cars)}")
                MARKET_CACHE_FILE.write_text(json.dumps(_market_cache, ensure_ascii=False))
            if not mk or not lot.get("min_price"):
                continue
            # кандидаты и для «ТОРГИ» (цена выкупа), и для «Крайних предложений» (минимальная) — разберём ниже
            if lot["min_price"] < mk["price"] * max(BUY_MAX_RATIO, NIS_MAX_RATIO if lot["source"] in SOFT_SOURCES else MAX_RATIO):
                brand, models, year = car
                model = models if isinstance(models, str) else models[-1]
                lot["car_name"] = f"{brand.replace('_', ' ').title()} {model.replace('_', ' ').title()}" + (f", {year}" if year else "")
                lot["market"] = mk
                lot["year"] = year
                lot["car_name"] = lot["car_name"].split(" ")[0] + " " + mk["url"].split("/")[4].replace("_", " ").title() + (f", {year}" if year else "")
                deals.append(lot)
        MARKET_CACHE_FILE.write_text(json.dumps(_market_cache, ensure_ascii=False))

        for d in deals:
            if d["source"] == "МЭТС":
                mets_start_price(d)
        # слишком дешёвые относительно рынка (<5%) — почти всегда доля/битый/ошибка распознавания
        # У НИС публичное предложение часто опускается до 5% от старта: если торги начинались с цены
        # целой машины (≥30% рынка), глубокий минимум — не ошибка, а настоящее снижение.
        deals = [d for d in deals if d["min_price"] >= d["market"]["price"] * MIN_RATIO
                 or (d["source"] in SOFT_SOURCES and (d.get("start_price") or 0) >= d["market"]["price"] * 0.3)]
        # доли в праве собственности — не целый автомобиль
        deals = [d for d in deals if not re.search(r"\bдол[ьяиеюей]\b|\d/\d\s*дол", (d["title"] + " " + d.get("description", "")).lower())]
        deals.sort(key=lambda d: ("#Воронеж" not in tags(d), "#Черноземье" not in tags(d),
                                  d["min_price"] / d["market"]["price"]))
        DEALS_FILE.write_text(json.dumps(deals, ensure_ascii=False, indent=1))
        log(f"Кандидатов (мин. цена заметно ниже рынка): {len(deals)} → {DEALS_FILE}")
        for d in deals:
            print(f"- {d['car_name']:35} мин {money(d['min_price']):>12}  рынок {money(d['market']['price']):>12}  "
                  f"-{round((1 - d['min_price'] / d['market']['price']) * 100)}%  {d['url']}")

    # отсев по году выпуска
    for d in deals:
        if "year" not in d:  # старые сохранённые записи: год есть в названии
            m = re.search(r", (\d{4})$", d.get("car_name", ""))
            d["year"] = int(m.group(1)) if m else None
    old = [d for d in deals if d["year"] and d["year"] < min_year(d)]
    deals = [d for d in deals if not d["year"] or d["year"] >= min_year(d)]
    log(f"Отсеяно по году (< {MIN_YEAR}): {len(old)}, осталось {len(deals)} "
        f"(из них без года: {sum(1 for d in deals if not d['year'])})")

    # отсев битых/проблемных
    clean = []
    for d in deals:
        why = bad_reason(d)
        if why:
            log(f"  отсеян (битый/проблемный: «{why}»): {d['car_name']} {d['url']}")
        else:
            clean.append(d)
    log(f"После отсева битых/проблемных: {len(clean)} из {len(deals)}")
    deals = clean
    (DATA / "torgi_clean.json").write_text(json.dumps(deals, ensure_ascii=False, indent=1))

    queue_dir = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--queue=")), None)
    if queue_dir:
        all_deals = deals          # горящие ищем среди всех: перепроверка ниже касается только очереди своего канала
        # «ТОРГИ» — по цене выкупа (3-я с конца ступень), «Крайние предложения» — как раньше, по минимальной
        main = [d for d in deals if buy_ok(d)]
        log(f"«ТОРГИ»: цена выкупа (3-я с конца) ниже рынка на 40%+ (НИС — 30%+) — {len(main)} из {len(deals)}")
        if "--source=scan" in sys.argv:
            done = json.loads(POSTED_FILE.read_text()) if POSTED_FILE.exists() else {}
            main = [d for d in scan_recheck(main, done, (limit or MAIN_DAILY_LIMIT) * 2) if buy_ok(d)]
            deals = main           # дальше для Сканлота горящие всё равно берутся из all_deals
        write_queue(main, Path(queue_dir), limit or MAIN_DAILY_LIMIT)
        hot_dir = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--queue-hot=")), None)
        if hot_dir:
            deals = [d for d in deals if min_ok(d)]     # «Крайние предложения» — по-старому, по минимальной цене
            for d in deals:   # график МЭТС есть только в карточке лота
                if d["source"] == "МЭТС" and not d.get("schedule"):
                    mets_start_price(d)
            hp = os.environ.get("TORGI_HOT_POSTED_FILE")
            hp = Path(hp) if hp else DATA / "torgi_hot_posted.json"
            # в «Крайние предложения» — по правилам этого канала (мягкий порог НИС и Сканлота не действует)
            def fits(d):
                return (is_hot(d) and d["min_price"] < d["market"]["price"] * MAX_RATIO
                        and (not d.get("year") or d["year"] >= MIN_YEAR))
            if "--source=nis" in sys.argv:
                deals = [d for d in deals if fits(d)]
            if "--source=scan" in sys.argv:
                # каждый лот перед публикацией открываем заново: график в кэше до 3 дней старый
                done_hot = json.loads(hp.read_text()) if hp.exists() else {}
                fresh = [d for d in all_deals if fits(d) and d["id"] not in done_hot]
                deals = [d for d in scan_recheck(fresh, done_hot, len(fresh)) if fits(d)]
            hot = sorted((d for d in deals if is_hot(d)), key=lambda d: hot_info(d)["end"])
            # «последний шанс» — отдельные посты с ключом <id>#last, идут первыми
            # also_ids: при публикации «последнего шанса» лот отмечается и как обычный горящий,
            # чтобы в тот же или следующий день не вышел второй пост о том же лоте
            last = [dict(d, id=d["id"] + "#last", last_call=True, also_ids=[d["id"]]) for d in hot if is_last_call(d)]
            log(f"Из них «последний шанс» (≤ {LAST_CALL_DAYS} дн., заявок нет): {len(last)}")
            last_base = {d["id"] for d in hot if is_last_call(d)}
            hot = last + [d for d in hot if d["id"] not in last_base]
            log(f"Горящих лотов (до конца {HOT_MIN_DAYS}–{HOT_MAX_DAYS} дн., цена ≤ {HOT_MAX_PRICE_RATIO}× мин.): {len(hot)}")
            # статистика отбора — видна в inbox/torgi_hot/queue.json на GitHub (без доступа к iMac)
            infos = [(d, hot_info(d)) for d in deals]
            with_s = [(d, h) for d, h in infos if h and h["current_price"] is not None]
            in_days = [(d, h) for d, h in with_s if HOT_MIN_DAYS <= h["days_left"] <= HOT_MAX_DAYS]
            price_ok = [(d, h) for d, h in in_days if h["current_price"] <= h["min_price"] * HOT_MAX_PRICE_RATIO]
            posted_hot = json.loads(hp.read_text()) if hp.exists() else {}
            stats = {"выгодных_лотов": len(deals), "с_графиком": len(with_s),
                     f"до_конца_{HOT_MIN_DAYS}_{HOT_MAX_DAYS}_дн": len(in_days),
                     f"цена_не_выше_{HOT_MAX_PRICE_RATIO}_мин": len(price_ok),
                     "уже_были_в_канале": sum(1 for d, _ in price_ok if d["id"] in posted_hot),
                     "по_площадкам": dict(collections.Counter(d["source"] for d, _ in price_ok))}
            log(f"Горящие — статистика: {stats}")
            write_queue(hot, Path(hot_dir), 0, hp, hot_caption, stats=stats)
        return

    if post:
        if not TG_TOKEN:
            sys.exit("TORGI_BOT_TOKEN не задан в .env")
        posted = json.loads(POSTED_FILE.read_text()) if POSTED_FILE.exists() else {}
        if isinstance(posted, list):  # старый формат — просто список id
            posted = {k: None for k in posted}
        todo = [d for d in deals if d["id"] not in posted and buy_ok(d)]
        if limit:
            todo = todo[:limit]
        log(f"К публикации: {len(todo)} (пачками по {BATCH_SIZE}, пауза {BATCH_PAUSE_MIN} мин)")
        n = fails = 0
        for i, d in enumerate(todo):
            if i and i % BATCH_SIZE == 0:
                log(f"Пачка опубликована ({n}), пауза {BATCH_PAUSE_MIN} мин")
                time.sleep(BATCH_PAUSE_MIN * 60)
            msg_id = tg_send(d)
            if msg_id is None:
                fails += 1
                if fails >= 3:
                    log("Telegram не отвечает — публикация остановлена, остальное уйдёт при следующем запуске")
                    break
            if msg_id:
                posted[d["id"]] = msg_id
                n += 1
                POSTED_FILE.write_text(json.dumps(posted, ensure_ascii=False, indent=0))
            time.sleep(POST_PAUSE_SEC)
        log(f"Опубликовано в {TG_CHAT}: {n}")

if __name__ == "__main__":
    main()
