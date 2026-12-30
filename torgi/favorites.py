"""Канал «Мои лоты»: избранные лоты, их карточки и уведомления (работает в GitHub Actions).

Как пользоваться (в личке с ботом):
  • переслать пост из «ТОРГИ» / «Крайние предложения торги» или прислать ссылку на лот,
    можно с текстом «цена 350000» — лот добавится в «Мои лоты»;
  • своя цена: кнопка с ценой периода под графиком лота, или сумма сообщением в теме лота
    («750000», «750 тыс», «1,2 млн»; «сбросить цену» — убрать), или /цена <номер> <сумма>;
  • /убрать <номер> или кнопка «🗑 Удалить лот» на карточке — удалить лот и всё по нему из канала;
  • /список — что отслеживается;
  • /vin <номер> <VIN> — вписать VIN вручную (если в лоте его нет или он с опечаткой), или просто VIN сообщением в теме лота;
  • /check или /проверка — у каких лотов всё на месте и чего не хватает;
  • /выписка — лоты, где цена дошла до вашей и до конца периода меньше суток (сама приходит в общий чат);
  • /хочу BMW 2017-2022 3.0 дизель до 2 млн — искать такие машины на всех площадках:
    один список на запрос, бот сам его дополняет;
    /хотелки — ваши запросы, /нехочу <номер> — убрать запрос.
В группе с темами команда /link переносит лоты в отдельные темы (одна тема — один лот).
Команды принимаются только от администраторов канала «Мои лоты».

Уведомления (ответом на карточку лота):
  📈 рыночная цена (Дром и Авто.ру), обновляется каждый день;
  🆚 сравнение с FRESH (freshauto.ru): такие же машины у дилера, медиана и примеры, обновляется каждый день;
  📉 начался новый период — цена снизилась;  🎯 цена дошла до вашей;  🔔 появилась новая заявка (ЦДТ и ТоргГрупп — в течение 15 минут, МЭТС — раз в день);
  ⏰ за 24 часа до окончания приёма заявок;  🏁 приём заявок закончился (#завершено).
  📋 выписка в общий чат: лоты с вашей ценой, у которых до конца периода меньше суток.
  В последние сутки периода заявки (ЦДТ — там их видно сразу) проверяются каждую минуту. Если заявки были, а период
  сменился — торги считаются законченными: лот закрывается, под последним сообщением кнопки
  «✅ выкупили — оставить тему» / «❌ не выкупили — удалить лот».
К карточке лота приходят: 📊 график снижения цены (одно сообщение, обновляется) и все фото лота,
  🔎 проверка по VIN без капчи — лизинг и прошлые торги этой машины (Федресурс), расшифровка VIN
  (делает iMac каждое утро; если Федресурс не ответил — сообщения нет; см. torgi/vin_check.py).
График и фото берутся из inbox/torgi_fav/ (lots.json, img/) — его каждое утро обновляет домашний iMac
(площадки не открываются с серверов GitHub). Пока графика нет — срок берётся из текста поста.

Состояние: ветка state, torgi_fav/favs.json.
Запуск: python torgi/favorites.py <favs.json> <lots.json> [минут работы]
"""
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

import torgi_monitor as tm    # разбор площадок (ЦДТ и ТоргГрупп открываются с GitHub, МЭТС — нет)
import vin_check              # текст сообщения «Проверка по VIN» (сама проверка — на iMac)
import apipoint_pdf           # PDF-отчёт (разделы как у Дрома)
import avtovincod            # платная проверка по VIN (avtovincod.ru): ГИБДД, ДТП, расчёты ремонта, залог, суды, ОСАГО, объявления
import wants                  # поиск по запросам «/хочу …» по всем площадкам
import apipoint               # разбор VIN и госномера, текст отчёта (сам apipoint.ru больше не вызывается)

TOKEN = os.environ["TORGI_BOT_TOKEN"]
CHAT = os.environ["TORGI_FAV_CHAT_ID"]
# Кому ещё можно присылать лоты боту (имена Telegram через запятую, переменная репозитория).
# Они могут только добавлять лоты и смотреть список; удалять лоты и менять цены — владельцы.
EDITORS = {u.strip().lstrip("@").lower() for u in os.environ.get("TORGI_FAV_EDITORS", "").split(",") if u.strip()}
API = f"https://api.telegram.org/bot{TOKEN}"
WARN_HOURS = 24          # предупреждение за столько часов до окончания приёма заявок
CHECK_EVERY_MIN = 30     # как часто проверять сроки
REQ_WAIT_DAYS = 3        # столько ждём решения по заявке, если счётчик заявок площадка не обнуляет (ЦДТ)
FIGHT_HOURS = 24         # последние сутки периода: заявки по лоту проверяются каждую минуту
FIGHT_EVERY_SEC = 60
FIGHT_MAX_LOTS = 30      # не больше стольких лотов в минутной проверке
END_WATCH_MIN = 20       # последние 20 минут любого периода — заявки каждую минуту по всем лотам
LOT_URL = re.compile(r"https?://(?:www\.)?(?:torgi\.cdtrf\.ru/trades/([0-9]+)|m-ets\.ru/([0-9]+-[0-9]+)|"
                     r"bankrot\.torggroup\.org/TradeLot/View/([0-9]+)|etp-profit\.ru/([a-z]{2,8})/([0-9]+)/lots/([0-9]+)|"
                     r"nistp\.ru/bankrot/trade_view\.php\?(?:[^#\s]*&)?trade_nid=([0-9]+)[^#\s]*(?:#lot([0-9]+))?|"
                     r"scanlot\.ru/torgi/auto/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/([0-9]+)|"
                     r"torgi\.arbbitlot\.ru/public/public-offers/lots/view/([0-9]+)|"
                     r"torgibankrot\.ru/public/public-offers/lots/view/([0-9]+)|au-pro\.ru/TradeLot/View/([0-9]+))")
# номер лота в «Моих лотах» (кнопки «⭐ В мои лоты» из поиска)
FAV_KEY = re.compile(r"cdt-\d{1,12}|mets-\d{1,12}-\d{1,12}|tg-\d{1,12}|profit-[a-z]{2,8}-\d{1,12}-\d{1,12}|nis-\d{1,12}-\d{1,6}|scan-\d{1,12}|arb-\d{1,12}|ug-\d{1,12}|apro-\d{1,12}")


FORUM = None   # id группы с темами (после /link): у каждого лота своя тема


def home(v):
    """Чат, где лежат сообщения лота."""
    return FORUM if FORUM and v.get("topic") else CHAT


def place(v):
    """Куда отправлять сообщения о лоте: в его тему или ответом на карточку в канале."""
    if FORUM and v.get("topic"):
        return {"chat_id": FORUM, "message_thread_id": v["topic"]}
    return {"chat_id": CHAT, "reply_to_message_id": v["card"], "allow_sending_without_reply": "true"}


def has_name(v):
    return bool(v.get("name")) and not str(v["name"]).startswith("http")


def topic_title(v):
    """Название темы: марка и модель, минимальная цена, срок, номер лота."""
    t = v["name"] if has_name(v) else f"Лот №{v['n']}"
    if v.get("min_price"):
        t += f" · мин {int(round(v['min_price'] / 1000))} т.р."
    e = parse_dt(v["end"]) if v.get("end") else None
    if e:
        t += f" · до {e:%d.%m}"
    if has_name(v):
        t += f" · №{v['n']}"
    return ("✅ " + t if v.get("bought") else "🏁 " + t if v.get("ended") else t)[:128]


def update_topic(st, v):
    """Обновить название темы; завершённую тему закрыть."""
    if not (FORUM and v.get("topic")):
        return
    t = topic_title(v)
    if v.get("title") != t:
        r = tg("editForumTopic", chat_id=FORUM, message_thread_id=v["topic"], name=t)
        if r.get("ok") or "NOT_MODIFIED" in r.get("description", ""):
            v["title"] = t
            st.dirty = True
    if v.get("ended") and not v.get("closed"):
        tg("closeForumTopic", chat_id=FORUM, message_thread_id=v["topic"])
        v["closed"] = True
        st.dirty = True


def make_topic(v):
    r = tg("createForumTopic", chat_id=FORUM, name=topic_title(v))
    if r.get("ok"):
        v["topic"] = r["result"]["message_thread_id"]
        v["title"] = topic_title(v)
        return True
    log(f"тема лота №{v.get('n')}: {r.get('description')}")
    return False


def link_forum(st, chat_id, allowed):
    """/link в группе с темами: перенести активные лоты в отдельные темы."""
    global FORUM
    if st.d.get("forum") and str(st.d["forum"]) != str(chat_id):
        tg("sendMessage", chat_id=chat_id, text="Бот уже подключён к другой группе. Сменить группу можно только вручную.")
        return
    FORUM = chat_id
    st.d["forum"] = chat_id
    st.d["owners"] = sorted(channel_admins(st))   # снимок админов КАНАЛА, не группы — права группы остаются только живыми
    st.dirty = True
    moved = 0
    for v in st.d["lots"].values():
        if v.get("ended") or v.get("topic"):
            continue
        old_card = v["card"]
        if not make_topic(v):
            continue
        r = tg("copyMessage", chat_id=FORUM, from_chat_id=CHAT, message_id=old_card,
               message_thread_id=v["topic"], reply_markup=kb_main(v["n"]))
        if not r.get("ok"):
            r = tg("sendMessage", chat_id=FORUM, message_thread_id=v["topic"], text=f"⭐ Лот №{v['n']}\n{v['url']}", reply_markup=kb_main(v["n"]))
        mid = r.get("result", {}).get("message_id")
        if not mid:     # карточка не создалась — лот остаётся в канале, пустую тему убираем
            tg("deleteForumTopic", chat_id=FORUM, message_thread_id=v["topic"])
            v.pop("topic", None)
            v.pop("title", None)
            log(f"лот №{v['n']} не перенесён: {r.get('description')}")
            continue
        v["card"] = mid
        # график и фото придут в тему заново
        v.update({"head": None, "msgs": [], "sched_msg": None, "sched_text": None, "photos_done": False, "no_photos": False, "files_done": False,
                  "vc_msg": None, "vc_text": None})
        moved += 1
        time.sleep(3)
    tg("sendMessage", chat_id=FORUM, text=f"✅ Группа подключена. Лотов перенесено в темы: {moved}.\n"
       "График появится в течение получаса, фото — после утреннего обновления (10:00).")
    log(f"группа подключена, лотов в темах: {moved}")


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


LOST_THREADS = set()   # темы, которых больше нет в группе (Telegram ответил «thread not found») — лот снимается
DIGEST_PING = os.environ.get("TORGI_FAV_PING") or "@S_Daniil_O @ksander_1"   # кого отмечать в выписке «скоро отторгуются»


def topic_deleted(st, v):
    """Тему лота удалили в группе — значит, лот больше не нужен: не ищем и не присылаем по нему ничего."""
    LOST_THREADS.discard(v.get("topic"))
    v["ended"] = True
    v["removed"] = True
    v["topic_deleted"] = True
    st.dirty = True
    log(f"лот №{v['n']}: тема удалена в группе — лот снят с отслеживания")


def tg(method, files=None, **data):
    for _ in range(4):
        try:
            r = requests.post(f"{API}/{method}", data=data, files=files, timeout=120).json()
        except requests.RequestException:
            time.sleep(5)
            continue
        if r.get("error_code") == 429:
            time.sleep(int(r.get("parameters", {}).get("retry_after", 5)) + 1)
            continue
        if (not r.get("ok") and data.get("message_thread_id") and FORUM and str(data.get("chat_id")) == str(FORUM)
                and "thread not found" in r.get("description", "").lower()):     # только темы группы «Мои лоты»
            LOST_THREADS.add(int(data["message_thread_id"]))
        return r
    return {"ok": False}


def money(v):
    return f"{int(round(v)):,}".replace(",", " ") + " ₽"


def parse_dt(s):
    for fmt in ("%Y-%m-%dT%H:%M", "%d.%m.%Y %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except (ValueError, AttributeError):
            pass
    return None


def now_msk():
    return datetime.utcnow() + timedelta(hours=3)   # сроки на площадках — по Москве


# ---------------------------------------------------------------- состояние
class State:
    def __init__(self, path):
        self.path = Path(path)
        self.d = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.d.setdefault("lots", {})
        self.d.setdefault("offset", 0)
        self.d.setdefault("seq", 0)
        self.dirty = False

    def save(self):
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.d, ensure_ascii=False, indent=1))
        repo = self.path.parent.parent
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
        g("config", "user.name", "monitor-bot")
        g("config", "user.email", "monitor-bot@users.noreply.github.com")
        g("add", str(self.path.relative_to(repo)))
        if g("diff", "--cached", "--quiet").returncode != 0:
            g("commit", "-q", "-m", "state(torgi_fav): избранное")
            for _ in range(5):
                if g("push", "-q", "origin", "HEAD:state").returncode == 0:
                    break
                g("pull", "-q", "--rebase", "origin", "state")
        self.dirty = False


def lot_id(url):
    """Единый номер лота: только ссылка на саму площадку, без ведущих нулей."""
    m = LOT_URL.match((url or "").strip())
    if not m:
        return None
    if m.group(1):
        return f"cdt-{int(m.group(1))}"
    if m.group(2):
        return "mets-" + "-".join(str(int(x)) for x in m.group(2).split("-"))
    if m.group(4):
        return f"profit-{m.group(4)}-{int(m.group(5))}-{int(m.group(6))}"
    if m.group(7):      # НИС: ссылка на торги, лот — якорь #lotN (без якоря — первый лот)
        return f"nis-{int(m.group(7))}-{int(m.group(8) or 1)}"
    if m.group(9):
        return f"scan-{int(m.group(9))}"
    if m.group(10):
        return f"arb-{int(m.group(10))}"
    if m.group(11):
        return f"ug-{int(m.group(11))}"
    if m.group(12):
        return f"apro-{int(m.group(12))}"
    return f"tg-{int(m.group(3))}"


# ---------------------------------------------------------------- кнопки и удаление лота
def kb(*rows):
    return json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}, ensure_ascii=False)


def kb_main(n):
    return kb([("🔎 Отчёт по VIN, PDF (~75 ₽)", f"vin:{n}")],
              [("🔓 Ограничения и залог — бесплатно на сайтах", f"restrict:{n}")],
              [("🗑 Удалить лот", f"del:{n}")])


def no_vin_text(v):
    if v.get("vin_typo"):
        return (f"В лоте VIN с опечаткой: {v['vin_typo']} ({len(v['vin_typo'])} знаков вместо 17). "
                f"Пришлите верный: /vin {v['n']} <VIN> или VIN сообщением в теме лота.")
    return f"В лоте нет VIN. Если знаете его — /vin {v['n']} <VIN> или VIN сообщением в теме лота."


def clean_vin(s):
    """VIN, набранный руками: русские буквы-двойники → латиница, пробелы и дефисы убираются. Неверный → None."""
    t = re.sub(r"[\s-]", "", str(s or "").upper()).translate(str.maketrans("ОХТАВЕКМНРСУ", "OXTABEKMHPCY"))
    return t if apipoint.VIN.fullmatch(t) and re.search(r"\d", t) and re.search(r"[A-Z]", t) else None


def set_vin(st, v, vin):
    """VIN вручную: прежний отчёт по VIN относился к другому номеру — следующая проверка платная заново."""
    if v.get("vin") == vin:
        return f"№{v['n']}: VIN уже {vin}."
    v.update(vin=vin, vin_manual=True, vin_typo="")
    if v.get("avc_wait"):
        return f"№{v['n']}: по старому VIN ещё собирается отчёт — дождитесь его, потом меняйте VIN."
    for k in ("ap_ok", "ap_done", "vc_bids", "vc_lease", "plate_found", "avc_id", "avc_vin"):
        v.pop(k, None)
    st.dirty = True
    log(f"лот №{v['n']}: VIN вписан вручную")
    return f"✅ №{v['n']}: VIN {vin}. Теперь можно нажать «🔎 Отчёт по VIN» под карточкой."


def kb_vin(n, again=False):
    return kb([("✅ " + ("Да, проверить ещё раз" if again else "Да, проверить") + " (~75 ₽)", f"vinok:{n}"), ("Отмена", f"no:{n}")])



