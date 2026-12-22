"""Публикация очереди банкротных торгов в Telegram (запускается в GitHub Actions).

Очередь готовит домашний iMac (torgi/torgi_monitor.py --queue=...) и кладёт в
ветку inbox: inbox/torgi/queue.json + inbox/torgi/img/*.jpg. Здесь публикуем
то, чего ещё нет в posted.json (ветка state: torgi/posted.json), пачками.

    python torgi/post_queue.py <папка очереди> <posted.json>
    python torgi/post_queue.py --cleanup <active.json> <posted.json>   # убрать неактуальные
Переменные: TORGI_BOT_TOKEN, TORGI_CHAT_ID (по умолчанию -1004451259528 — закрытый канал «ТОРГИ»).
"""
import colorsys
import io
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import requests

BATCH_SIZE = 20        # постов в пачке
BATCH_PAUSE_MIN = 15   # пауза между пачками, мин
POST_PAUSE_SEC = 4     # пауза между постами, сек

TOKEN = os.environ.get("TORGI_BOT_TOKEN", "")
CHAT = os.environ.get("TORGI_CHAT_ID") or "-1004451259528"
API = f"https://api.telegram.org/bot{TOKEN}"


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------- фото из вложений лота (PDF, ZIP)
ALBUM_MAX = 6            # в начале файла — сама машина; документы, если они есть, лежат в конце
PHOTO_MAX_SIDE = 1280
DOC_MAX_BYTES = 40_000_000
PHOTO_HOSTS = ("nistp.ru",)
NOT_CAR_FILE = re.compile(r"птс|стс|паспорт|документ|свидетельств|договор|pts|sts", re.I)
ARCHIVE_IMAGE = re.compile(r"\.(jpe?g|png|webp)$", re.I)
ARCHIVE_MAX_ENTRIES = 200       # записей в архиве смотрим не больше
ARCHIVE_MAX_IMAGE_BYTES = 15_000_000


def looks_like_document(page, clip, pymupdf):
    """Сфотографированный СТС/ПТС или серая копия: большая часть публикуемого кадра — светлая
    розовато-бежевая или белая бумага. Лишний отсев (пятно на кузове, снег) не страшен,
    а данные владельца публиковать нельзя."""
    z = 120 / max(clip.width, clip.height)
    s = page.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=clip, alpha=False, colorspace=pymupdf.csRGB).samples
    pixels = [s[i:i + 3] for i in range(0, len(s), 3)]
    tinted = white = 0
    for r, g, b in pixels:
        h, sat, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        tinted += v > 0.6 and 0.04 < sat < 0.45 and (h < 0.12 or h > 0.85)
        white += v > 0.7 and sat <= 0.08
    n = max(1, len(pixels))
    return tinted / n >= 0.45 or white / n >= 0.65


def page_jpeg(page, pymupdf):
    """Страница → JPEG, обрезанный по снимку (без белых полей). None, если это текст, а не фото."""
    infos = page.get_image_info()
    if not infos or len(page.get_text().strip()) > 200:
        return None
    clip = pymupdf.Rect()
    for x in infos:
        clip |= pymupdf.Rect(x["bbox"])
    clip &= page.rect
    if clip.is_empty or looks_like_document(page, clip, pymupdf):
        return None
    z = min(PHOTO_MAX_SIDE / max(clip.width, clip.height), 4)
    return page.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=clip, alpha=False,
                           colorspace=pymupdf.csRGB).tobytes("jpeg", jpg_quality=82)


