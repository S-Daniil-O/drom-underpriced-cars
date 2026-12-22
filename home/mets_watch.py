"""Заявки и статус лотов МЭТС из «Моих лотов» — с домашнего iMac в течение дня.

МЭТС не пускает серверы GitHub (зарубежные адреса), поэтому бот сам площадку не открывает.
Этот скрипт запускает torgi_run.py в фоне; он работает до 09:50 следующего утра:
  • обычно проверяет лоты раз в 15 минут;
  • в последние 20 минут периода, первые 5 минут нового и в последние сутки периода, где уже есть заявки или цена дошла до вашей, —
    каждую минуту;
  • изменения кладёт в ветку inbox (inbox/mets_live.json) — бот на GitHub читает его каждую минуту.
Telegram из дома недоступен, поэтому через ветку, а не напрямую.
"""
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
INBOX_REPO = os.path.join(HERE, "inbox_repo")
WORK = os.path.join(HERE, "torgi")
OUT = "inbox/mets_live.json"
END_WATCH_MIN = 20
FIGHT_HOURS = 24
FAVS_EVERY_SEC = 900

sys.path.insert(0, WORK)
import torgi_monitor as tm  # noqa: E402


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "[МЭТС]", msg, flush=True)


def git(*args):
    return subprocess.run(["git", "-C", INBOX_REPO, *args], check=True, capture_output=True, text=True,
                          timeout=120).stdout


def parse_dt(s):
    try:
        return datetime.strptime(s, "%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return None


def now_msk():
    return datetime.utcnow() + timedelta(hours=3)


def load_lots():
    git("fetch", "-q", "origin", "state")
    favs = json.loads(git("show", "origin/state:torgi_fav/favs.json"))
    return {k: v for k, v in favs.get("lots", {}).items()
            if k.startswith("mets-") and not v.get("ended") and not v.get("removed") and v.get("url")}


def urgent(v, now):
    """Нужна ли поминутная проверка: конец/начало периода или последние сутки периода с заявками."""
    for r in v.get("sched") or []:
        a, b = parse_dt(r[0]), parse_dt(r[1])
        if a and b and a <= now < b:
            if now - a <= timedelta(minutes=5) or b - now <= timedelta(minutes=END_WATCH_MIN):
                return True
            hot = (isinstance(v.get("requests"), int) and v["requests"] > 0) or (v.get("target") and r[2] <= v["target"])
            return bool(hot) and b - now <= timedelta(hours=FIGHT_HOURS)
    return False


def push(data):
    lock = open(os.path.join(HERE, "inbox.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        git("fetch", "-q", "origin", "inbox")
        git("reset", "-q", "--hard", "origin/inbox")
        with open(os.path.join(INBOX_REPO, OUT), "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        git("add", OUT)
        if git("status", "--porcelain").strip():
            git("commit", "-q", "-m", "inbox: mets_live")
            git("push", "-q", "origin", "HEAD:inbox")
            return True
    finally:
        lock.close()
    return False


def main():
    me = open(os.path.join(HERE, "mets_watch.lock"), "w")
    try:
        fcntl.flock(me, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("уже работает — второй не запускаю")
        return
    tomorrow = (now_msk() + timedelta(days=1)).replace(hour=9, minute=50, second=0, microsecond=0)
    stop = time.time() + (tomorrow - now_msk()).total_seconds()
    lots, lots_at, last, sent, next_all = {}, 0, {}, None, 0
    log(f"старт, работаю до {tomorrow:%d.%m %H:%M}")
    while time.time() < stop:
        try:
            if time.time() - lots_at > FAVS_EVERY_SEC:
                lots, lots_at = load_lots(), time.time()
            now = now_msk()
            due = list(lots) if time.time() >= next_all else [k for k, v in lots.items() if urgent(v, now)]
            if time.time() >= next_all:
                next_all = time.time() + FAVS_EVERY_SEC
            for lid in due:
                d = {"url": lots[lid]["url"], "source": "МЭТС"}
                try:
                    tm.mets_start_price(d)
                except Exception as e:  # noqa: BLE001 — сбой одного лота не останавливает остальные
                    log(f"{lid}: {type(e).__name__}")
                    continue
                if d.get("requests") is None and not d.get("status"):
                    continue
                last[lid] = {"requests": d.get("requests"), "status": d.get("status"),
                             "at": now_msk().strftime("%Y-%m-%dT%H:%M")}
                if not lots[lid].get("sched") and d.get("schedule"):     # новый лот: бот ещё не знает графика
                    last[lid].update(schedule=d["schedule"], name=tm.car_title(d.get("title") or ""), vin=d.get("page_vin"))
            data = {k: x for k, x in last.items() if k in lots}
            sig = json.dumps({k: (x["requests"], x["status"]) for k, x in data.items()}, sort_keys=True)
            # пишем при изменениях и раз в 15 минут (метка свежести для бота)
            if data and (sig != sent or due == list(lots)):
                if push({"updated": now_msk().strftime("%Y-%m-%dT%H:%M"), "lots": data}):
                    log(f"отправлено: {len(data)} лотов" + (" (изменения)" if sig != sent else ""))
                sent = sig
        except Exception as e:  # noqa: BLE001 — сеть/git: подождать и продолжить
            log(f"ошибка: {type(e).__name__}: {str(e)[:150]}")
        time.sleep(60)
    log("рабочий день закончился")


if __name__ == "__main__":
    main()