def kb_sched(v, sched, now):
    """Кнопки под графиком: нажать на период — его цена становится «вашей ценой»."""
    rows = sorted((r for r in sched if parse_dt(r[1]) > now), key=lambda r: parse_dt(r[0]))[:40]
    t = v.get("target")
    btns = [((("✅ " if t and int(round(r[2])) == t else "🎯 ") + f"{money(r[2])} · с {parse_dt(r[0]):%d.%m}"),
             f"tgt:{v['n']}:{int(round(r[2]))}") for r in rows]
    lines = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    if t and lines:
        lines.append([("✖️ Сбросить мою цену", f"tgt:{v['n']}:0")])
    return kb(*lines) if lines else None


def parse_money(text):
    """«500000», «500 000 ₽», «цена 450 тыс», «1,2 млн», «моя цена: 800к» → рубли; иначе None."""
    m = re.fullmatch(r"\s*(?:🎯\s*)?(?:моя\s+)?(?:цена\s*[:=-]?\s*)?(\d[\d\s.,]*?)\s*"
                     r"(млн\w*|миллион\w*|тыс\w*|т\.?\s?р\.?|к|k)?\s*(?:₽|руб\w*\.?|р\.?)?\s*", text or "", re.I)
    if not m:
        return None
    num, unit = m.group(1).replace(" ", "").replace("\xa0", ""), (m.group(2) or "").lower()
    if unit:
        try:
            val = float(num.replace(",", "."))
        except ValueError:
            return None
        val *= 1_000_000 if unit.startswith(("млн", "миллион")) else 1000
    else:
        val = float(re.sub(r"[.,]", "", num) or 0)
    return int(round(val)) if 10_000 <= val <= 500_000_000 else None


def typed_price(text):
    """Цена, написанная владельцем рядом со ссылкой: «цена 500 000», «моя цена 450 тыс». Цены из текста поста
    («Начальная цена: …», «Текущая цена: …») — не его цена: раньше бот брал первую из них, самую высокую."""
    for m in re.finditer(r"^(?:.*\s)?((?:моя\s+)?цена\s*[:=-]?\s*\d[^\n]*)$", re.sub(r"https?://\S+", "\n", text or ""), re.I | re.M):
        before = m.group(0)[:m.start(1) - m.start(0)].strip().lower()
        if not re.search(r"[а-яё)]ая$|\)$", before) and parse_money(m.group(1).strip(" ,;.")):
            return parse_money(m.group(1).strip(" ,;."))
    return None


def auto_target(st, v, sched):
    """Пока владелец не выбрал цену сам, «ваша цена» — 3-я с конца ступень графика (как в «ТОРГИ»);
    если ступеней не больше трёх — последняя."""
    levels = sorted({int(round(r[2])) for r in sched if r[2]}, reverse=True)
    if not levels or v.get("target_own"):
        return
    # лоты, добавленные до этого правила: цену, равную начальной, бот взял из текста поста — остальные выбраны вручную
    if v.get("target") and not v.get("target_auto") and (v["target"] != levels[0] or len(levels) == 1):
        v["target_own"] = True
        st.dirty = True
        return
    want = int(round(tm.buy_price({"schedule": sched, "min_price": levels[-1]})))
    if v.get("target") != want or not v.get("target_auto"):
        if v.get("target") != want:
            v.pop("hit_target", None)
        v.update(target=want, target_auto=True)
        st.dirty = True
        log(f"лот №{v['n']}: цена {want} поставлена автоматически (3-я с конца)")


def set_target(st, v, target):
    """Своя цена лота: сохранить и сразу перерисовать график с кнопками."""
    v["target"] = target or None
    v["target_own"] = True               # выбрана (или сброшена) владельцем — автоматически больше не меняется
    v.pop("target_auto", None)
    v.pop("hit_target", None)
    st.dirty = True
    if v.get("sched"):
        update_schedule(st, v, v["sched"], now_msk(), v.get("requests"))
    if not target:
        return "Ваша цена сброшена."
    rows = sorted(v.get("sched") or [], key=lambda r: parse_dt(r[0]))
    hit = next((r for r in rows if r[2] <= target), None)
    return f"🎯 Ваша цена {money(target)}" + (f": по графику — с {parse_dt(hit[0]):%d.%m.%Y}" if hit
                                              else ": по графику не достигается" if rows else "")


def kb_confirm(n):
    return kb([("✅ Да, удалить всё", f"yes:{n}"), ("Отмена", f"no:{n}")])


def remove_lot(st, key):
    """Удалить из канала всё, что отправил бот по лоту, и прекратить отслеживание.
    Письма удаляет скрипт Gmail: он видит пометку removed в favs.json (в течение ~15 минут).
    Telegram не даёт боту удалять посты старше 48 часов — такие заменяются пометкой."""
    v = st.d["lots"][key]
    if FORUM and v.get("topic"):     # тема удаляется целиком — вместе с письмами, фото и старыми сообщениями
        r = tg("deleteForumTopic", chat_id=FORUM, message_thread_id=v["topic"])
        log(f"лот №{v['n']}: тема удалена: {r.get('ok')} {r.get('description', '')}")
        if r.get("ok"):
            v["ended"] = True
            v["removed"] = True
            st.dirty = True
            return 1, 0
    # чужие сообщения не трогаем: id, записанные за другими лотами, исключаются
    other = {i for o in st.d["lots"].values() if o is not v
             for i in (o.get("card"), o.get("head"), *(o.get("msgs") or [])) if i}
    ids = sorted({v["card"], *(v.get("msgs") or []), *([v["head"]] if v.get("head") else [])} - other)
    deleted = marked = 0
    for mid in ids:
        r = tg("deleteMessage", chat_id=home(v), message_id=mid)
        if r.get("ok"):
            deleted += 1
            continue
        if "message to delete not found" in r.get("description", ""):
            continue
        stub = f"🗑 Лот №{v['n']} удалён"
        r = tg("editMessageCaption", chat_id=home(v), message_id=mid, caption=stub, reply_markup='{"inline_keyboard":[]}')
        if not r.get("ok"):
            r = tg("editMessageText", chat_id=home(v), message_id=mid, text=stub, reply_markup='{"inline_keyboard":[]}')
        marked += bool(r.get("ok"))
    v["ended"] = True
    v["removed"] = True
    st.dirty = True
    log(f"лот №{v['n']} удалён: сообщений {deleted}, помечено {marked}")
    return deleted, marked


def handle_button(st, q, allowed):
    log(f"кнопка: {str(q.get('data'))[:20]} (администратор: {q.get('from', {}).get('id') in allowed})")
    wm = re.fullmatch(r"wadd:(" + FAV_KEY.pattern + ")", q.get("data") or "")
    if wm:
        who = q.get("from", {})
        if who.get("id") not in allowed and not is_editor(st, who):
            tg("answerCallbackQuery", callback_query_id=q["id"], text="Нет доступа", show_alert="true")
            return
        lid = wm.group(1)
        if lid in st.d["lots"] and not st.d["lots"][lid].get("removed"):
            tg("answerCallbackQuery", callback_query_id=q["id"], text=f"Уже в «Моих лотах» (№{st.d['lots'][lid]['n']})", show_alert="true")
            return
        if lid in st.d["lots"] and who.get("id") not in allowed:
            tg("answerCallbackQuery", callback_query_id=q["id"], text="Этот лот удалён владельцем.", show_alert="true")
            return
        n = create_lot(st, lid, note="\n🎯 Добавлен из поиска по запросу.")
        for w in st.d.get("wants", []):      # в списке у лота появится «⭐ №…» вместо кнопки
            if n and w.get("msg") == (q.get("message") or {}).get("message_id") and w["uid"] == who.get("id"):
                show_want(st, w)
        tg("answerCallbackQuery", callback_query_id=q["id"], show_alert="true",
           text=f"✅ Добавлен в «Мои лоты»: №{n}" if n else "Не удалось создать тему — проверьте права бота в группе.")
        return
    wm = re.fullmatch(r"(wpg|wshow):(\d{1,9})(?::(\d{1,4}))?", q.get("data") or "")
    if wm:                                   # список по запросу «/хочу»: листать или прислать заново — только его автору
        w = next((w for w in st.d.get("wants", []) if w["id"] == int(wm.group(2)) and w["uid"] == q.get("from", {}).get("id")), None)
        tg("answerCallbackQuery", callback_query_id=q["id"], **({} if w else {"text": "Запрос уже убран"}))
        if w and wm.group(1) == "wshow":
            drop_want_msgs(w, f"📋 Список по запросу №{w['id']} — ниже")
            w["page"] = 0
            show_want(st, w)
        elif w and w.get("msg") == (q.get("message") or {}).get("message_id"):
            w["page"] = int(wm.group(3) or 0)
            show_want(st, w)
        return
    if q.get("from", {}).get("id") not in allowed:
        tg("answerCallbackQuery", callback_query_id=q["id"], text="Только для администраторов канала", show_alert="true")
        return
    m = re.fullmatch(r"(del|yes|no|vin|vinok|restrict|tgt|bought|lost):(\d+)(?::(\d+))?", q.get("data") or "")
    msg = q.get("message") or {}
    origin = msg.get("chat", {}).get("id")
    if str(origin) not in (str(CHAT), str(FORUM)) or not msg.get("message_id"):
        tg("answerCallbackQuery", callback_query_id=q["id"], text="Недоступно")
        return
    key = next((k for k, v in st.d["lots"].items() if m and v.get("n") == int(m.group(2))), None)
    if not m or not key or st.d["lots"][key].get("removed"):
        tg("answerCallbackQuery", callback_query_id=q["id"], text="Лот уже удалён")
        return
    n = int(m.group(2))
    v = st.d["lots"][key]
    if m.group(1) == "tgt":
        res = set_target(st, v, int(m.group(3) or 0))
        tg("answerCallbackQuery", callback_query_id=q["id"], text=res[:190], show_alert="true")
        log(f"лот №{n}: своя цена {v.get('target')} (кнопка)")
    elif m.group(1) == "vin":
        if not v.get("vin"):
            tg("answerCallbackQuery", callback_query_id=q["id"], show_alert="true", text=no_vin_text(v)[:190])
            return
        r = tg("editMessageReplyMarkup", chat_id=origin, message_id=msg.get("message_id"), reply_markup=kb_vin(n, v.get("ap_ok")))
        if not r.get("ok"):
            log(f"кнопка VIN лота №{n}: подтверждение не показалось ({r.get('description')})")
        tg("answerCallbackQuery", callback_query_id=q["id"], show_alert="true",
           text=("Лот уже проверялся. " if v.get("ap_ok") else "") + "Нажмите под карточкой «✅ Да, проверить», чтобы запустить проверку (~75 ₽, до 90 ₽).")
    elif m.group(1) == "vinok":
        tg("editMessageReplyMarkup", chat_id=origin, message_id=msg.get("message_id"), reply_markup=kb_main(n))
        tg("answerCallbackQuery", callback_query_id=q["id"], text=f"Заказываю отчёт по лоту №{n}…")
        log(f"кнопка VIN лота №{n}: запускаю проверку")
        res = avc_one(st, v)
        log(f"кнопка VIN лота №{n}: {res or 'готово'}")
        if res:
            tg("sendMessage", text=res, **place(v))
    elif m.group(1) == "restrict":
        tg("answerCallbackQuery", callback_query_id=q["id"])
        if not v.get("vin"):
            tg("sendMessage", text=no_vin_text(v), **place(v))
            return
        r = tg("sendMessage", text=restrict_links_text(v), parse_mode="HTML", disable_web_page_preview="true", **place(v))
        if r.get("ok"):
            v.setdefault("msgs", []).append(r["result"]["message_id"])
            st.dirty = True
    elif m.group(1) == "del":
        tg("editMessageReplyMarkup", chat_id=origin, message_id=msg.get("message_id"), reply_markup=kb_confirm(n))
        tg("answerCallbackQuery", callback_query_id=q["id"], text="Подтвердите удаление")
    elif m.group(1) == "bought":
        v["bought"] = True
        st.dirty = True
        tg("editMessageReplyMarkup", chat_id=origin, message_id=msg.get("message_id"), reply_markup='{"inline_keyboard":[]}')
        tg("answerCallbackQuery", callback_query_id=q["id"], text="✅ Отмечено: выкупили. Тема остаётся.")
        r = tg("sendMessage", text=f"✅ Лот №{n} выкуплен — тема остаётся.", **place(v))
        if r.get("ok"):
            v.setdefault("msgs", []).append(r["result"]["message_id"])
        log(f"лот №{n}: выкуплен")
        update_topic(st, v)
    elif m.group(1) == "lost":
        tg("answerCallbackQuery", callback_query_id=q["id"], text=f"Не выкупили — удаляю лот №{n}…")
        log(f"лот №{n}: не выкупили — удаляю")
        remove_lot(st, key)
    elif m.group(1) == "no":
        tg("editMessageReplyMarkup", chat_id=origin, message_id=msg.get("message_id"), reply_markup=kb_main(n))
        tg("answerCallbackQuery", callback_query_id=q["id"], text="Отменено")
    else:
        tg("answerCallbackQuery", callback_query_id=q["id"], text=f"Удаляю лот №{n}…")
        remove_lot(st, key)


def add_buttons(st):
    """Кнопки на карточках лотов — добавить недостающие и обновить до последнего набора."""
    for v in st.d["lots"].values():
        if v.get("removed") or v.get("btn") == 7 or (v.get("btn") and v.get("ended")):
            continue
        first = not v.get("btn")
        r = tg("editMessageReplyMarkup", chat_id=home(v), message_id=v["card"], reply_markup=kb_main(v["n"]))
        v["btn"] = 7           # 7 — отчёт avtovincod ~75 ₽; 6 — apipoint 39–45 ₽; 4 — «Ограничения и залог»
        st.dirty = True
        # у карточек из пересланных постов следом идёт строка «МОЙ ЛОТ»
        if first and (v.get("vin") or v.get("forwarded") or not str(v.get("name", "")).startswith("http")):
            v["head"] = v["card"] + 1
        log(f"кнопка на карточке №{v['n']}: {r.get('ok')} {r.get('description', '')}")


# ---------------------------------------------------------------- проверка
def audit_text(st):
    """Отчёт: у каких лотов всё на месте и чего не хватает."""
    ok, bad, done = [], [], 0
    for k, v in sorted(st.d["lots"].items(), key=lambda x: x[1]["n"]):
        if v.get("removed"):
            continue
        if v.get("ended"):
            done += 1
            continue
        miss = []
        if FORUM and not v.get("topic"):
            miss.append("нет темы")
        if not has_name(v):
            miss.append("нет марки и модели")
        if not v.get("sched_msg"):
            miss.append("нет графика")
        if not v.get("market_msg"):
            miss.append("нет рыночной цены (придёт после 10:00)")
        if not v.get("photos_done"):
            miss.append("нет фото" + (" (придут после 10:00)" if k.startswith("mets-") else ""))
        if not v.get("vin"):
            miss.append("нет VIN — письма сложнее привязать")
        title = v["name"] if has_name(v) else f"лот {k}"
        if v.get("no_photos"):
            title += " (на площадке фото нет)"
        (bad if miss else ok).append(f"{'⚠️' if miss else '✅'} №{v['n']} {title}" + (": " + ", ".join(miss) if miss else ""))
    head = [f"🔎 Проверка «Моих лотов»: в работе {len(ok) + len(bad)}, всё на месте у {len(ok)}, завершённых {done}.", ""]
    tail = ["", "Письма проверяет скрипт Gmail: функция auditMail."]
    rows = bad + ok      # сначала проблемы; если не влезает — видно, сколько строк скрыто
    while rows and len("\n".join(head + rows + tail)) > 3900:
        rows = rows[:-1]
    hidden = len(bad) + len(ok) - len(rows)
    return "\n".join(head + rows + ([f"…ещё лотов: {hidden}"] if hidden else []) + tail)