def archive_images(data):
    """Картинки из ZIP (кроме файлов с документами) по одной, по мере надобности. Размер в заголовке
    архива может быть ложным, поэтому читаем не больше лимита и слишком большие пропускаем."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist()[:ARCHIVE_MAX_ENTRIES]:
            name = info.filename
            if not info.flag_bits & 0x800:      # имена в архивах с Windows — в cp866
                name = name.encode("cp437", "replace").decode("cp866", "replace")
            if not ARCHIVE_IMAGE.search(name) or NOT_CAR_FILE.search(name):
                continue
            with z.open(info) as f:
                body = f.read(ARCHIVE_MAX_IMAGE_BYTES + 1)
            if len(body) <= ARCHIVE_MAX_IMAGE_BYTES:
                yield name, body


def download(url):
    """Содержимое файла или None, если ответ с ошибкой или файл больше DOC_MAX_BYTES."""
    # без перенаправлений: файл должен лежать на самой площадке (адрес проверен в doc_photos)
    with requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=120, stream=True, allow_redirects=False) as r:
        if r.status_code != 200:
            log(f"фото: {url} — ответ {r.status_code}")
            return None
        body = bytearray()
        for chunk in r.iter_content(1 << 16):
            body += chunk
            if len(body) > DOC_MAX_BYTES:
                log(f"фото: {url} — файл больше {DOC_MAX_BYTES} байт")
                return None
    return bytes(body)


def doc_photos(url, limit, pymupdf):
    """JPEG-снимки одного вложения. Сбой файла не мешает опубликовать пост."""
    u = urlparse(url)
    if u.scheme != "https" or u.hostname not in PHOTO_HOSTS:
        log(f"фото: чужой адрес пропущен: {url}")
        return []
    data = download(url)
    if data is None:
        return []
    ext = u.path.rsplit(".", 1)[-1].lower()
    if ext == "zip":
        docs = (pymupdf.open(stream=b, filetype=n.rsplit(".", 1)[-1].lower()) for n, b in archive_images(data))
    else:
        docs = [pymupdf.open(stream=data, filetype=ext)]
    out = []
    for doc in docs:
        if len(out) >= limit:
            break
        # в PDF документы лежат в конце, поэтому страницы дальше первых ALBUM_MAX не смотрим
        for i in range(min(doc.page_count, ALBUM_MAX)):
            if len(out) < limit:
                jpg = page_jpeg(doc[i], pymupdf)
                if jpg:
                    out.append(jpg)
    return out


def lot_photos(item):
    """Снимки лота из вложений (photo_docs в очереди)."""
    if not item.get("photo_docs"):
        return []
    try:
        import pymupdf
    except ImportError:
        log("фото: нет библиотеки pymupdf — пост уйдёт без фото из файлов")
        return []
    photos = []
    for d in item["photo_docs"]:
        if len(photos) >= ALBUM_MAX:
            break
        try:
            photos += doc_photos(d["url"], ALBUM_MAX - len(photos), pymupdf)
        except Exception as e:  # noqa: BLE001 — битый файл на площадке не должен останавливать публикацию
            log(f"фото: {d.get('name')} не разобран: {type(e).__name__}: {str(e)[:150]}")
    log(f"фото {item['id']}: {len(photos)} из {len(item['photo_docs'])} файл(ов)")
    return photos


def send_album(item, photos):
    """Несколько снимков одним постом; подпись на первом. Возвращает ответ Telegram."""
    media = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(photos))]
    media[0]["caption"] = item["caption"]
    return requests.post(f"{API}/sendMediaGroup", data={"chat_id": CHAT, "media": json.dumps(media, ensure_ascii=False)},
                         files={f"p{i}": (f"p{i}.jpg", b) for i, b in enumerate(photos)}, timeout=180)


def send(item, qdir):
    """Публикует пост. Возвращает {"id", "photo", "album"} или None."""
    photos = lot_photos(item)
    for attempt in range(3):
        try:
            if len(photos) > 1:
                r = send_album(item, photos)
                if r.ok:
                    ids = [m["message_id"] for m in r.json()["result"]]
                    return {"id": ids[0], "photo": True, "album": ids[1:]}
                log(f"sendMediaGroup {item['id']}: {r.status_code} {r.text[:200]}")
                if r.status_code == 429:
                    time.sleep(int(r.json().get("parameters", {}).get("retry_after", 30)) + 1)
                    continue
            elif photos:
                r = requests.post(f"{API}/sendPhoto", data={"chat_id": CHAT, "caption": item["caption"]},
                                  files={"photo": ("lot.jpg", photos[0])}, timeout=60)
                if r.ok:
                    return {"id": r.json()["result"]["message_id"], "photo": True}
                log(f"sendPhoto {item['id']}: {r.status_code} {r.text[:200]}")
                if r.status_code == 429:
                    time.sleep(int(r.json().get("parameters", {}).get("retry_after", 30)) + 1)
                    continue
            img = item.get("image") or ""
            if re.fullmatch(r"img/[A-Za-z0-9_-]+\.jpg", img) and (qdir / img).is_file():
                with open(qdir / img, "rb") as f:
                    r = requests.post(f"{API}/sendPhoto", data={"chat_id": CHAT, "caption": item["caption"]},
                                      files={"photo": ("lot.jpg", f)}, timeout=60)
                if r.ok:
                    return {"id": r.json()["result"]["message_id"], "photo": True}
                log(f"sendPhoto {item['id']}: {r.status_code} {r.text[:200]}")
            r = requests.post(f"{API}/sendMessage", data={"chat_id": CHAT, "text": item["caption"],
                                                         "disable_web_page_preview": "true"}, timeout=60)
            if r.ok:
                return {"id": r.json()["result"]["message_id"], "photo": False}
            log(f"sendMessage {item['id']}: {r.status_code} {r.text[:200]}")
            if r.status_code == 429:
                time.sleep(int(r.json().get("parameters", {}).get("retry_after", 30)) + 1)
                continue
            return None
        except requests.RequestException as e:
            log(f"сеть ({attempt + 1}/3): {str(e).replace(TOKEN, '<token>')[:200]}")
            time.sleep(30)
    return None


def save_state(posted_file):
    """Сохранить posted.json в ветку state сразу (после каждой пачки), чтобы отмена или
    сбой запуска не приводили к повторной публикации. Включается TORGI_STATE_PUSH=1."""
    if os.environ.get("TORGI_STATE_PUSH") != "1":
        return
    repo = posted_file.parent.parent
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    g("config", "user.name", "monitor-bot")
    g("config", "user.email", "monitor-bot@users.noreply.github.com")
    g("add", str(posted_file.relative_to(repo)))
    cap = posted_file.with_name("captions.json")
    if cap.exists():
        g("add", str(cap.relative_to(repo)))
    if g("diff", "--cached", "--quiet").returncode == 0:
        return
    g("commit", "-q", "-m", f"state({posted_file.parent.name}): posted")
    for _ in range(5):
        if g("push", "-q", "origin", "HEAD:state").returncode == 0:
            return
        g("pull", "-q", "--rebase", "origin", "state")
    log("не удалось сохранить posted.json в state (сохранится в конце)")


NAV_TEXT = """🧭 НАВИГАЦИЯ ПО КАНАЛУ — нажмите на хэштег, Telegram покажет все такие посты