def problems_text(st, skip=()):
    """Коротко — только то, что бот сам не починил (перешлите это сообщение разработчику).
    Не пишем об ожидаемом: рынок приходит с iMac, VIN и фото есть не у всех лотов."""
    rows = []
    for k, v in sorted(st.d["lots"].items(), key=lambda x: x[1]["n"]):
        if v.get("removed") or v.get("ended") or v["n"] in skip or v.get("no_sched_said"):
            continue
        new = (v.get("added") or "") > (now_msk() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")   # график ещё в пути
        if not v.get("sched") and not v.get("sched_msg") and not new:    # графика нет ни разу — считаем дни
            v["no_sched_days"] = v.get("no_sched_days", 0) + 1
            st.dirty = True
            if v["no_sched_days"] >= 3:   # три проверки подряд: площадка не отдаёт график — сказать один раз и не повторять
                r = tg("sendMessage", text=f"ℹ️ Лот №{v['n']}: за 3 дня не удалось получить график снижения цены с площадки "
                       "(возможно, это не публичное предложение или лот снят). Уведомлений о цене по нему не будет. "
                       "Удалить лот — кнопка «🗑 Удалить лот» на карточке.", **place(v))
                if r.get("ok"):
                    v.setdefault("msgs", []).append(r["result"]["message_id"])
                v["no_sched_said"] = True
                continue
        miss = [t for t, bad in (("темы", FORUM and not v.get("topic")), ("названия", not has_name(v)),
                                 ("графика", not v.get("sched_msg") and not new)) if bad]
        if miss:
            rows.append(f"№{v['n']} {k}: нет " + ", ".join(miss))
    if not rows:
        return ""
    return f"⚠️ Мои лоты — не починилось само ({len(rows)}):\n" + "\n".join(rows[:30])


# ---------------------------------------------------------------- команды
def channel_admins(st):
    """Администраторы канала «Мои лоты» (TORGI_FAV_CHAT_ID) + снимок, сохранённый при /link, чтобы доступ
    не пропал, если канал потом удалят. Это единственное, что попадает в постоянный список owners."""
    r = tg("getChatAdministrators", chat_id=CHAT)
    return {a["user"]["id"] for a in r.get("result", []) if not a["user"].get("is_bot")} | set(st.d.get("owners", []))


def admins(st):
    """Кто управляет ботом сейчас: админы канала (постоянно, через owners) + ТЕКУЩИЕ админы группы с темами,
    если она подключена — их права не сохраняются навсегда: разжаловали в группе — на следующей проверке
    доступ пропал сам собой, как и у editors. В owners (channel_admins) админы группы никогда не попадают."""
    ids = channel_admins(st)
    if FORUM:
        r = tg("getChatAdministrators", chat_id=FORUM)
        ids |= {a["user"]["id"] for a in r.get("result", []) if not a["user"].get("is_bot")}
    return ids


def create_lot(st, lid, name=None, vin=None, target=None, end=None, copy_from=None, note=""):
    """Новый лот: тема (если подключена группа) и карточка. График и фото придут при проверке."""
    url = canonical_url(lid)
    st.d["seq"] += 1
    n = st.d["seq"]
    name = name or url
    head = f"⭐ МОЙ ЛОТ №{n}" + (f" — моя цена {money(target)}" if target else "") + f"\n#лот{n}" + note
    draft = {"n": n, "name": name, "end": end}
    if FORUM and not make_topic(draft):
        st.d["seq"] -= 1
        return None
    where = {"chat_id": FORUM, "message_thread_id": draft["topic"]} if FORUM else {"chat_id": CHAT}
    head_id = None
    if copy_from:
        r = tg("copyMessage", from_chat_id=copy_from[0], message_id=copy_from[1], reply_markup=kb_main(n), **where)
        card = r.get("result", {}).get("message_id")
        if card:
            hr = tg("sendMessage", text=head + "\nГрафик, фото и письма по лоту придут сюда.", **{**where, "reply_to_message_id": card})
            head_id = hr.get("result", {}).get("message_id")
    else:
        r = tg("sendMessage", text=f"{head}\n{url}", reply_markup=kb_main(n), **where)
        card = r.get("result", {}).get("message_id")
    if not card:
        if draft.get("topic"):
            tg("deleteForumTopic", chat_id=FORUM, message_thread_id=draft["topic"])
        st.d["seq"] -= 1
        return None
    st.d["lots"][lid] = {"n": n, "url": url, "name": name, "vin": vin, "target": target, "target_own": bool(target), "card": card,
                         "added": now_msk().strftime("%Y-%m-%dT%H:%M"), "end": end, "sent": {},
                         "btn": 6, "head": head_id, "msgs": [],
                         "topic": draft.get("topic"), "title": draft.get("title")}
    st.dirty = True
    return n


# ---------------------------------------------------------------- самопроверка группы
def msg_exists(chat, mid):
    """Есть ли сообщение. editMessageLiveLocation ничего не меняет в обычных сообщениях."""
    r = tg("editMessageLiveLocation", chat_id=chat, message_id=mid, latitude="0", longitude="0")
    return "not found" not in r.get("description", "")


def card_text(v):
    name = v["name"] if has_name(v) else f"Лот №{v['n']}"
    return (f"⭐ МОЙ ЛОТ №{v['n']} — {name}" + (f"\nМоя цена: {money(v['target'])}" if v.get("target") else "")
            + f"\n#лот{v['n']}\n{v['url']}" + (f"\nVIN: {v['vin']}" if v.get("vin") else ""))


def heal(st):
    """Найти лоты, у которых в группе пропала тема или карточка, и восстановить их.
    График и фото после этого приходят заново при проверке; письма досылает скрипт Gmail."""
    if not FORUM:
        return []
    fixed = []
    for v in sorted(st.d["lots"].values(), key=lambda x: x["n"]):
        if v.get("removed") or v.get("ended") or not v.get("topic"):
            continue
        r = tg("sendChatAction", chat_id=FORUM, message_thread_id=v["topic"], action="typing")
        # sendChatAction на удалённую тему часто отвечает «ok» — верим и ошибкам отправки в эту тему
        if "thread not found" in r.get("description", "").lower() or v["topic"] in LOST_THREADS:
            topic_deleted(st, v)
            continue
        if msg_exists(FORUM, v["card"]):
            if v.get("market_msg") and not msg_exists(FORUM, v["market_msg"]):
                v["market_msg"] = None
                v["market_text"] = None
                st.dirty = True
            if v.get("fresh_msg") and not msg_exists(FORUM, v["fresh_msg"]):
                v["fresh_msg"] = None
                v["fresh_text"] = None
                st.dirty = True
            if v.get("vc_msg") and not msg_exists(FORUM, v["vc_msg"]):
                v["vc_msg"] = None
                v["vc_text"] = None
                st.dirty = True
            if v.get("sched_msg") and not msg_exists(FORUM, v["sched_msg"]):
                v["sched_msg"] = None           # пропал только график — придёт заново
                v["sched_text"] = None
                st.dirty = True
            continue
        c = tg("sendMessage", chat_id=FORUM, message_thread_id=v["topic"], text=card_text(v), reply_markup=kb_main(v["n"]))
        if "thread not found" in c.get("description", "").lower():     # тему удалили — лот больше не нужен
            topic_deleted(st, v)
            continue
        mid = c.get("result", {}).get("message_id")
        if not mid:
            log(f"лот №{v['n']}: карточка не восстановлена: {c.get('description')}")
            continue
        # фото могли уцелеть: заново отправляем, только если от прежних сообщений лота ничего нет
        for old in (v.get("sched_msg"), v.get("market_msg"), v.get("fresh_msg"), v.get("vc_msg")):   # график, рынок и проверка VIN заменятся новыми
            if old:
                tg("deleteMessage", chat_id=FORUM, message_id=old)
        alive = [m for m in (v.get("msgs") or []) if m not in (v.get("sched_msg"), v.get("market_msg"), v.get("fresh_msg"), v.get("vc_msg")) and msg_exists(FORUM, m)]
        if not alive:
            v.update({"photos_done": False, "no_photos": False, "files_done": False})
        v.update({"card": mid, "head": None, "msgs": alive, "sched_msg": None, "sched_text": None,
                  "market_msg": None, "market_text": None, "fresh_msg": None, "fresh_text": None, "vc_msg": None, "vc_text": None})
        fixed.append(v["n"])
        st.dirty = True
        time.sleep(3)
    if fixed:
        DIRECT.clear()
        log(f"восстановлены карточки лотов: {fixed}")
        tg("sendMessage", chat_id=FORUM, text=f"♻️ Восстановлены пропавшие карточки лотов: {', '.join('№' + str(n) for n in fixed)}. "
           "График и фото придут в темы в течение нескольких минут (лоты МЭТС — после 10:00).")
    return fixed


# ---------------------------------------------------------------- лоты из писем
MAIL_URL = re.sub(r"\s+", "", os.environ.get("TORGI_MAIL_URL", ""))   # веб-адрес скрипта Gmail: номера лотов из писем
REF = re.compile(r"(cdt-[0-9]{1,12}|mets-[0-9]{1,12}-[0-9]{1,12}|tg-[0-9]{1,12}|tgtrade-[0-9]{1,12}|vin-[A-HJ-NPR-Z0-9]{17})")
ACTIVE_FILE = None     # inbox/torgi/active.json от iMac: все лоты площадок с VIN
_ref_failed = set()
AUTO_LOTS_PER_DAY = 20   # не больше стольких тем в день создаётся автоматически по письмам


def resolve_ref(st, ref):
    """Номер из письма → номер лота. У ТоргГрупп в письме номер торгов — лот берём со страницы торгов."""
    if ref.startswith("vin-"):          # в письме только VIN — ищем лот среди всех лотов площадок
        vin = ref[4:]
        # VIN должен указывать ровно на один лот: машину, выставленную повторно, по VIN не угадываем
        known = [k for k, v in st.d["lots"].items() if v.get("vin") == vin]
        if known:
            return (known[0] if len(known) == 1 else None), None
        try:
            act = json.loads(ACTIVE_FILE.read_text()).get("lots", {}) if ACTIVE_FILE and ACTIVE_FILE.exists() else {}
        except ValueError:
            act = {}
        found = [k for k, v in act.items() if v.get("vin") == vin and REF.fullmatch(k)]
        return (found[0] if len(found) == 1 else None), None
    if not ref.startswith("tgtrade-"):
        return re.sub(r"[0-9]+", lambda m: str(int(m.group())), ref), None   # единый вид номера
    trade = str(int(ref[8:]))
    known = next((k for k, v in st.d["lots"].items() if str(v.get("trade")) == trade), None)
    if known:
        return known, trade
    r = requests.get(f"{tm.TG_BASE}/Trade/View/{trade}", headers={"User-Agent": tm.UA}, timeout=60)
    m = re.search(r"/TradeLot/View/([0-9]+)", r.text) if r.ok else None
    return (f"tg-{int(m.group(1))}", trade) if m else (None, trade)


def poll_mail_refs(st):
    """Спросить у скрипта Gmail, по каким лотам пришли письма, и создать для них темы."""
    if not re.fullmatch(r"https://script\.google\.com/[\w./-]+/exec\?key=[\w-]+", MAIL_URL):
        return False          # адрес не задан или неверного вида — обращаться некуда
    try:
        refs = requests.get(MAIL_URL, timeout=60).json().get("refs", [])
    except (requests.RequestException, ValueError) as e:
        log(f"скрипт Gmail не ответил: {type(e).__name__}")
        return False
    created = False
    for ref in refs[:5]:
        if not (isinstance(ref, str) and REF.fullmatch(ref)) or ref in _ref_failed:
            continue
        try:
            lid, trade = resolve_ref(st, ref)
        except (requests.RequestException, ValueError):
            continue
        if not lid:
            _ref_failed.add(ref)
            log(f"письмо: лот {ref} не найден на площадке")
            continue
        if lid in st.d["lots"]:         # уже есть или удалён владельцем — заново не создаём
            continue
        today = now_msk().strftime("%Y-%m-%d")
        if st.d.get("auto_day") != today:
            st.d["auto_day"], st.d["auto_count"] = today, 0
        if st.d["auto_count"] >= AUTO_LOTS_PER_DAY:
            log("лимит автоматических лотов за день исчерпан")
            break
        info = direct_info(lid, {})
        if not lid.startswith("mets-") and not info.get("schedule"):   # лота нет на площадке — тему не создаём
            _ref_failed.add(ref)
            log(f"письмо: {lid} не подтвердился на площадке")
            continue
        ends = [parse_dt(r[1]) for r in info.get("schedule") or [] if parse_dt(r[1])]
        if ends and max(ends) <= now_msk():      # торги уже закончились — тема не нужна, письмо уйдёт в общую тему
            _ref_failed.add(ref)
            log(f"письмо: торги по {lid} уже закончились, тему не создаю")
            continue
        n = create_lot(st, lid, info.get("name"), info.get("vin"), note="\n📩 Создан автоматически по письму.")
        if not n:
            _ref_failed.add(ref)
            continue
        st.d["lots"][lid]["trade"] = trade or info.get("trade")
        st.d["auto_count"] += 1
        log(f"лот №{n} создан по письму: {lid}")
        created = True
    return created


def is_editor(st, who):
    """Имя из EDITORS привязывается к номеру пользователя при первом обращении: дальше доступ
    определяет номер. Смена имени доступ не отнимает, а занявший чужое имя доступа не получит."""
    uid = who.get("id")
    if uid is None:
        return False
    pinned = st.d.setdefault("editors", {})
    for stale in [k for k in pinned if k not in EDITORS]:   # убрали из списка — доступ пропадает
        pinned.pop(stale)
        st.dirty = True
    if uid in pinned.values():
        return True
    name = (who.get("username") or "").lower()
    if name not in EDITORS or name in pinned:
        return False
    pinned[name] = uid
    st.dirty = True
    return True


_scan_map = {}


def scan_etp_map():
    """Номер лота Сканлота → наш номер на исходной площадке (каталог от 20.12.2026, scan_etp.json)."""
    if not _scan_map:
        try:
            raw = json.loads((Path(__file__).parent / "scan_etp.json").read_text())
            _scan_map.update({k: x for k, x in raw.items() if isinstance(x, str) and FAV_KEY.fullmatch(x)})
        except (OSError, ValueError, AttributeError):
            _scan_map["-"] = ""
    return _scan_map


def leave_scanlot(st):
    """Лоты, добавленные через Сканлот, вести по исходной площадке: Сканлот нас больше не пускает."""
    lots = st.d["lots"]
    for lid in [k for k, v in lots.items() if k.startswith("scan-") and not v.get("removed") and not v.get("ended")]:
        new = scan_etp_map().get(lid[5:])
        if not new or new in lots:
            continue
        v = lots.pop(lid)
        lots[new] = v
        v.update(url=canonical_url(new), scan=lid[5:], tried=False)
        for k in ("no_sched_days", "no_sched_said", "st_at"):
            v.pop(k, None)
        if not v.get("photos_done") or v.get("no_photos"):
            v.update(photos_done=False, no_photos=False)
        if v.get("card"):
            tg("editMessageText", chat_id=home(v), message_id=v["card"], text=card_text(v), reply_markup=kb_main(v["n"]))
        st.dirty = True
        log(f"лот №{v['n']}: {lid} → {new}")


def scan_to_etp(lid):
    """Сканлот — агрегатор: если лот выставлен на площадке, которую мы читаем сами, ведём его по ней
    (там заявки, статус и файлы); иначе — по странице Сканлота."""
    if not lid.startswith("scan-"):
        return lid
    known = scan_etp_map().get(lid[5:])      # сохранено, пока Сканлот был доступен
    if known:
        return known
    try:
        r = requests.get(canonical_url(lid), headers={"User-Agent": tm.UA}, timeout=30)
        etp = (re.search(r'<a href="(https://[^"]+)" class="btn btn-primary"', r.text) or [None, ""])[1] if r.ok else ""
    except requests.RequestException:
        etp = ""
    return lot_id(html.unescape(etp)) or lid


def canonical_url(lid):
    """Ссылка на лот собирается из его номера, а не берётся из присланного текста."""
    if lid.startswith("cdt-"):
        return f"https://torgi.cdtrf.ru/trades/{lid[4:]}"
    if lid.startswith("mets-"):
        return f"https://m-ets.ru/{lid[5:]}"
    if lid.startswith("profit-"):
        return tm.PROFIT_BASE + tm.profit_path(lid)
    if lid.startswith("nis-"):
        trade, lot = lid[4:].split("-")
        return f"{tm.NIS_BASE}/trade_view.php?trade_nid={trade}#lot{lot}"
    if lid.startswith("scan-"):     # сайт сам перенаправит на адрес с маркой и моделью
        return f"{tm.SCAN_BASE}/torgi/auto/car/lot/{lid[5:]}/"
    if tm.itender_url(lid):         # АрбБитЛот, Южная ЭТП
        return tm.itender_url(lid)
    if lid.startswith("apro-"):
        return f"{tm.APRO_BASE}/TradeLot/View/{lid[5:]}"
    return f"https://bankrot.torggroup.org/TradeLot/View/{lid[3:]}"


def handle(st, msg, allowed):
    user = msg.get("from", {}).get("id")
    chat = msg["chat"]["id"]
    if msg["chat"].get("type") != "private":
        if re.match(r"/link(@\w+)?\s*$", msg.get("text") or ""):
            if user not in allowed:
                tg("sendMessage", chat_id=chat, text="Подключить группу может только администратор канала «Мои лоты».")
            elif not msg["chat"].get("is_forum"):
                tg("sendMessage", chat_id=chat, text="В этой группе не включены темы: настройки группы → «Темы».")
            else:
                link_forum(st, chat, allowed)
            return
        thread = msg.get("message_thread_id")
        v = next((x for x in st.d["lots"].values() if FORUM and str(chat) == str(FORUM) and thread
                  and x.get("topic") == thread and not x.get("removed")), None)
        text = (msg.get("text") or "").strip()
        reset = re.fullmatch(r"(?:сбросить|убрать|без)\s+(?:мою\s+)?цен\w*", text, re.I)
        price = parse_money(text)
        vin = clean_vin(text) if len(text) <= 30 else None
        if v and vin:                    # VIN, написанный в теме лота, — VIN лота
            tg("sendMessage", chat_id=chat, message_thread_id=thread, reply_to_message_id=msg["message_id"],
               allow_sending_without_reply="true",
               text=set_vin(st, v, vin) if user in allowed else "VIN может вписать только владелец.")
            return
        if v and (price or reset):       # сумма, написанная в теме лота, — ваша цена
            if user not in allowed:
                tg("sendMessage", chat_id=chat, message_thread_id=thread, text="Цену может менять только владелец.")
                return
            log(f"лот №{v['n']}: своя цена {price} (сообщение в теме)")
            tg("sendMessage", chat_id=chat, message_thread_id=thread, text=set_target(st, v, price),
               reply_to_message_id=msg["message_id"], allow_sending_without_reply="true")
        return
    owner = user in allowed
    if not owner and not is_editor(st, msg.get("from", {})):
        tg("sendMessage", chat_id=chat, text="У вас нет доступа к этому боту.")
        return
    text = msg.get("text") or msg.get("caption") or ""
    ents = (msg.get("entities") or []) + (msg.get("caption_entities") or [])
    urls = [e.get("url") for e in ents if e.get("url")] + re.findall(r"https?://\S+", text)
    lots = st.d["lots"]

    if re.match(r"/(выписка|soon)\b", text):
        soon_digest(st, now_msk(), chat=chat)
        return
    if re.match(r"/(check|проверка)\b", text):
        DIRECT.clear()
        heal(st)
        st.d["want_check"] = chat
        st.dirty = True
        tg("sendMessage", chat_id=chat, text="Проверяю лоты, это займёт минуту…")
        return
    if text.startswith("/start") or text.startswith("/help"):
        tg("sendMessage", chat_id=chat, text=__doc__.split("Уведомления")[0].split("Как пользоваться")[1].strip())
        return
    m = re.match(r"/хочу(?:@\w+)?\s*(.*)", text, re.I | re.S)
    if m:
        req = m.group(1).strip()[:120]
        q = wants.parse(req) if req else None
        if not q:
            tg("sendMessage", chat_id=chat, text="Напишите марку и условия, например:\n/хочу BMW 2017-2022 3.0 дизель до 2 млн\n"
                                                  "/хочу Toyota Camry от 2018 автомат в районе 1,5 млн")
            return
        mine = [w for w in st.d.setdefault("wants", []) if w["uid"] == user]
        if len(mine) >= WANTS_PER_USER:
            tg("sendMessage", chat_id=chat, text=f"У вас уже {WANTS_PER_USER} запросов — уберите лишний: /хотелки, /нехочу <номер>.")
            return
        st.d["want_seq"] = st.d.get("want_seq", 0) + 1
        st.d["wants"].append({"id": st.d["want_seq"], "uid": user, "text": req, "q": q, "seen": []})
        st.dirty = True
        tg("sendMessage", chat_id=chat, text=f"🎯 Запрос №{st.d['want_seq']}: {wants.describe(q)}\n"
                                              "Ищу на ЦДТ, МЭТС, НИС, Профите, АрбБитЛот, Южной ЭТП, АукционПРО и площадках ScanLot (ТоргГрупп, Альфалот и др.). "
                                              "Битые и проблемные лоты пропускаю. Сейчас пришлю список одним сообщением и буду его дополнять "
                                              "после каждого сбора (раз в день): новые лоты — сверху с 🆕, закончившиеся убираю.")
        st.d["wants_now"] = True
        return
    if re.match(r"/хотелки\b", text):
        mine = [w for w in st.d.get("wants", []) if w["uid"] == user]
        if not mine:
            tg("sendMessage", chat_id=chat, text="Запросов нет. Пример: /хочу BMW 2017-2022 3.0 дизель до 2 млн")
            return
        tg("sendMessage", chat_id=chat, reply_markup=kb(*[[(f"📋 Показать список №{w['id']}", f"wshow:{w['id']}")] for w in mine]),
           text="\n".join(f"№{w['id']}: {wants.describe(w['q'])} (в списке {len(w.get('items') or {})})" for w in mine)
           + "\n\nУбрать запрос: /нехочу <номер>")
        return
    m = re.match(r"/нехочу\s+(\d+)", text)
    if m:
        before = len(st.d.get("wants", []))
        for w in st.d.get("wants", []):
            if w["uid"] == user and w["id"] == int(m.group(1)):
                drop_want_msgs(w, f"🗑 Запрос №{w['id']} убран")
        st.d["wants"] = [w for w in st.d.get("wants", []) if not (w["uid"] == user and w["id"] == int(m.group(1)))]
        st.dirty = True
        tg("sendMessage", chat_id=chat, text="Запрос убран." if len(st.d["wants"]) < before else "Нет такого запроса. /хотелки — ваши запросы.")
        return
    m = re.match(r"/(?:vin|вин)(?:@\w+)?\s+(\d+)\s+(.+)", text, re.I)
    if m or re.match(r"/(?:vin|вин)\b", text, re.I):
        if not owner:                # смена VIN сбрасывает оплаченный отчёт — как /цена и /убрать, только владелец
            tg("sendMessage", chat_id=chat, text="Вписать VIN может только владелец.")
            return
        v = next((x for x in lots.values() if m and x.get("n") == int(m.group(1)) and not x.get("removed")), None)
        vin = clean_vin(m.group(2)) if m else None
        tg("sendMessage", chat_id=chat, text=set_vin(st, v, vin) if v and vin else
           "Нет лота с таким номером. /список — номера." if m and not v else
           "Так: /vin <номер лота> <VIN> — VIN из 17 знаков (латиница и цифры, без I, O, Q).")
        return
    if text.startswith("/список"):
        act = [(v["n"], k, v) for k, v in lots.items() if not v.get("ended")]
        if not act:
            tg("sendMessage", chat_id=chat, text="Список пуст.")
            return
        lines = [f"№{n} {v.get('name', k)} — до {v.get('end') or '?'}"
                 + (f", ваша цена {money(v['target'])}" if v.get("target") else "") for n, k, v in sorted(act)]
        tg("sendMessage", chat_id=chat, text="\n".join(lines))
        return
    m = re.match(r"/(убрать|цена)\s+(\d+)(?:\s+(.+))?", text, re.I)
    if m and not owner:
        tg("sendMessage", chat_id=chat, text="Удалять лоты и менять цену может только владелец. Вы можете добавлять лоты.")
        return
    if m:
        key = next((k for k, v in lots.items() if v.get("n") == int(m.group(2))), None)
        if not key:
            tg("sendMessage", chat_id=chat, text="Нет лота с таким номером. /список — номера.")
            return
        if m.group(1).lower() == "убрать":
            remove_lot(st, key)
            tg("sendMessage", chat_id=chat, text=f"№{m.group(2)} удалён из канала. Письма по нему исчезнут в течение 15 минут.")
        else:
            res = set_target(st, lots[key], parse_money(m.group(3) or "") or int(re.sub(r"\D", "", m.group(3) or "0")) or None)
            tg("sendMessage", chat_id=chat, text=f"№{m.group(2)}: {res}")
        st.dirty = True
        return

    lid = next((lot_id(u) for u in urls if lot_id(u)), None)
    if not lid:
        if parse_money(text):
            tg("sendMessage", chat_id=chat, text="Чтобы задать свою цену лоту: нажмите кнопку с ценой под графиком в теме лота, "
               "или напишите сумму прямо в теме лота, или здесь: /цена <номер лота> <сумма>.")
            return
        tg("sendMessage", chat_id=chat, text="Не нашёл ссылку на лот (ЦДТ, МЭТС, ТоргГрупп, Профит, НИС, Сканлот, АрбБитЛот, Южная ЭТП, АукционПРО). "
           "Перешлите пост из канала или пришлите ссылку.")
        return
    lid = scan_to_etp(lid)
    url = canonical_url(lid)
    forwarded = bool(msg.get("forward_origin") or msg.get("forward_from_chat"))
    target = None if forwarded else typed_price(text)
    if lid in lots and lots[lid].get("removed") and not owner:
        tg("sendMessage", chat_id=chat, text="Этот лот удалён владельцем. Вернуть его может только владелец.")
        return
    if lid in lots and not lots[lid].get("removed"):
        if target and not owner:
            tg("sendMessage", chat_id=chat, text=f"Уже в «Моих лотах» (№{lots[lid]['n']}). Цену может менять только владелец.")
            return
        if target:
            set_target(st, lots[lid], target)
        tg("sendMessage", chat_id=chat, text=f"Уже в «Моих лотах» (№{lots[lid]['n']})" + (f", цена обновлена: {money(target)}" if target else "."))
        return

    name = (re.search(r"🔨 ([^\n]+)", text) or [None, ""])[1] or url
    vin = (re.search(r"VIN[:\s-]*([A-HJ-NPR-Z0-9]{17})", text, re.I) or [None, None])[1]
    end = None
    em = re.search(r"(?:Приём заявок до|подать до)[:\s]*(\d\d\.\d\d\.\d{4}(?: \d\d:\d\d)?)", text)
    if em:
        e = parse_dt(em.group(1))
        if e and len(em.group(1)) == 10:
            e = e.replace(hour=23, minute=59)
        end = e.strftime("%Y-%m-%dT%H:%M") if e else None
    n = create_lot(st, lid, name, vin, target, end, (chat, msg["message_id"]) if forwarded else None)
    if not n:
        tg("sendMessage", chat_id=chat, text="Не удалось создать тему или карточку — проверьте права бота в группе.")
        return
    tg("sendMessage", chat_id=chat, text=f"✅ Добавлено: №{n} {name}"
       + (f", ваша цена {money(target)}" if target else "") + "."
       + ("" if target else "\nВашу цену поставлю сам, когда придёт график: 3-я с конца.") + "\nГрафик и фото придут в течение нескольких минут (лоты МЭТС — после 10:00).")


# ---------------------------------------------------------------- график и фото
# площадки, которые не публикуют число заявок: пишем это прямо, чтобы молчание не выглядело как «заявок нет»
NO_REQ_SITES = {"torgibankrot.ru": "8 (800) 333-70-92", "au-pro.ru": ""}


def no_req_text(v, short=False):
    """«Число заявок площадка не показывает» (и куда звонить) — или пустая строка для остальных площадок."""
    site = next((s for s in NO_REQ_SITES if f"//{s}/" in (v.get("url") or "")), None)
    if not site or isinstance(v.get("requests"), int):
        return ""
    if short:
        return "📭 число заявок площадка не показывает"
    phone = NO_REQ_SITES[site]
    num = f", торги №{v['trade']}" if v.get("trade") else ""
    return "📭 Число заявок площадка не показывает" + (f". Узнать: {phone}{num}" if phone else " — уточняйте у организатора")


def schedule_text(v, sched, now, req):
    """График снижения цены: прошедшие периоды, текущий (▶️), будущие, минимум."""
    rows = sorted(sched, key=lambda r: parse_dt(r[0]))
    mn = min(r[2] for r in rows)
    name = v.get("name") if not str(v.get("name", "")).startswith("http") else ""
    lines = [f"📊 <b>График снижения цены — лот №{v['n']}</b>" + (f"\n{html.escape(name)}" if name else ""), ""]
    body, cur = [], None
    for r in rows:
        a, b = parse_dt(r[0]), parse_dt(r[1])
        active = a <= now < b
        mark = "▶️" if active else "✔️" if b <= now else "  "
        body.append(f"{mark} {a:%d.%m}–{b:%d.%m}  {int(round(r[2])):>10,} ₽".replace(",", " "))
        if active:
            cur = r
    lines.append("<pre>" + "\n".join(body) + "</pre>")
    if isinstance(v.get("mileage"), int):
        lines.append(f"🛣 Пробег: {v['mileage']:,} км".replace(",", " "))
    if cur:
        lines.append(f"Сейчас: <b>{money(cur[2])}</b> до {cur[1]}")
    lines.append(f"Минимальная: <b>{money(mn)}</b>, приём заявок до {max(parse_dt(r[1]) for r in rows):%d.%m.%Y %H:%M}")
    dep = next((r[3] for r in reversed(rows) if len(r) > 3 and r[3]), None)
    if dep:
        lines.append(f"Задаток на минимальной цене: {money(dep)}")
    if v.get("target"):
        hit = next((r for r in rows if r[2] <= v["target"]), None)
        lines.append(f"🎯 Ваша цена {money(v['target'])}: " + (f"с {parse_dt(hit[0]):%d.%m.%Y}" if hit else "по графику не достигается"))
        if v.get("target_auto"):
            lines.append("Поставлена автоматически: " + ("3-я с конца" if len({r[2] for r in rows}) > tm.BUY_STEP_FROM_END else "последняя")
                         + ". Другая — кнопкой ниже.")
    if isinstance(req, int):
        lines.append("📭 Заявок нет" if req == 0 else f"📨 Заявок: {req}")
    elif no_req_text(v):
        lines.append(html.escape(no_req_text(v)))
    return "\n".join(lines)


def update_schedule(st, v, sched, now, req):
    """Одно сообщение с графиком на лот: создаётся один раз, дальше обновляется."""
    auto_target(st, v, sched)
    text = schedule_text(v, sched, now, req)
    markup = kb_sched(v, sched, now)
    if v.get("sched_text") == text and v.get("sched_kb") == markup:
        return
    extra = {"reply_markup": markup} if markup else {}
    if v.get("sched_msg"):
        r = tg("editMessageText", chat_id=home(v), message_id=v["sched_msg"], text=text, parse_mode="HTML", **extra)
        if not r.get("ok") and "not modified" not in r.get("description", ""):
            log(f"график лота №{v['n']}: {r.get('description')}")
            return
    else:
        r = tg("sendMessage", text=text, parse_mode="HTML", disable_notification="true", **extra, **place(v))
        if not r.get("ok"):
            log(f"график лота №{v['n']}: {r.get('description')}")
            return
        v["sched_msg"] = r["result"]["message_id"]
        v.setdefault("msgs", []).append(v["sched_msg"])
    v["sched_text"] = text
    v["sched_kb"] = markup
    st.dirty = True


def market_text(v, mk, sched, now):
    """Сообщение о рыночной цене: Дром, Авто.ру, средняя и выгода к цене лота."""
    lines = [f"📈 <b>Рыночная цена — лот №{v['n']}</b>", ""]
    if mk.get("drom"):
        d = mk["drom"]
        lines.append(f"Дром: ~{money(d['price'])} (медиана {d['n']} объявл." + (f", похожие: {html.escape(d['matched'])}" if d.get("matched") else "") + ")")
    else:
        lines.append("Дром: нет данных")
    if mk.get("autoru"):
        a = mk["autoru"]
        lines.append(f"Авто.ру: ~{money(a['price'])} (медиана {a['n']} объявл.)")
        if a.get("estimate"):
            lines.append(f"Оценка Авто.ру: ~{money(a['estimate'])}")
    else:
        lines.append("Авто.ру: нет данных")
    avg = mk.get("avg")
    if avg:
        lines += ["", f"<b>Среднерыночная: ~{money(avg)}</b>"]
        if (mk.get("spread") or 0) > 30:
            lines.append(f"⚠️ Дром и Авто.ру расходятся на {int(mk['spread'])}% — проверьте вручную")
    if avg and sched:
        mn = min(r[2] for r in sched)
        cur = next((r for r in sched if parse_dt(r[0]) <= now < parse_dt(r[1])), None)
        if cur:
            lines.append(f"Цена сейчас {money(cur[2])}: ниже рынка на {round((1 - cur[2] / avg) * 100)}%")
        lines.append(f"Минимальная {money(mn)}: ниже рынка на {round((1 - mn / avg) * 100)}%")
    lines += ["", "Рынок — объявления той же модели и года по всей России, состояние машины не учитывается."]
    return "\n".join(lines)


def update_market(st, v, mk, sched, now):
    """Одно сообщение о рынке на лот: создаётся один раз, дальше обновляется."""
    text = market_text(v, mk, sched, now)
    if v.get("market_text") == text:
        return
    if v.get("market_msg"):
        r = tg("editMessageText", chat_id=home(v), message_id=v["market_msg"], text=text, parse_mode="HTML",
               disable_web_page_preview="true")
        if not r.get("ok") and "not modified" not in r.get("description", ""):
            log(f"рынок лота №{v['n']}: {r.get('description')}")
            if "not found" in r.get("description", ""):
                v["market_msg"] = None      # сообщение удалили — создадим заново при следующей проверке
                v["market_text"] = None
                st.dirty = True
            return
    else:
        r = tg("sendMessage", text=text, parse_mode="HTML", disable_notification="true",
               disable_web_page_preview="true", **place(v))
        if not r.get("ok"):
            log(f"рынок лота №{v['n']}: {r.get('description')}")
            return
        v["market_msg"] = r["result"]["message_id"]
        v.setdefault("msgs", []).append(v["market_msg"])
    v["market_text"] = text
    st.dirty = True


def drop_vincheck(st, v):
    tg("deleteMessage", chat_id=home(v), message_id=v["vc_msg"])
    v["msgs"] = [m for m in (v.get("msgs") or []) if m != v["vc_msg"]]
    v["vc_msg"] = None
    v["vc_text"] = None
    st.dirty = True


def update_vincheck(st, lid, v, res):
    """Одно сообщение «Проверка по VIN» на лот: создаётся один раз, дальше обновляется, если что-то изменилось."""
    if res.get("vin") and v.get("vin") and res["vin"] != v["vin"]:
        return                      # проверка по другому VIN (VIN в лоте поправили) — ждём свежую
    text = vin_check.text({**v, "_lid": lid}, res)
    if v.get("vc_text") == text:
        return
    if v.get("vc_msg"):
        r = tg("editMessageText", chat_id=home(v), message_id=v["vc_msg"], text=text, parse_mode="HTML",
               disable_web_page_preview="true")
        if not r.get("ok") and "not modified" not in r.get("description", ""):
            log(f"проверка VIN лота №{v['n']}: {r.get('description')}")
            if "not found" in r.get("description", ""):
                v["vc_msg"] = None
                v["vc_text"] = None
                st.dirty = True
            return
    else:
        r = tg("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview="true", **place(v))
        if not r.get("ok"):
            log(f"проверка VIN лота №{v['n']}: {r.get('description')}")
            return
        v["vc_msg"] = r["result"]["message_id"]
        v.setdefault("msgs", []).append(v["vc_msg"])
    v["vc_text"] = text
    st.dirty = True


AVC_PER_DAY = 10       # предел платных отчётов в сутки (~75 ₽, до 90 ₽ каждый) — защита от случайных нажатий


WANTS_PER_USER = 10
WANT_FILES = ("torgi", "torgi_nis", "torgi_scan")   # inbox/<папка>/active.json — все лоты площадок от iMac


def drop_want_msgs(w, stub):
    """Убрать из лички прежний список и уведомление. Старше 48 часов Telegram удалить не даёт — остаётся пометка."""
    for key in ("msg", "news"):
        mid = w.pop(key, None)
        if mid and not tg("deleteMessage", chat_id=w["uid"], message_id=mid).get("ok"):
            tg("editMessageText", chat_id=w["uid"], message_id=mid, text=stub, reply_markup='{"inline_keyboard":[]}')
    w.pop("shown", None)


def show_want(st, w):
    """Показать список по запросу: дополнить прежнее сообщение или, если его нет, прислать новое."""
    now = now_msk()
    last = wants.pages(w) - 1
    page = w["page"] = min(max(int(w.get("page") or 0), 0), last)
    mine, add = {}, []
    for i, lid, lot in wants.page_items(w, page, now):
        # лот Сканлота, выставленный на знакомой площадке, — сразу её номером (там заявки и статус)
        fav = lot_id(lot.get("etp_url")) or (lid if FAV_KEY.fullmatch(lid) else None)
        v = st.d["lots"].get(fav) if fav else None
        if v and not v.get("removed"):
            mine[lid] = v["n"]
        elif fav:
            add.append((f"⭐ {i}", f"wadd:{fav}"))
    rows = [add[i:i + 5] for i in range(0, len(add), 5)]
    if last:
        rows.append([("◀️", f"wpg:{w['id']}:{(page - 1) % (last + 1)}"), (f"{page + 1} из {last + 1}", f"wpg:{w['id']}:{page}"),
                     ("▶️", f"wpg:{w['id']}:{(page + 1) % (last + 1)}")])
    text = wants.list_text(w, page, now, mine, st.d.get("wants_warn", ""))
    if add:
        text += "\n\n⭐ с номером — добавить лот в «Мои лоты»"
    markup = kb(*rows)
    shown = hashlib.sha1((text + markup).encode()).hexdigest()
    if w.get("msg") and w.get("shown") == shown:
        return True
    st.dirty = True
    args = dict(chat_id=w["uid"], text=text, parse_mode="HTML", disable_web_page_preview="true", reply_markup=markup)
    if w.get("msg"):
        r = tg("editMessageText", message_id=w["msg"], **args)
        d = str(r.get("description")).lower()
        if r.get("ok") or "not modified" in d:
            w["shown"] = shown
            return True
        if "not found" not in d and "can't be edited" not in d:     # временный сбой — попробуем в следующий раз
            log(f"запрос №{w['id']}: список не обновился ({r.get('description')})")
            return False
    r = tg("sendMessage", **args)
    if not r.get("ok"):
        log(f"запрос №{w['id']}: список не отправился ({r.get('description')})")
        return False
    w["msg"], w["shown"] = r["result"]["message_id"], shown
    return True


def wants_round(st, inbox, allowed):
    """Запросы «/хочу»: у каждого один список в личке автора. Новые лоты дописываются (и приходит короткое
    уведомление), закончившиеся убираются. Запросы тех, у кого доступа больше нет (не администратор
    и не редактор), удаляются — находки им не уходят."""
    if st.d.pop("wants_now", None):
        st.dirty = True
    if not st.d.get("wants"):
        return
    editors = {k: v for k, v in st.d.get("editors", {}).items() if k in EDITORS}
    keep = [w for w in st.d["wants"] if w["uid"] in allowed or w["uid"] in editors.values()]
    if len(keep) != len(st.d["wants"]):
        log(f"поиск по запросам: убрано запросов без доступа {len(st.d['wants']) - len(keep)}")
        st.d["wants"] = keep
        st.dirty = True
    lots, ok, unknown, asof, bad = {}, set(), set(), "", False
    for folder in WANT_FILES:
        f = inbox / folder / "active.json"
        try:
            data = json.loads(f.read_text()) if f.exists() else {}
        except ValueError:
            log(f"поиск по запросам: {folder}/active.json не читается")
            data = {}
        if not data.get("lots"):
            bad = bad or folder == "torgi_scan"
        lots.update(data.get("lots") or {})
        ok |= set(data.get("sources_ok") or [])
        unknown |= set(data.get("unknown") or [])
        asof = max(asof, str(data.get("created") or ""))
    warn = "Сканлот сейчас не отвечает: новые лоты ТоргГрупп, Альфалот и др. пока не добавляются" if bad else ""
    if st.d.get("wants_warn", "") != warn:
        st.d["wants_warn"] = warn
        st.dirty = True
    now = now_msk()
    for w in st.d["wants"]:
        w["q"] = wants.parse(w["text"]) or w["q"]      # запросы, разобранные прежней версией, — по новым правилам
        old, seen = w.get("items") or {}, set(w["seen"])
        first_time = "items" not in w and not seen     # только что созданный запрос: весь список — не «новые»
        items = {}
        for lid, lot in {**old, **lots}.items():
            if lid not in lots and lot.get("source") in ok and lid not in unknown:
                continue                               # площадка ответила, а лота нет — снят
            notes = wants.match(w["q"], lot, now)
            if notes is None:
                continue
            first = old[lid].get("first", "") if lid in old else "" if first_time or lid in seen else now.strftime("%Y-%m-%dT%H:%M")
            items[lid] = {**{k: x for k, x in lot.items() if x not in (None, "", False) and k not in ("km", "first", "notes")},
                          **({"notes": notes} if notes else {}), **({"first": first} if first else {})}
        # одна машина и на своей площадке, и на Сканлоте — оставить площадку
        vins = {x["vin"] for lid, x in items.items() if x.get("vin") and not lid.startswith("scan-")}
        items = {lid: x for lid, x in items.items() if not (lid.startswith("scan-") and x.get("vin") in vins)}
        known = {x["vin"] for x in old.values() if x.get("vin")}
        fresh = [x for lid, x in items.items() if lid not in old and x.get("first") and x.get("vin") not in known]
        if items != w.get("items") or (asof and w.get("asof") != asof):
            w["items"], w["asof"] = items, asof
            st.dirty = True
        had = bool(w.get("msg"))
        if fresh:
            w["page"] = 0                              # новые лоты — вверху первой страницы
        if not show_want(st, w):
            w["items"] = {k: x for k, x in items.items() if x not in fresh}    # не дошло — сообщим в следующий раз
            continue
        added = [lid for lid in items if lid not in seen]
        if added:
            w["seen"] = (w["seen"] + added)[-1500:]
            st.dirty = True
        if fresh and had:                              # правка сообщения приходит без звука — короткое уведомление
            if w.get("news"):
                tg("deleteMessage", chat_id=w["uid"], message_id=w.pop("news"))
            r = tg("sendMessage", chat_id=w["uid"], text=wants.news_text(w, fresh), parse_mode="HTML",
                   disable_web_page_preview="true", reply_to_message_id=w["msg"], allow_sending_without_reply="true")
            if r.get("ok"):
                w["news"] = r["result"]["message_id"]
            st.dirty = True
            log(f"запрос №{w['id']}: в список добавлено {len(fresh)}")


def avc_one(st, v):
    """Платный отчёт avtovincod по кнопке. Готов сразу — PDF в тему лота; ДТП из ГИБДД ещё идут — заказ
    запоминается и опрашивается в avc_tick. Возвращает текст ошибки для темы лота или None."""
    if not avtovincod.token():
        return "Проверка по VIN не подключена (нет ключа avtovincod)."
    if not apipoint.VIN.fullmatch(v.get("vin") or ""):
        return "Проверка не выполнена: в лоте нет корректного VIN."
    if v.get("avc_wait"):
        return "Отчёт по этому лоту уже собирается — пришлю PDF сюда, как только ГИБДД ответит по ДТП."
    if v.get("ap_ok") and v.get("avc_id") and v.get("avc_vin") == v["vin"]:
        try:                     # отчёт уже оплачен — забрать его ещё раз бесплатно
            rep = avtovincod.poll(v["avc_id"])
        except (requests.RequestException, ValueError) as e:
            log(f"avtovincod лот №{v['n']}: прежний отчёт не забрался ({type(e).__name__})")
            rep = None
        if rep and rep.get("status") == "done":
            avc_finish(st, v, rep, again=True)
            return None
    day = now_msk().strftime("%Y-%m-%d")
    cnt = st.d.setdefault("avc_day", {})
    if cnt.get("date") != day:
        cnt.clear()
        cnt.update(date=day, n=0)
    if cnt["n"] >= AVC_PER_DAY:
        return f"Сегодня уже {AVC_PER_DAY} отчётов по VIN — это дневной предел, чтобы случайно не потратить деньги. Завтра можно снова."
    cnt["n"] += 1                # учесть до запроса: при сбое деньги могли списаться
    st.dirty = True
    st.save()
    try:
        # тот же ключ в тот же день — повторное нажатие после сбоя сети не оплачивается второй раз
        rep = avtovincod.order(v["vin"], key=f"lot{v['n']}-{v['vin']}-{day}")
    except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
        log(f"avtovincod лот №{v['n']}: {type(e).__name__}: {str(e)[:200]}")
        if isinstance(e, requests.Timeout):
            return "avtovincod.ru не ответил за 2 минуты. Нажмите кнопку ещё раз через несколько минут — второй раз за тот же день не спишут."
        if "INSUFFICIENT_BALANCE" in str(e) or "HTTP 402" in str(e):
            return "На счёте avtovincod.ru не хватает денег на отчёт. Пополните баланс в кабинете avtovincod.ru и нажмите ещё раз."
        code = re.search(r"HTTP (\d{3})", str(e))
        return (f"avtovincod.ru отказал (код {code.group(1)}). Причина записана в лог бота — сообщите, разберусь."
                if code else "avtovincod.ru не ответил — попробуйте нажать кнопку позже.")
    v.update(avc_id=rep["id"], avc_vin=v["vin"], ap_done=day)
    st.dirty = True
    if rep.get("status") == "running":
        v["avc_wait"] = {"since": time.time(), "next": time.time() + 60}
        r = tg("sendMessage", text=f"⏳ Отчёт по VIN для лота №{v['n']} заказан. Всё, кроме ДТП, уже собрано; "
                                   f"ДТП из ГИБДД приходят за 15–40 минут — пришлю PDF сюда.", **place(v))
        if r.get("ok"):
            v.setdefault("msgs", []).append(r["result"]["message_id"])
        log(f"avtovincod лот №{v['n']}: заказ {rep['id']}, ждём {', '.join(avtovincod.pending(rep))}")
        st.save()
        return None
    avc_finish(st, v, rep)
    return None


def avc_tick(st):
    """Заказанные отчёты: раз в минуту бесплатно спросить, готовы ли. Дольше WAIT_MIN не ждём —
    недоделанные разделы отменяются (их не спишут), отчёт уходит с пометкой."""
    for v in st.d["lots"].values():
        w = v.get("avc_wait")
        if not w or time.time() < w.get("next", 0):
            continue
        if v.get("removed"):
            v.pop("avc_wait", None)
            st.dirty = True
            continue
        late = time.time() - w.get("since", 0) > avtovincod.WAIT_MIN * 60
        try:
            rep = avtovincod.poll(v["avc_id"])
            if rep and rep.get("status") == "running" and late:
                avtovincod.cancel(v["avc_id"])
                rep = avtovincod.poll(v["avc_id"]) or rep
        except (requests.RequestException, ValueError) as e:
            w["next"] = time.time() + 120
            st.dirty = True
            log(f"avtovincod лот №{v['n']}: опрос не прошёл ({type(e).__name__})")
            if not late:
                continue
            rep = None
        if rep and rep.get("status") == "running" and not late:
            w["next"] = time.time() + 60
            st.dirty = True
            continue
        v.pop("avc_wait", None)
        st.dirty = True
        if not rep:
            tg("sendMessage", text=f"avtovincod.ru так и не отдал отчёт по лоту №{v['n']}. Нажмите «🔎 Отчёт по VIN» ещё раз.", **place(v))
            log(f"avtovincod лот №{v['n']}: отчёт потерян")
            continue
        avc_finish(st, v, rep)


def avc_finish(st, v, rep, again=False):
    """Готовый (или недоделанный по времени) отчёт → текст и PDF в тему лота."""
    try:
        f = avtovincod.facts(rep)
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        log(f"avtovincod лот №{v['n']}: неверный ответ ({type(e).__name__})")
        tg("sendMessage", text="avtovincod.ru прислал отчёт, который не удалось разобрать. Сообщите — разберусь.", **place(v))
        return
    if again:
        f["price"] = 0
    f["bids"] = v.get("vc_bids") or []
    if not f.get("leasing_known") and isinstance(v.get("vc_lease"), list):
        # раздел лизинга не ответил — берём бесплатную проверку Федресурса с iMac
        f["leasing_known"] = True
        f["leasing"] = [{"date": apipoint._isodate(x.get("date")),
                         "who": (x.get("who") or "?") + (" — договор прекращён" if str(x.get("type") or "").startswith("Stop") else ""),
                         "link": x.get("link") if str(x.get("link") or "").startswith("https://fedresurs.ru/") else None}
                        for x in v["vc_lease"]]
    failed = [k for k, s in f["sources"].items() if s != "ok"]
    if failed:
        log(f"avtovincod лот №{v['n']}: разделы без ответа: {', '.join(failed)}")
    if f.get("bad"):
        log(f"avtovincod лот №{v['n']}: не разобраны части: {', '.join(f['bad'])}")
    km = f.get("mileage")
    if km and not isinstance(v.get("mileage"), int):
        v["mileage"] = km
    if f.get("ip_numbers") or f.get("restrictions") is not None:
        v["ip_numbers"] = f.get("ip_numbers") or []     # для кнопки «Ограничения и залог»
        v["restr"] = f.get("restrictions")
    text = apipoint.text(v, f)
    pdf = None
    try:
        pdf = apipoint_pdf.build(v, f, v.get("url"))
    except Exception as e:  # noqa: BLE001 — без PDF отправим текстом
        log(f"avtovincod лот №{v['n']}: PDF не собрался ({type(e).__name__}: {str(e)[:100]})")
    r = {}
    if pdf:
        cap = text if len(text) <= 1024 else text[:text.rfind("\n", 0, 1000)] + "\n…подробно — в файле"
        r = tg("sendDocument", files={"document": (f"otchet_{v.get('vin')}.pdf", pdf, "application/pdf")},
               caption=cap, parse_mode="HTML", **place(v))
        if not r.get("ok"):
            log(f"avtovincod лот №{v['n']}: PDF не отправился: {r.get('description')}")
    if not r.get("ok"):
        r = tg("sendMessage", text=text, parse_mode="HTML", disable_web_page_preview="true", **place(v))
    if r.get("ok"):
        v.setdefault("msgs", []).append(r["result"]["message_id"])
        v["ap_ok"] = True
    else:
        log(f"avtovincod лот №{v['n']}: {r.get('description')}")
    st.dirty = True
    log(f"avtovincod лот №{v['n']}: готово, {avtovincod.dump(rep)}")
    st.save()


def restrict_links_text(v):
    """Бесплатная проверка на официальных сайтах: VIN и номера ИП копируются нажатием, ссылки — прямо на формы.
    Ссылка гибдд.рф/check/auto больше не работает (переадресует на главную госавтоинспекция.рф) — её нет."""
    e = html.escape
    vin = e(v.get("vin") or "")
    ips = v.get("ip_numbers") or []
    lines = [f"🔓 <b>Ограничения и залог — лот №{v['n']}</b>",
             f"VIN (нажмите, чтобы скопировать): <code>{vin}</code>", "",
             "1. <b>Залог</b> — <a href=\"https://www.reestr-zalogov.ru/search/index\">reestr-zalogov.ru</a>: "
             "вкладка «По информации о предмете залога» → «Транспортное средство» → вставить VIN → «Найти».", "",
             "2. <b>Запреты на регистрацию (ФССП)</b> — <a href=\"https://fssp.gov.ru/iss/ip\">fssp.gov.ru</a>: "
             "выбрать «Поиск по номеру ИП» и вставить номер исполнительного производства:"]
    if ips:
        lines += [f"   <code>{e(x)}</code>" for x in ips[:10]]
        lines.append("   Номера взяты из отчёта по VIN (запреты ГИБДД). Если долг закрыт, производство окончено "
                     "и запрет снимут; у банкротных лотов запреты снимает управляющий после торгов.")
    elif v.get("restr") is False:
        lines.append("   По отчёту VIN запретов на регистрацию нет — номеров ИП нет, проверять в ФССП нечего.")
    else:
        lines.append("   Номера ИП появятся после кнопки «🔎 Проверить по VIN» — они берутся из отчёта (запреты ГИБДД). "
                     "Без них в ФССП можно искать по ФИО должника из карточки лота (вариант «Поиск физических лиц»).")
    lines += ["", "Бесплатно, данные из первоисточников. На сайтах будет капча — её нужно пройти самому."]
    return "\n".join(lines)


def send_files(st, v, files, img_dir):
    """Файлы лота с площадки (например, «Фото ТС.pdf»): альбомом документов в тему."""
    items = [f for f in files if re.fullmatch(r"[A-Za-z0-9_-]+\.bin", str(f.get("file"))) and (img_dir / f["file"]).is_file()][:8]
    if not items:
        return
    ok = True
    # альбомы не больше 10 файлов и 40 МБ суммарно, чтобы не держать много в памяти
    batches, cur, size = [], [], 0
    for x in items:
        n = (img_dir / x["file"]).stat().st_size
        if cur and (len(cur) >= 10 or size + n > 40_000_000):
            batches.append(cur)
            cur, size = [], 0
        cur.append(x)
        size += n
    if cur:
        batches.append(cur)
    for part in batches:
        up = {f"f{k}": (x["name"], (img_dir / x["file"]).read_bytes()) for k, x in enumerate(part)}
        if len(part) == 1:
            r = tg("sendDocument", files={"document": up["f0"]}, caption=f"📎 Файлы лота №{v['n']} с площадки",
                   disable_notification="true", **place(v))
            sent = [r["result"]] if r.get("ok") else []
        else:
            media = [{"type": "document", "media": f"attach://f{k}"} for k in range(len(part))]
            media[-1]["caption"] = f"📎 Файлы лота №{v['n']} с площадки"
            r = tg("sendMediaGroup", files=up, media=json.dumps(media, ensure_ascii=False), disable_notification="true", **place(v))
            sent = r.get("result", []) if r.get("ok") else []
        if not r.get("ok"):
            ok = False
            log(f"файлы лота №{v['n']}: {r.get('description')}")
        v.setdefault("msgs", []).extend(x["message_id"] for x in sent)
        time.sleep(2)
    if ok:
        v["files_done"] = True
    st.dirty = True
    log(f"файлы лота №{v['n']}: {len(items)}, успешно: {ok}")


def send_photos(st, v, names, img_dir):
    """Все фото лота альбомами по 10, ответом на карточку. Один раз на лот."""
    safe = [n for n in names if re.fullmatch(r"[A-Za-z0-9_-]+\.jpg", str(n))][:30]   # только свои файлы из img/
    paths = [img_dir / n for n in safe if (img_dir / n).is_file()]
    if not paths:
        return
    ok = True
    for i in range(0, len(paths), 10):
        part = paths[i:i + 10]
        if len(part) == 1:
            with open(part[0], "rb") as f:
                r = tg("sendPhoto", files={"photo": f.read()}, disable_notification="true", **place(v))
            sent = [r["result"]] if r.get("ok") else []
        else:
            media = [{"type": "photo", "media": f"attach://f{k}"} for k in range(len(part))]
            if i == 0:
                media[0]["caption"] = f"📷 Фото лота №{v['n']} ({len(paths)} шт.)"
            r = tg("sendMediaGroup", files={f"f{k}": p.read_bytes() for k, p in enumerate(part)},
                   media=json.dumps(media, ensure_ascii=False), disable_notification="true", **place(v))
            sent = r.get("result", []) if r.get("ok") else []
        if not r.get("ok"):
            ok = False
            log(f"фото лота №{v['n']}: {r.get('description')}")
        v.setdefault("msgs", []).extend(x["message_id"] for x in sent)
        time.sleep(2)
    if ok:
        v["photos_done"] = True
        v.pop("no_photos", None)
    st.dirty = True
    log(f"фото лота №{v['n']}: {len(paths)}, успешно: {ok}")


# ---------------------------------------------------------------- заявки
REQ_EVERY_MIN = 15      # как часто проверять заявки по лотам ЦДТ и ТоргГрупп


def cur_period(v, now):
    """Текущий период графика лота: [начало, конец, цена, задаток] или None."""
    rows = [r for r in v.get("sched") or [] if parse_dt(r[0]) and parse_dt(r[1])]
    return next((r for r in rows if parse_dt(r[0]) <= now < parse_dt(r[1])), None)


def left_text(delta):
    m = max(int(delta.total_seconds() // 60), 0)
    return f"{m // 60} ч {m % 60} мин" if m >= 60 else f"{m} мин"


def topic_link(v):
    """Ссылка на тему лота в группе (или на сам лот)."""
    if FORUM and v.get("topic"):
        return f"https://t.me/c/{str(FORUM).removeprefix('-100')}/{v['topic']}"
    return v.get("url") or ""


def kb_bought(n):
    return kb([("✅ Да, выкупили — оставить тему", f"bought:{n}")], [("❌ Нет — удалить лот", f"lost:{n}")])


def ask_bought(st, v, text):
    """Последнее сообщение по лоту — с вопросом «выкупили?»: да — тема остаётся, нет — лот удаляется."""
    r = tg("sendMessage", text=text + "\n\nВыкупили этот лот?", reply_markup=kb_bought(v["n"]), **place(v))
    if r.get("ok"):
        v.setdefault("msgs", []).append(r["result"]["message_id"])
        v["ask_bought"] = r["result"]["message_id"]
    st.dirty = True


def is_open(status):
    """Площадка прямо пишет, что приём заявок идёт."""
    return bool(isinstance(status, str) and not tm.lot_state(status)
                and re.search(r"стадии\s+пр[иё][её]?ма\s+заявок|пр[иё][её]?м\s+заявок\s*$|ид[её]т\s+пр[иё][её]?м", status, re.I))


def forget_requests(v):
    """Заявки прошлого периода учтены: следующая заявка — новая, о ней снова придёт уведомление."""
    for k in ("req_period", "req_period_end", "req_price", "req_wait"):
        v.pop(k, None)
    for k in [k for k in v.get("sent") or {} if k.startswith("req:")]:
        del v["sent"][k]
    v["req_done"] = v.get("requests") if isinstance(v.get("requests"), int) else 0


def after_requests(st, v, now, status=None):
    """Период с заявками закончился. Это ещё не продажа: заявку могут не допустить, и лот продаётся дальше.
    Поэтому лот не закрываем — его закроет только статус площадки (lot_status), а здесь одно сообщение,
    что ждём решения, и одно — если лот продолжает продаваться. status — только что прочитанный с площадки."""
    req = v.get("requests")
    if v.get("ended") or not isinstance(req, int) or (v.get("sent") or {}).get("paused"):
        return
    def say(t):
        r = tg("sendMessage", text=t, **place(v))
        if r.get("ok"):
            v.setdefault("msgs", []).append(r["result"]["message_id"])
        st.dirty = True
    name = f"№{v['n']}" + (f" {v['name']}" if has_name(v) else "")
    cur = cur_period(v, now)
    wait = v.get("req_wait")
    if wait and is_open(status):
        since = parse_dt(wait["end"])
        if req < wait["n"] or (since and now - since >= timedelta(days=REQ_WAIT_DAYS)):
            newer = {k: v[k] for k in ("req_period", "req_period_end", "req_price") if k in v} if req > wait["n"] else {}
            forget_requests(v)
            if newer:                          # пока ждали, подали ещё заявку — за её периодом следим дальше
                v.update(newer, req_done=wait["n"])
            say(f"♻️ Лот {name} продолжает продаваться: после заявки по {money(wait['price'])} (период до {wait['end']}) "
                "продажи нет, на площадке идёт приём заявок."
                + (f"\nЦена сейчас {money(cur[2])} до {cur[1]}." if cur else "") + f"\nЗаявок на площадке: {req}.")
            log(f"лот №{v['n']}: заявка не привела к продаже — отслеживаем дальше")
            return
    if req < (v.get("req_done") or 0):         # площадка обнулила счётчик (новый период)
        v["req_done"] = req
        st.dirty = True
    if req <= (v.get("req_done") or 0):        # новых заявок нет
        if v.pop("req_period", None):          # заявки отозвали — ждём новых
            st.dirty = True
        return
    if not cur:
        return
    if not v.get("req_period"):
        v.update(req_period=cur[0], req_period_end=cur[1], req_price=cur[2])
        st.dirty = True
        return
    if v["req_period"] == cur[0]:
        return
    n, end, price = req - (v.get("req_done") or 0), v.get("req_period_end"), v.get("req_price")
    forget_requests(v)
    v["req_wait"] = {"n": req, "end": end, "price": price}
    say(f"⏳ Лот {name}: период до {end} по цене {money(price)} закончился с заявками ({n}). Жду решения площадки "
        "и слежу дальше: если лот продан — закрою, если заявка не прошла — напишу.")
    log(f"лот №{v['n']}: период с заявками закончился — ждём решения площадки")


def reopen_by_requests(st, now, deadline=float("inf")):
    """Раньше лот закрывался сам, как только заканчивался период с заявкой. Такие лоты, если они ещё
    продаются, вернуть в работу (МЭТС отсюда не открыть: вернуть сразу, а «завершено» увидит iMac)."""
    for lid, v in list(st.d["lots"].items()):
        end = parse_dt(v["end"]) if v.get("end") else None
        if not (v.get("ended") and v.get("req_period")) or v.get("closed_status") or v.get("removed") or v.get("bought") \
                or not end or end <= now or v.get("reopen_tries", 0) >= 10:
            continue
        if time.time() > deadline:             # не успели — продолжим в следующий раз
            break
        v["reopen_tries"] = v.get("reopen_tries", 0) + 1
        st.dirty = True
        status = None
        if not lid.startswith("mets-"):
            try:
                status = (tm.fav_fetch(lid, {**v, "photos_done": True}, DIRECT_DIR, market=False) or {}).get("status")
            except Exception as e:  # noqa: BLE001 — сбой площадки не должен ронять бота
                log(f"возврат {lid}: {type(e).__name__}")
            if tm.lot_state(status) == "closed":     # действительно продан — больше не проверяем
                v["closed_status"] = status
            if not is_open(status):
                continue
        forget_requests(v)
        if lid.startswith("mets-"):            # МЭТС обнуляет счётчик в новом периоде; точное число пришлёт iMac
            v.update(requests=None, req_max=0, req_done=0)
        reopen(st, v, status)


def note_requests(st, v, n, sched=None):
    """Запомнить число заявок; если стало больше — уведомить в теме лота и владельцу в личку."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return
    if n < 0 or n > 1000:                      # явный мусор с площадки — не храним
        log(f"заявки: странное значение {n}")
        return
    old = v.get("requests")
    top = v.get("req_max", old)                # максимум, о котором уже сообщили (или видели первым)
    if isinstance(top, int) and n > top + 50:  # неправдоподобный скачок — принимаем, только если повторится
        if v.get("req_pending") != n:
            v["req_pending"] = n
            st.dirty = True
            log(f"заявки: скачок {top}→{n}, ждём подтверждения")
            return
        log(f"заявки: скачок {top}→{n} подтвердился")
    v.pop("req_pending", None)
    v["requests"] = n                          # храним проверенное свежее значение
    st.dirty = True
    if not isinstance(top, int):
        v["req_max"] = n
        return
    if n < top:                                # заявку отозвали (или раньше счётчик был неверный): следующая
        v["req_max"] = n                       # снова придёт уведомлением; повтор того же числа гасит sent["req:N"]
        return
    if n == top:
        return
    v["req_max"] = min(n, top + 50)           # за раз не дальше +50: ошибочный скачок не заглушит уведомления
    old = top
    sent = v.setdefault("sent", {})
    if sent.get(f"req:{n}"):
        return
    sent[f"req:{n}"] = 1
    now = now_msk()
    rows = [r for r in (sched or []) if parse_dt(r[0]) and parse_dt(r[1])]
    cur = next((r for r in rows if parse_dt(r[0]) <= now < parse_dt(r[1])), None)
    name = v["name"] if has_name(v) else f"лот №{v['n']}"
    text = (f"🔔 Появилась заявка на интересующий вас лот №{v['n']} — {name}\n"
            f"Заявок было {old}, стало {n}."
            + (f"\nЦена сейчас {money(cur[2])}, период до {cur[1]}." if cur else "")
            + (f"\n⏳ До конца периода {left_text(parse_dt(cur[1]) - now)} — проверяю заявки каждую минуту."
               if cur and parse_dt(cur[1]) - now <= timedelta(hours=FIGHT_HOURS) else "")
            + (f"\n❗ Период только что сменился ({cur[0]}) — заявка, скорее всего, подана в прошлом периоде, по его цене."
               if cur and now - parse_dt(cur[0]) <= timedelta(minutes=30) else "")
            + (f"\nПриём заявок до {parse_dt(v['end']):%d.%m.%Y %H:%M}." if v.get("end") and parse_dt(v["end"]) else "")
            + f"\n{v['url']}")
    r = tg("sendMessage", text=text, **place(v))
    if r.get("ok"):
        v.setdefault("msgs", []).append(r["result"]["message_id"])
    for uid in st.d.get("owners", []):           # и владельцу в личку, чтобы не потерялось в группе
        tg("sendMessage", chat_id=uid, text=text, disable_web_page_preview="true")
    log(f"лот №{v['n']}: заявок {old} → {n}")


def lot_status(st, v, status, state, requests=None):
    """Статус лота на площадке. closed — торги прошли: одно сообщение и лот закрыт (больше никаких уведомлений).
    paused — приём заявок остановлен (обработка заявок): одно сообщение, о снижении цены не пишем.
    Возвращает True, если по лоту сейчас не нужно слать уведомления о цене и заявках."""
    sent = v.setdefault("sent", {})
    def say(t):
        r = tg("sendMessage", text=t, **place(v))
        if r.get("ok"):
            v.setdefault("msgs", []).append(r["result"]["message_id"])
    if state == "closed":
        req = "" if requests is None else "\n📭 Заявок не было" if requests == 0 else f"\n📨 Заявок: {requests}"
        t = f"🏁 Лот №{v['n']}: торги завершены на площадке — статус «{status}». Уведомления по лоту остановлены.{req}\n#завершено"
        if (requests if requests is not None else v.get("requests")) == 0:
            say(t)
        else:
            ask_bought(st, v, t)
        v["ended"] = True
        v["closed_status"] = status
        st.dirty = True
        log(f"лот №{v['n']}: завершён на площадке ({status})")
        update_topic(st, v)
        return True
    if state == "paused":
        if sent.get("paused") != status:
            say(f"⏸ Лот №{v['n']}: приём заявок остановлен — статус «{status}» (обычно рассматривают поданную заявку). "
                "Сообщения о снижении цены не присылаю, пока приём не возобновится.")
            sent["paused"] = status
            st.dirty = True
        return True
    if sent.pop("paused", None):           # приём заявок возобновился
        st.dirty = True
        if not status:                     # статуса на странице нет — утверждать, что приём идёт, не можем
            return False
        forget_requests(v)
        cur = cur_period(v, now_msk())
        say(f"♻️ Лот №{v['n']}: приём заявок снова идёт — лот продолжает продаваться."
            + (f"\nЦена сейчас {money(cur[2])} до {cur[1]}." if cur else ""))
        st.dirty = True
    return False


def poll_requests(st):
    """Заявки и статус лотов — прямо с площадок (МЭТС закрыта для GitHub: раз в день с iMac)."""
    deadline = time.time() + 180          # не дольше 3 минут, чтобы бот не переставал отвечать
    leave_scanlot(st)
    reopen_by_requests(st, now_msk(), deadline)
    todo = [(k, v) for k, v in st.d["lots"].items()
            if not v.get("ended") and not v.get("removed") and not k.startswith("mets-")]
    start = st.d.get("req_cursor", 0) % max(len(todo), 1)
    for lid, v in todo[start:] + todo[:start]:          # по кругу: не успели — продолжим со следующего
        if time.time() > deadline:
            break
        poll_one(st, lid, v)
        st.d["req_cursor"] = st.d.get("req_cursor", 0) + 1
        time.sleep(1)


def poll_one(st, lid, v):
    """Заявки и статус одного лота прямо с площадки."""
    try:
        if lid.startswith("cdt-"):
            d = tm.cdt_detail({"tradeId": lid[4:], "priceBegin": None})
        elif lid.startswith("tg-"):
            d = tm.tg_detail({"lot_id": lid[3:], "name": v.get("name", ""), "status": ""}, any_lot=True)
        else:       # Профит, НИС, Сканлот: статус (завершён/приостановлен) и заявки, если площадка их показывает
            d = tm.fav_fetch(lid, {**v, "photos_done": True}, DIRECT_DIR, market=False)
        if d and d.get("trade") and not v.get("trade"):
            v["trade"] = d["trade"]
            st.dirty = True
        if d and d.get("status"):
            v["st_at"] = time.time()           # статус прочитан сейчас — суточный с iMac уже не нужен
        if d and tm.lot_state(d.get("status")):
            lot_status(st, v, d["status"], tm.lot_state(d["status"]), d.get("requests"))
        elif d:
            if d.get("status") or d.get("requests") is not None:   # НИС, Сканлот: счётчика нет, но паузу снять надо
                lot_status(st, v, d.get("status"), None)
            if d.get("requests") is not None:
                note_requests(st, v, d["requests"], d.get("schedule"))
                v["req_at"] = time.time()      # свежий счётчик прямо с площадки — важнее суточных данных iMac
        after_requests(st, v, now_msk(), (d or {}).get("status"))
    except Exception as e:  # noqa: BLE001 — сбой площадки или одного лота не должен ронять бота
        log(f"заявки {lid}: {type(e).__name__}")


def mets_round(st, inbox):
    """Заявки и статус лотов МЭТС — их в течение дня проверяет домашний iMac (GitHub МЭТС не открывает)
    и кладёт в ветку inbox: inbox/mets_live.json."""
    lots = {k: v for k, v in st.d["lots"].items() if k.startswith("mets-") and not v.get("ended") and not v.get("removed")}
    if not lots:
        return
    repo = str(inbox.parent)
    subprocess.run(["git", "-C", repo, "fetch", "-q", "--depth=1", "origin", "inbox"], capture_output=True, timeout=60)
    subprocess.run(["git", "-C", repo, "reset", "-q", "--hard", "FETCH_HEAD"], capture_output=True, timeout=60)
    f = inbox / "mets_live.json"
    try:
        data = json.loads(f.read_text()).get("lots") or {}
    except (OSError, ValueError, AttributeError):
        return
    fresh = (now_msk() - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M")
    soon = (now_msk() + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")    # метка из будущего — неверные данные
    for lid, v in lots.items():
        x = data.get(lid)
        if not isinstance(x, dict) or not isinstance(x.get("at"), str) or not fresh <= x["at"] <= soon \
                or x["at"] <= v.get("mets_at", ""):
            continue
        v["mets_at"] = x["at"]
        if x.get("status"):
            v["st_at"] = time.time()
        rows = x.get("schedule") if not v.get("sched") else None    # новый лот: график, не дожидаясь утреннего сбора
        if isinstance(rows, list):
            good = [r for r in rows if isinstance(r, list) and len(r) >= 3 and isinstance(r[0], str) and isinstance(r[1], str)
                    and parse_dt(r[0]) and parse_dt(r[1]) and isinstance(r[2], (int, float)) and r[2] > 0]
            if good and len(good) == len(rows):
                v["sched"] = good                 # сообщение с графиком отправит ближайшая проверка (check)
        if isinstance(x.get("name"), str) and x["name"] and not has_name(v):
            v["name"] = x["name"][:80]
        if isinstance(x.get("vin"), str) and tm.parse_vin(x["vin"])[0] and not v.get("vin"):
            v["vin"] = x["vin"]
        st.dirty = True
        status, req = x.get("status"), x.get("requests")
        state = tm.lot_state(status) if isinstance(status, str) else None
        if state != "closed":
            v.pop("mets_closed_seen", None)      # подтверждение «завершено» — только две проверки подряд
        elif v.get("mets_closed_seen") != status:
            v["mets_closed_seen"] = status       # закрыть лот, только если «завершено» повторится в следующей проверке
            continue
        if state:
            lot_status(st, v, status, state, req if isinstance(req, int) else None)
            continue
        lot_status(st, v, status, None)
        if isinstance(req, int):
            note_requests(st, v, req, v.get("sched"))
            v["req_at"] = time.time()           # свежее суточных данных iMac
        after_requests(st, v, now_msk(), status)


def fight_lots(st, now):
    """Лоты в последние сутки периода, где есть заявки или цена дошла до вашей: за них идёт борьба
    за минуты — заявки проверяются каждую минуту."""
    out = []
    for lid, v in st.d["lots"].items():
        # МЭТС и ТоргГрупп с GitHub не открываются; без счётчика заявок (НИС, Сканлот) смотреть нечего
        if v.get("ended") or v.get("removed") or lid.startswith(("mets-", "tg-")) or not isinstance(v.get("requests"), int):
            continue
        cur = cur_period(v, now)
        if cur and now - parse_dt(cur[0]) <= timedelta(minutes=5):   # заявки последней минуты прошлого периода
            out.append((parse_dt(cur[1]), lid, v))
            continue
        if not cur or parse_dt(cur[1]) - now > timedelta(hours=FIGHT_HOURS):
            continue
        if parse_dt(cur[1]) - now <= timedelta(minutes=END_WATCH_MIN):   # заявку подают в последние минуты
            out.append((parse_dt(cur[1]), lid, v))
            continue
        if (isinstance(v.get("requests"), int) and v["requests"] > 0) or (v.get("target") and cur[2] <= v["target"]):
            out.append((parse_dt(cur[1]), lid, v))
    return [(lid, v) for _, lid, v in sorted(out, key=lambda x: x[0])][:FIGHT_MAX_LOTS]


def soon_rows(st, now, mark=False):
    """Лоты с вашей ценой, у которых до конца периода с этой ценой меньше суток."""
    rows, new = [], False
    for lid, v in sorted(st.d["lots"].items(), key=lambda x: x[1]["n"]):
        if v.get("ended") or v.get("removed") or not v.get("target"):
            continue
        cur = cur_period(v, now)
        if not cur or cur[2] > v["target"]:
            continue
        left = parse_dt(cur[1]) - now
        if not timedelta(0) < left <= timedelta(hours=WARN_HOURS):
            continue
        if mark and not v.setdefault("sent", {}).get(f"soon:{cur[0]}"):
            v["sent"][f"soon:{cur[0]}"] = 1
            st.dirty = True
            new = True
        req = v.get("requests")
        name = html.escape(v["name"]) if has_name(v) else "лот"
        rows.append(f'• <a href="{html.escape(topic_link(v))}">№{v["n"]} {name}</a> — сейчас <b>{money(cur[2])}</b> '
                    f"(ваша {money(v['target'])}), до {parse_dt(cur[1]):%d.%m %H:%M} — через {left_text(left)}"
                    + ((f", {no_req_text(v, short=True)}" if no_req_text(v) else "") if req is None else ", 📭 заявок нет" if req == 0 else f", 📨 заявок: {req}"))
    return rows, new


def soon_digest(st, now, chat=None):
    """Выписка в общий чат: какие лоты с вашей ценой скоро отторгуются. Сама — когда в списке появился
    новый лот; по команде /выписка — всегда."""
    rows, new = soon_rows(st, now, mark=chat is None)
    if chat is None and not new:
        return
    text = ("📋 <b>Выписка: скоро отторгуются</b> (цена дошла до вашей, до конца периода меньше "
            f"{WARN_HOURS} ч)\n\n" + "\n".join(rows) + f"\n\n{DIGEST_PING}") if rows else "📋 Сейчас нет лотов, у которых цена дошла до вашей и до конца периода меньше суток."
    tg("sendMessage", chat_id=chat or FORUM or CHAT, text=text[:4000], parse_mode="HTML", disable_web_page_preview="true")


# ---------------------------------------------------------------- уведомления
DIRECT = {}                                  # данные, загруженные ботом прямо с площадок
DIRECT_DIR = Path(tempfile.mkdtemp())


def direct_info(lid, v):
    """ЦДТ: если от iMac ещё нет данных — загрузить самому (один раз за запуск). МЭТС (зарубежный IP с
    серверов GitHub) и ТоргГрупп (сайт постоянно требует проверку в браузере — не временная блокировка,
    так отвечает на каждый запрос без настоящего браузера) отсюда не открываются: данные по ним — только
    от iMac, раз в день, когда сайт пускает домашний IP."""
    if lid.startswith("mets-") or (lid.startswith("tg-") and not v.get("vin")):   # ТоргГрупп с VIN — через Сканлот
        return {}
    if lid not in DIRECT:
        try:
            DIRECT[lid] = tm.fav_fetch(lid, v, DIRECT_DIR, market=False, files=True) or {}
        except Exception as e:  # noqa: BLE001 — сбой площадки не должен ронять бота
            log(f"лот {lid}: не загрузился с площадки ({e})")
            return {}
    return DIRECT[lid]


def fresh_text(v, fr, sched, now):
    """Сравнение лота с машинами FRESH (freshauto.ru): та же марка, модель и год."""
    lines = [f"🆚 <b>Сравнение с FRESH — лот №{v['n']}</b>", ""]
    q = html.escape(fr.get("query") or v.get("name") or "")
    if not fr.get("n"):
        lines.append(f"У FRESH сейчас нет {q}." + (f" Всего этой модели: {fr['total']}." if fr.get("total") else ""))
        lines.append(f'<a href="{html.escape(fr["url"])}">Каталог FRESH</a>')
        return "\n".join(lines)
    lines.append(f"{q}: {fr['n']} шт., медиана ~{money(fr['price'])}"
                 + (f" (от {money(fr['min'])} до {money(fr['max'])})" if fr["n"] > 1 else ""))
    for e in fr.get("examples") or []:
        km = f"{int(e['mileage']) // 1000} тыс. км" if e.get("mileage") else ""
        extra = ", ".join(x for x in (km, html.escape(e.get("mod") or "")) if x)
        lines.append(f'• <a href="{html.escape(e["url"])}">{money(e["price"])}</a> — {html.escape(e["title"])}' + (f", {extra}" if extra else ""))
    if sched:
        mn = min(r[2] for r in sched)
        cur = next((r for r in sched if parse_dt(r[0]) <= now < parse_dt(r[1])), None)
        lines.append("")
        for label, price in (("Цена лота сейчас", cur[2] if cur else None), ("Минимальная по графику", mn)):
            if price:
                diff = fr["price"] - price
                lines.append(f"{label} {money(price)}: " + (f"дешевле FRESH на {money(diff)} ({round(diff / fr['price'] * 100)}%)"
                                                             if diff > 0 else f"дороже FRESH на {money(-diff)}"))
    lines += ["", f'<a href="{html.escape(fr["url"])}">Все такие машины на FRESH</a>',
              "FRESH — дилер в Москве: машины проверены, с гарантией, поэтому цены обычно выше частных объявлений."]
    return "\n".join(lines)


def update_fresh(st, v, fr, sched, now):
    """Одно сообщение «Сравнение с FRESH» на лот: создаётся один раз, дальше обновляется."""
    text = fresh_text(v, fr, sched, now)
    if v.get("fresh_text") == text:
        return
    if v.get("fresh_msg"):
        r = tg("editMessageText", chat_id=home(v), message_id=v["fresh_msg"], text=text, parse_mode="HTML",
               disable_web_page_preview="true")
        if not r.get("ok") and "not modified" not in r.get("description", ""):
            log(f"FRESH лота №{v['n']}: {r.get('description')}")
            if "not found" in r.get("description", ""):
                v["fresh_msg"] = v["fresh_text"] = None     # сообщение удалили — создадим заново
                st.dirty = True
            return
    else:
        r = tg("sendMessage", text=text, parse_mode="HTML", disable_notification="true",
               disable_web_page_preview="true", **place(v))
        if not r.get("ok"):
            log(f"FRESH лота №{v['n']}: {r.get('description')}")
            return
        v["fresh_msg"] = r["result"]["message_id"]
        v.setdefault("msgs", []).append(v["fresh_msg"])
    v["fresh_text"] = text
    st.dirty = True


def reopen(st, v, status):
    """Лот закрыли по статусу площадки, а он идёт дальше (статус был прочитан ошибочно) — вернуть в работу."""
    old = v.pop("closed_status", None)
    v["ended"] = False
    v.pop("ask_bought", None)
    if FORUM and v.get("topic") and v.pop("closed", None):
        tg("reopenForumTopic", chat_id=FORUM, message_thread_id=v["topic"])
    why = f"статус «{old}» был ошибочным" if old else "заявка была, но торги не закончились"
    r = tg("sendMessage", text=f"♻️ Лот №{v['n']} снова отслеживается: {why}, "
                               f"на площадке сейчас «{status or 'идёт приём заявок'}».", **place(v))
    if r.get("ok"):
        v.setdefault("msgs", []).append(r["result"]["message_id"])
    st.dirty = True
    log(f"лот №{v['n']}: возвращён в работу (был закрыт: {old or 'период с заявкой'})")
    update_topic(st, v)


def check(st, live, img_dir):
    now = now_msk()
    for lid, v in st.d["lots"].items():
        if v.get("ended"):
            i = live.get(lid) or {}
            # вернуть только при явном «приём заявок идёт» и один раз (чтобы не мигало при сбоях площадки)
            if not (lid.startswith("mets-") and v.get("closed_status") and not v.get("removed") and not v.get("bought")
                    and not v.get("reopened") and i.get("schedule") and not i.get("closed")
                    and re.search(r"стадии\s+пр[иё][её]?ма\s+заявок|пр[иё][её]?м\s+заявок\s*$", i.get("status") or "", re.I)
                    and not tm.lot_state(i.get("status"))):
                continue
            v["reopened"] = True
            reopen(st, v, i.get("status"))
        info = live.get(lid) or {}
        photos_dir = img_dir
        need_more = (not info.get("schedule") or not has_name(v) or (not v.get("photos_done") and not info.get("photos"))
                     or (lid.startswith("tg-") and not v.get("files_done")))
        if need_more:
            extra = direct_info(lid, v)
            if extra:
                if not info.get("photos") and extra.get("photos"):
                    photos_dir = DIRECT_DIR
                info = {**extra, **{k: x for k, x in info.items() if x}}
        if info.get("name") and not has_name(v):
            v["name"] = info["name"]
            st.dirty = True
        if time.time() - (v.get("st_at") or 0) < 6 * 3600:   # статус только что прочитан с площадки — суточный устарел
            info = {**info, "status": None, "closed": None}
        state = info.get("closed") or (tm.lot_state(info.get("status")) if info.get("status") else None)
        if state == "closed":           # торги прошли раньше конца графика (продано, отменены) — закрыть и молчать
            lot_status(st, v, info.get("status") or "завершены", "closed", info.get("requests"))
            continue
        quiet = lot_status(st, v, info.get("status"), state) if info.get("status") else bool(v.get("sent", {}).get("paused"))
        if info.get("vin") and not v.get("vin"):
            v["vin"] = info["vin"]
            v.pop("vin_typo", None)
            st.dirty = True
        elif not v.get("vin") and info.get("vin_typo") and v.get("vin_typo") != info["vin_typo"]:
            v["vin_typo"] = info["vin_typo"]   # для подсказки на кнопке «Отчёт по VIN»
            st.dirty = True
        if info.get("plate") and v.get("plate") != info["plate"]:
            v["plate"] = info["plate"]        # госномер из текста лота — для отчёта по VIN
            st.dirty = True
        if info.get("mileage") and v.get("mileage") != info["mileage"]:
            v["mileage"] = info["mileage"]
            st.dirty = True
        if info.get("files") and not v.get("files_done"):
            send_files(st, v, info["files"], DIRECT_DIR)
        elif info.get("files_total") == 0 and not v.get("files_done"):
            v["files_done"] = True
            st.dirty = True
        if info.get("trade") and not v.get("trade"):
            v["trade"] = info["trade"]
            st.dirty = True
        sched = [r for r in info.get("schedule") or [] if parse_dt(r[0]) and parse_dt(r[1]) and r[2]]
        if sched:
            if v.get("sched") != sched:
                v["sched"] = sched     # запомнить: если площадка временно закроется, бот работает по нему
                st.dirty = True
            v.pop("no_sched_days", None)
            if v.pop("no_sched_said", None):   # раньше писали «график не получить» — сообщить, что получен
                r = tg("sendMessage", text=f"✅ Лот №{v['n']}: график снижения цены получен, уведомления по лоту работают.",
                       **place(v))
                if r.get("ok"):
                    v.setdefault("msgs", []).append(r["result"]["message_id"])
                st.dirty = True
        elif v.get("sched"):           # площадка не ответила — график и уведомления по последним данным
            sched = v["sched"]
            info = {**info, "requests": None}
        if time.time() - (v.get("req_at") or 0) < 6 * 3600:
            info = {**info, "requests": None}  # заявки уже проверены с площадки напрямую — данные iMac старее
        if sched:
            v["end"] = max(parse_dt(r[1]) for r in sched).strftime("%Y-%m-%dT%H:%M")
            v["min_price"] = min(r[2] for r in sched)
            if info.get("requests") is not None and not quiet:
                note_requests(st, v, info["requests"], sched)
            st.dirty = True
            after_requests(st, v, now)
            update_schedule(st, v, sched, now, info.get("requests") if info.get("requests") is not None else v.get("requests"))
            if info.get("market"):
                try:
                    update_market(st, v, info["market"], sched, now)
                except (TypeError, ValueError, KeyError, AttributeError) as e:
                    log(f"рынок лота №{v['n']}: неверные данные ({type(e).__name__})")
            if info.get("fresh"):
                try:
                    update_fresh(st, v, info["fresh"], sched, now)
                except (TypeError, ValueError, KeyError, AttributeError) as e:
                    log(f"FRESH лота №{v['n']}: неверные данные ({type(e).__name__})")
        if v.get("vc_msg") and "не ответил" in (v.get("vc_text") or ""):
            drop_vincheck(st, v)       # пустое сообщение от прежней версии (проверка с GitHub) — убрать
        vc = info.get("vincheck")      # проверку делает только iMac: Федресурс не пускает серверы GitHub
        if vc and vin_check.useful(vc):
            # прошлые торги и лизинг (Федресурс, с iMac) — для PDF-отчёта
            bids = [{k: i.get(k) for k in ("start", "finish", "number", "type", "status", "failed", "place", "url")}
                    for i in (vc.get("biddings") or {}).get("items") or []][-10:]
            if bids != v.get("vc_bids"):
                v["vc_bids"] = bids
                st.dirty = True
            lease = [{"date": i.get("date"), "who": i.get("lessor"), "link": i.get("url"), "type": i.get("type")}
                     for i in (vc.get("leasing") or {}).get("items") or []][-10:]
            if lease != v.get("vc_lease"):
                v["vc_lease"] = lease          # лизинг для PDF — бесплатно, вместо платного источника fedresurs
                st.dirty = True
            try:
                update_vincheck(st, lid, v, vc)
            except (TypeError, ValueError, KeyError, AttributeError, IndexError) as e:
                log(f"проверка VIN лота №{v['n']}: неверные данные ({type(e).__name__})")
        if info.get("photos") and not v.get("photos_done"):
            send_photos(st, v, info["photos"], photos_dir)
        elif info.get("photos_total") == 0 and not v.get("photos_done"):
            v["photos_done"] = True        # площадка сообщила: фото у лота нет. Сбой скачивания сюда не попадает
            v["no_photos"] = True
            st.dirty = True
        end = parse_dt(v["end"]) if v.get("end") else None
        sent = v.setdefault("sent", {})
        def say(t, v=v):
            r = tg("sendMessage", text=t, **place(v))
            if r.get("ok"):
                v.setdefault("msgs", []).append(r["result"]["message_id"])
            return r
        cur = next((r for r in sched if parse_dt(r[0]) <= now < parse_dt(r[1])), None)
        if cur:
            key = f"period:{cur[0]}"
            first = next(iter(sched))
            if key not in sent and cur is not first and not quiet:
                req = v.get("requests")
                say(f"📉 Лот №{v['n']}: новый период — цена {money(cur[2])} до {cur[1]}"
                    + (f"\nМинимальная по графику: {money(v['min_price'])}" if v.get("min_price") else "")
                    + ((f"\n{no_req_text(v)}" if no_req_text(v) else "") if req is None else "\n📭 Заявок нет" if req == 0 else f"\n📨 Заявок: {req}"))
                sent[key] = 1
                st.dirty = True
            if v.get("target") and cur[2] <= v["target"] and not v.get("hit_target") and not quiet:
                say(f"🎯 Лот №{v['n']}: цена {money(cur[2])} — дошла до вашей ({money(v['target'])}). Заявки до {cur[1]}."
                    + (f"\n{no_req_text(v)}" if no_req_text(v) else ""))
                v["hit_target"] = True
                st.dirty = True
        if end and "warn" not in sent and not quiet and timedelta(0) < end - now <= timedelta(hours=WARN_HOURS):
            say(f"⏰ Лот №{v['n']} {v.get('name', '')}: приём заявок заканчивается {end:%d.%m.%Y %H:%M} МСК — меньше чем через {WARN_HOURS} ч."
                + (f"\n{no_req_text(v)}" if no_req_text(v) else "") + f"\n{v['url']}")
            sent["warn"] = 1
            st.dirty = True
        if end and now >= end:
            t = f"🏁 Лот №{v['n']}: приём заявок закончился ({end:%d.%m.%Y %H:%M}).\n#завершено"
            if v.get("requests") == 0:
                say(t)
            else:
                ask_bought(st, v, t)
            v["ended"] = True
            st.dirty = True
        update_topic(st, v)


def daily_audit(st):
    """Раз в день (после 11:30 МСК): восстановить пропавшее и, если что-то не в порядке, написать в общую тему."""
    now = now_msk()
    today = now.strftime("%Y-%m-%d")
    if st.d.get("audit_day") == today or now.hour * 60 + now.minute < 11 * 60 + 30 or not FORUM:
        return
    st.d["audit_day"] = today
    st.dirty = True
    text = problems_text(st, skip=set(heal(st)))   # только что восстановленные дозаполнятся сами
    if text:
        tg("sendMessage", chat_id=FORUM, text=text)


def u_new(st):
    """Появился лот без графика или запрошена проверка — проверить сразу, не ждать 30 минут."""
    return bool(st.d.get("want_check")) or bool(st.d.get("wants_now")) or any(
        not v.get("ended") and not v.get("sched_msg") and not v.get("tried") and not k.startswith("mets-")
        for k, v in st.d["lots"].items())


def main():
    global FORUM
    st = State(sys.argv[1])
    FORUM = st.d.get("forum")
    lots_file = Path(sys.argv[2])
    global ACTIVE_FILE
    ACTIVE_FILE = lots_file.parent.parent / "torgi" / "active.json"
    tm.TG_RETRY_PAUSE = 2     # бот отвечает в Telegram — долго ждать площадку нельзя
    minutes = int(sys.argv[3]) if len(sys.argv) > 3 else 330
    stop = time.time() + minutes * 60
    allowed = admins(st)
    log(f"администраторов канала: {len(allowed)}, лотов в избранном: {len(st.d['lots'])}")
    add_buttons(st)
    heal(st)
    st.save()
    next_check = next_refs = next_req = next_fight = next_mets = 0
    while time.time() < stop:
        if time.time() >= next_check:
            inbox = str(lots_file.parent.parent.parent)
            subprocess.run(["git", "-C", inbox, "fetch", "-q", "--depth=1", "origin", "inbox"], capture_output=True)
            subprocess.run(["git", "-C", inbox, "reset", "-q", "--hard", "FETCH_HEAD"], capture_output=True)
            live = json.loads(lots_file.read_text()).get("lots", {}) if lots_file.exists() else {}
            check(st, live, lots_file.parent / "img")
            if LOST_THREADS:              # тему лота удалили — снять лот с отслеживания сразу
                for v in st.d["lots"].values():
                    if v.get("topic") in LOST_THREADS and not v.get("removed"):
                        topic_deleted(st, v)
                LOST_THREADS.clear()
            try:
                wants_round(st, lots_file.parent.parent, allowed)
            except Exception as e:  # noqa: BLE001 — поиск по запросам не должен ронять бота
                st.d.pop("wants_now", None)
                log(f"поиск по запросам: ошибка {type(e).__name__}: {str(e)[:150]}")
            for k, v in st.d["lots"].items():
                if not v.get("ended") and not v.get("sched_msg"):
                    v["tried"] = True      # не повторять проверку сразу: следующая — через полчаса
            soon_digest(st, now_msk())
            daily_audit(st)
            if st.d.get("want_check"):
                tg("sendMessage", chat_id=st.d.pop("want_check"), text=audit_text(st))
                st.dirty = True
            st.save()
            allowed = admins(st) or allowed
            next_check = time.time() + CHECK_EVERY_MIN * 60
        if time.time() >= next_req:
            next_req = time.time() + REQ_EVERY_MIN * 60
            poll_requests(st)
            st.save()
        fight = fight_lots(st, now_msk())
        if fight and time.time() >= next_fight:      # последние сутки периода — заявки каждую минуту
            next_fight = time.time() + FIGHT_EVERY_SEC
            deadline = time.time() + FIGHT_EVERY_SEC        # не дольше минуты: бот должен отвечать на кнопки
            start = st.d.get("fight_cursor", 0) % len(fight)
            for lid, v in fight[start:] + fight[:start]:     # не успели всех — продолжим с этого места
                if time.time() > deadline:
                    break
                poll_one(st, lid, v)
                st.d["fight_cursor"] = st.d.get("fight_cursor", 0) + 1
            st.save()
        if time.time() >= next_mets:                 # МЭТС: данные iMac из ветки inbox — раз в минуту
            next_mets = time.time() + 60
            try:
                mets_round(st, lots_file.parent.parent)
            except Exception as e:  # noqa: BLE001
                log(f"МЭТС с iMac: ошибка {type(e).__name__}")
            st.save()
        if time.time() >= next_refs:
            next_refs = time.time() + 300
            if poll_mail_refs(st):
                next_check = 0
            st.save()
        r = tg("getUpdates", offset=st.d["offset"], timeout=20 if fight else 50, allowed_updates='["message","callback_query","channel_post"]')
        for u in r.get("result", []):
            st.d["offset"] = u["update_id"] + 1
            st.dirty = True
            try:
                if "message" in u:
                    handle(st, u["message"], allowed)
                elif "callback_query" in u:
                    handle_button(st, u["callback_query"], allowed)
                elif "channel_post" in u:       # запоминаем каналы бота (нужны номера закрытых каналов)
                    c = u["channel_post"]["chat"]
                    if st.d.setdefault("channels", {}).get(str(c["id"])) != c.get("title"):
                        st.d["channels"][str(c["id"])] = c.get("title")
                        st.dirty = True
            except Exception as e:  # noqa: BLE001 — одна плохая команда не должна ронять бота
                log(f"ошибка обработки: {e}")
        if u_new(st):
            next_check = 0
        try:
            avc_tick(st)
        except Exception as e:  # noqa: BLE001 — сбой опроса отчётов не должен ронять бота
            log(f"avtovincod: опрос отчётов: {type(e).__name__}: {str(e)[:150]}")
        st.save()
    log("время работы вышло")


if __name__ == "__main__":
    main()