📍 Регион
#Воронеж · #Черноземье · #Москва · #МосковскаяОбласть

💰 Цена выкупа (3-я цена с конца графика)
#до100тыс · #до300тыс · #до500тыс · #до1млн · #от1млн

🔥 Выгода
#суперцена — ниже рынка на 80% и больше

🏛 Площадка
#ЦДТ · #МЭТС · #ТоргГрупп · #Профит · #НИС · #АрбБитЛот · #ЮжнаяЭТП · #АукционПРО · #Сканлот

⛔ #завершено — торги прошли или лот снят

Все лоты — публичное предложение (цена снижается по графику). Рынок — медиана похожих объявлений Дрома.
Горящие лоты — в канале «Крайние предложения торги», дорогие авто — в канале «дорогие лоты»."""


def navigation(state_file):
    """Закреплённое сообщение с навигацией по хэштегам: создаётся один раз, дальше только правится текст."""
    st = json.loads(state_file.read_text()) if state_file.exists() else {}
    mid = st.get("message_id")
    if mid and st.get("text") == NAV_TEXT:
        log("навигация уже актуальна")
        return
    if mid:
        r = requests.post(f"{API}/editMessageText", data={"chat_id": CHAT, "message_id": mid, "text": NAV_TEXT}, timeout=30).json()
        if not r.get("ok") and "not modified" not in r.get("description", ""):
            log(f"навигация не обновилась ({r.get('description')}) — отправлю заново")
            mid = None
    if not mid:
        r = requests.post(f"{API}/sendMessage", data={"chat_id": CHAT, "text": NAV_TEXT, "disable_notification": "true"}, timeout=30).json()
        if not r.get("ok"):
            log(f"навигация не отправлена: {r.get('description')}")
            return
        mid = r["result"]["message_id"]
        pin = requests.post(f"{API}/pinChatMessage", data={"chat_id": CHAT, "message_id": mid, "disable_notification": "true"}, timeout=30).json()
        log("навигация закреплена" if pin.get("ok") else f"закрепить не удалось ({pin.get('description')}) — закрепите вручную")
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"message_id": mid, "text": NAV_TEXT}, ensure_ascii=False))
    log(f"навигация: сообщение {mid}")


SOURCES = {"cdt": "ЦДТ", "mets": "МЭТС", "tg": "ТоргГрупп", "nis": "НИС", "scan": "Сканлот", "profit": "Профит",
           "arb": "АрбБитЛот", "ug": "Южная ЭТП", "apro": "АукционПРО"}
CLEANUP_MAX = 400   # не больше стольких постов за один запуск (остальное — в следующий)


def cleanup(active_file, posted_file):
    """Убрать неактуальные посты: торги закончились, лот снят с площадки, регион дальше
    max_km. Telegram даёт ботам удалять только посты моложе 48 часов — более старые
    заменяются короткой пометкой без хэштегов (пропадают из поиска по хэштегам)."""
    from datetime import datetime
    if not active_file.exists():
        log("нет списка живых лотов — очистку пропускаю")
        return
    act = json.loads(active_file.read_text())
    lots, ok_src, max_km = act.get("lots") or {}, set(act.get("sources_ok", [])), int(act.get("max_km", 1000))
    unknown = set(act.get("unknown") or [])     # лот есть на площадке, но карточку не разобрали — не «снят»
    # защита: список должен быть свежим и непустым, иначе ничего не удаляем
    age_h = (datetime.now() - datetime.fromisoformat(act.get("created", "2000-01-01T00:00"))).total_seconds() / 3600
    if age_h > 36 or not ok_src or len(lots) < 100:
        log(f"список живых лотов неполный или старый ({age_h:.0f} ч, лотов {len(lots)}) — очистку пропускаю")
        return
    posted = json.loads(posted_file.read_text()) if posted_file.exists() else {}
    done_file = posted_file.with_name("cleaned.json")
    done = json.loads(done_file.read_text()) if done_file.exists() else {}
    now = datetime.now()
    todo = {}
    for lid, mid in posted.items():
        if not isinstance(mid, int) or str(mid) in done:
            continue
        base = lid.split("#")[0]
        info = lots.get(base)
        src = SOURCES.get(base.split("-")[0])
        if info is None:
            why = "лот снят с торгов" if src in ok_src and base not in unknown else None
        elif info.get("km") is not None and info["km"] > max_km:   # регион не распознан — не трогаем
            why = f"регион вне зоны (дальше {max_km} км от Воронежа или исключён)"
        elif info.get("end") and datetime.fromisoformat(info["end"]) < now:
            why = "приём заявок закончился"
        else:
            why = None
        if why:
            todo[mid] = why
    log(f"неактуальных постов: {len(todo)}" + (f", за этот запуск — первые {CLEANUP_MAX}" if len(todo) > CLEANUP_MAX else ""))
    todo = dict(sorted(todo.items())[:CLEANUP_MAX])
    captions = json.loads(posted_file.with_name("captions.json").read_text()) if posted_file.with_name("captions.json").exists() else {}
    n_del = n_stub = 0
    for mid, why in todo.items():
        far = why.startswith("регион")
        if far:   # дальний регион — удалить (бот может только посты моложе 48 ч)
            r = requests.post(f"{API}/deleteMessage", data={"chat_id": CHAT, "message_id": mid}, timeout=30).json()
            if r.get("ok"):
                for extra in (captions.get(str(mid)) or {}).get("album") or []:   # остальные снимки альбома
                    requests.post(f"{API}/deleteMessage", data={"chat_id": CHAT, "message_id": extra}, timeout=30)
                done[str(mid)] = "deleted"; n_del += 1
                time.sleep(1.1)
                continue
        # торги прошли / лот снят (или старый дальний пост): оставить текст, пометить хэштегом
        tag, head = ("#далеко", f"⛔ НЕАКТУАЛЬНО: {why}") if far else ("#завершено", f"⛔ ТОРГИ ЗАВЕРШЕНЫ ({why})")
        cap = captions.get(str(mid))
        if cap:
            lines = [l for l in cap["text"].split("\n") if not l.startswith("#")]
            text = (head + "\n" + tag + "\n\n" + "\n".join(lines))[:1024]
            photo = cap.get("photo", True)
        else:
            text, photo = f"{head}\n{tag}", True
        method, key = ("editMessageCaption", "caption") if photo else ("editMessageText", "text")
        r = requests.post(f"{API}/{method}", data={"chat_id": CHAT, "message_id": mid, key: text}, timeout=30).json()
        d = r.get("description", "")
        if not r.get("ok") and ("no caption" in d or "text in the message" in d):
            method, key = ("editMessageText", "text") if photo else ("editMessageCaption", "caption")
            r = requests.post(f"{API}/{method}", data={"chat_id": CHAT, "message_id": mid, key: text}, timeout=30).json()
            d = r.get("description", "")
        if r.get("ok") or "not modified" in d or "not found" in d:
            done[str(mid)] = tag; n_stub += 1
        elif r.get("error_code") == 429:
            time.sleep(int(r.get("parameters", {}).get("retry_after", 10)) + 1)
        if (n_del + n_stub) % 50 == 0:
            done_file.write_text(json.dumps(done))
        time.sleep(1.1)
    done_file.write_text(json.dumps(done))
    log(f"удалено: {n_del}, помечено #завершено/#далеко: {n_stub}")


def apply_edits(edits, posted, posted_file):
    """Исправить текст уже вышедших постов (например, неверная цена). Завершённые посты не трогаем."""
    cap_file = posted_file.with_name("captions.json")
    captions = json.loads(cap_file.read_text()) if cap_file.exists() else {}
    done_file = posted_file.with_name("cleaned.json")
    done = json.loads(done_file.read_text()) if done_file.exists() else {}
    n = 0
    for e in edits:
        mid = posted.get(e["id"])
        cap = captions.get(str(mid))
        if not isinstance(mid, int) or not cap or str(mid) in done or cap["text"] == e["caption"]:
            continue
        method, field = ("editMessageCaption", "caption") if cap.get("photo", True) else ("editMessageText", "text")
        r = requests.post(f"{API}/{method}", data={"chat_id": CHAT, "message_id": mid, field: e["caption"]}, timeout=30).json()
        if r.get("ok"):
            cap["text"] = e["caption"]
            n += 1
        else:
            log(f"пост {mid} не исправлен: {r.get('description')}")
        time.sleep(1.1)
    if n:
        cap_file.write_text(json.dumps(captions, ensure_ascii=False))
        save_state(posted_file)
    if edits:
        log(f"исправлено постов: {n} из {len(edits)}")


# Площадки, где у каждого лота свой адрес. На остальных ссылка бывает общей на все машины торгов —
# по ней повтор определять нельзя (пропустили бы другую машину).
LOT_URL = re.compile(r"https://(?:m-ets\.ru/\d+-\d+|bankrot\.torggroup\.org/TradeLot/View/\d+|"
                     r"torgi\.cdtrf\.ru/trades/\d+|etp-profit\.ru/[a-z]+/\d+/lots/\d+|scanlot\.ru/torgi/auto/[\w-]+/[\w-]+/\d+|"
                     r"(?:torgi\.arbbitlot|torgibankrot)\.ru/public/public-offers/lots/view/\d+|"
                     r"au-pro\.ru/TradeLot/View/\d+)/?")


def car_keys(text):
    """По чему узнаём одну и ту же машину в постах: VIN и адрес лота на его площадке."""
    vin = re.search(r"^VIN: ([A-HJ-NPR-Z0-9]{17})\b", text, re.M)
    urls = {u.rstrip("/") for u in re.findall(r"^(?:Лот|На площадке торгов): (https://\S+)", text, re.M)
            if LOT_URL.fullmatch(u)}
    return vin.group(1) if vin else None, urls


def same_car(a, b):
    """VIN есть у обоих — решает только он: в одних торгах бывает несколько машин с общей ссылкой."""
    if a[0] and b[0]:
        return a[0] == b[0]
    return bool(a[1] & b[1])


def main():
    if sys.argv[1] == "--nav":          # закреплённая навигация: python post_queue.py --nav <state/torgi/nav.json>
        navigation(Path(sys.argv[2]))
        save_state(Path(sys.argv[2]))
        return
    if sys.argv[1] == "--cleanup":
        cleanup(Path(sys.argv[2]), Path(sys.argv[3]))
        save_state(Path(sys.argv[3]).with_name("cleaned.json"))
        return
    qdir, posted_file = Path(sys.argv[1]), Path(sys.argv[2])
    if not TOKEN:
        sys.exit("TORGI_BOT_TOKEN не задан (секрет репозитория)")
    me = requests.get(f"{API}/getMe", timeout=30).json()
    bot = me.get("result", {})
    resp = requests.get(f"{API}/getChatMember", params={"chat_id": CHAT, "user_id": bot.get("id")}, timeout=30).json()
    member = resp.get("result", {})
    if not resp.get("ok"):   # «chat not found» — канал переименован/стал закрытым: нужен числовой id в TORGI_*_CHAT_ID
        log(f"Telegram о канале {CHAT}: {resp.get('description')}")
    log(f"бот @{bot.get('username')}, в {CHAT}: {member.get('status')}, может постить: {member.get('can_post_messages')}")
    if member.get("status") != "administrator":
        sys.exit("бот не админ канала — публиковать нельзя")

    queue_file = qdir / "queue.json"
    if not queue_file.exists():
        log("очереди нет — нечего публиковать")
        return
    queue = json.loads(queue_file.read_text())
    # вчерашнюю очередь срочного канала не публикуем: за сутки торги могли закончиться (created — время МСК)
    max_age = float(os.environ.get("TORGI_QUEUE_MAX_AGE_H") or 0)
    if max_age:
        from datetime import datetime, timedelta, timezone
        msk = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3)
        try:
            age = (msk - datetime.strptime(queue.get("created") or "", "%Y-%m-%d %H:%M")).total_seconds() / 3600
        except ValueError:
            age = None
        if age is None or age > max_age:
            log(f"очередь старая или без даты ({queue.get('created')}) — не публикую")
            return
    posted = json.loads(posted_file.read_text()) if posted_file.exists() else {}
    apply_edits(queue.get("edits") or [], posted, posted_file)
    todo = [i for i in queue["items"] if i["id"] not in posted]
    log(f"очередь от {queue.get('created')}: {len(queue['items'])}, новых: {len(todo)}")
    cap_file = posted_file.with_name("captions.json")
    captions = json.loads(cap_file.read_text()) if cap_file.exists() else {}
    # канал собирается с нескольких площадок, а ScanLot показывает и их лоты: одну машину дважды не публикуем
    dedup = os.environ.get("TORGI_DEDUP_CARS") == "1"
    live = {}
    if dedup:
        done_file = posted_file.with_name("cleaned.json")
        done = json.loads(done_file.read_text()) if done_file.exists() else {}
        for lid, mid in posted.items():          # завершённые не в счёт: машину могли выставить снова
            if isinstance(mid, int) and str(mid) not in done and str(mid) in captions:
                live[mid] = (lid.split("#")[0], car_keys(captions[str(mid)]["text"]))
    n = fails = 0
    done_urls = set()
    for k, item in enumerate(todo):
        if k and k % BATCH_SIZE == 0:
            log(f"пачка опубликована ({n}), пауза {BATCH_PAUSE_MIN} мин")
            save_state(posted_file)
            time.sleep(BATCH_PAUSE_MIN * 60)
        # защита от дублей: тот же лот второй раз в очереди или та же ссылка в этом запуске
        url_key = (item.get("url"), item["id"].endswith("#last"))
        if item["id"] in posted or url_key in done_urls:
            log(f"пропуск повтора: {item['id']}")
            continue
        done_urls.add(url_key)
        base, keys = item["id"].split("#")[0], car_keys(item["caption"])
        # «последний шанс» (#last) — намеренный второй пост, его не режем
        if dedup and not item["id"].endswith("#last") and any(b != base and same_car(keys, k) for b, k in live.values()):
            log(f"пропуск: машина уже в канале с другой площадки — {item['id']}")
            continue
        sent = send(item, qdir)
        if sent:
            msg_id = sent["id"]
            posted[item["id"]] = msg_id
            captions[str(msg_id)] = {"text": item["caption"], "photo": sent["photo"]}
            live[msg_id] = (base, keys)
            if sent.get("album"):
                captions[str(msg_id)]["album"] = sent["album"]
            for other in item.get("also_ids") or []:   # «последний шанс» закрывает и обычный горящий пост
                posted.setdefault(other, msg_id)
            n += 1
            fails = 0
            posted_file.write_text(json.dumps(posted, ensure_ascii=False, indent=0))
            cap_file.write_text(json.dumps(captions, ensure_ascii=False))
        else:
            fails += 1
            if fails >= 3:
                log("3 ошибки подряд — останавливаюсь, остальное уйдёт в следующий раз")
                break
        time.sleep(POST_PAUSE_SEC)
    save_state(posted_file)
    log(f"опубликовано в {CHAT}: {n}")


if __name__ == "__main__":
    main()
