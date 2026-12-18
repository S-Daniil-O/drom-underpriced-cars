"""Банкротные торги на домашнем iMac (запуск раз в день из LaunchAgent com.home.torgi).

1. берёт из ветки state список уже опубликованного (torgi/posted.json);
2. запускает torgi_monitor.py --queue: сбор ЦДТ + МЭТС, рынок Drom, фильтры,
   посты с фото для ещё не опубликованных лотов;
3. кладёт очереди в ветку inbox: inbox/torgi/ (все выгодные → «ТОРГИ» «ТОРГИ») и
   inbox/torgi_hot/ (горящие → «Крайние предложения торги»); push запускает
   GitHub Actions torgi-post.yml, который публикует (Telegram из дома недоступен).
   НИС и Сканлот собираются отдельными проходами, но публикуются в те же два канала: их очереди
   сверяются с тем же списком опубликованного (torgi/posted.json). Дорогие лоты — свой канал.

Запуск: python torgi_run.py [--dry-run]  (--dry-run: собрать, но не отправлять)
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
INBOX_REPO = os.path.join(HERE, "inbox_repo")     # клон ветки inbox (общий с autoru_collect.py)
CODE_REPO = os.path.join(HERE, "repo")            # клон main: отсюда берутся свежие скрипты
WORK = os.path.join(HERE, "torgi")                 # torgi/torgi_monitor.py, torgi/data/
QUEUE = os.path.join(WORK, "queue")
QUEUE_HOT = os.path.join(WORK, "queue_hot")     # горящие лоты → канал «Крайние предложения торги»
POSTED = os.path.join(WORK, "data", "posted_from_state.json")
POSTED_HOT = os.path.join(WORK, "data", "posted_hot_from_state.json")
QUEUE_NIS = os.path.join(WORK, "queue_nis")     # НИС (nistp.ru) → канал «ТОРГИ»
QUEUE_NIS_HOT = os.path.join(WORK, "queue_nis_hot")   # горящие НИС → «Крайние предложения торги»
QUEUE_LUX = os.path.join(WORK, "queue_lux")     # канал «дорогие лоты» (со всех площадок, вся Россия)
POSTED_LUX = os.path.join(WORK, "data", "posted_lux_from_state.json")
QUEUE_SCAN_HOT = os.path.join(WORK, "queue_scan_hot")   # крайние предложения со ScanLot → «Крайние предложения торги»
QUEUE_SCAN = os.path.join(WORK, "queue_scan")   # Сканлот (scanlot.ru) → канал «ТОРГИ»
FAVS = os.path.join(WORK, "data", "favs_from_state.json")          # «Мои лоты»
FAV_LOTS = os.path.join(WORK, "queue_fav", "lots.json")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def git(*args):
    return subprocess.run(["git", "-C", INBOX_REPO, *args], check=True, capture_output=True, text=True).stdout


def self_update():
    """Перед запуском взять свежие torgi_monitor.py и torgi_run.py из main (GitHub),
    чтобы правки не нужно было копировать на iMac вручную."""
    try:
        subprocess.run(["git", "-C", CODE_REPO, "pull", "-q", "--ff-only", "origin", "main"],
                       check=True, capture_output=True, text=True, timeout=120)
        for name in ("torgi_monitor.py", "vin_check.py", "lux.py", "etp_profit_ca.pem", "apipoint.py"):   # vin_check.py — проверка VIN для «Моих лотов», lux.py — «дорогие лоты»
            shutil.copy2(os.path.join(CODE_REPO, "torgi", name), os.path.join(WORK, name))
        shutil.copy2(os.path.join(CODE_REPO, "home", "mets_watch.py"), os.path.join(HERE, "mets_watch.py"))
        new_run = os.path.join(CODE_REPO, "home", "torgi_run.py")
        me = os.path.join(HERE, "torgi_run.py")
        changed = open(new_run, "rb").read() != open(me, "rb").read()
        shutil.copy2(new_run, me)
        if changed:                # новая версия этого скрипта должна работать уже в этом запуске
            log("скрипт запуска обновлён — перезапускаюсь")
            os.execv(sys.executable, [sys.executable, "-u", me] + [a for a in sys.argv[1:]])
        rev = subprocess.run(["git", "-C", CODE_REPO, "log", "--oneline", "-1"], capture_output=True, text=True).stdout.strip()
        log(f"скрипты обновлены из GitHub: {rev}")
    except (subprocess.SubprocessError, OSError) as e:
        log(f"обновить скрипты не удалось, работаю на текущих: {e}")


def start_mets_watch(dry):
    """Заявки по лотам МЭТС из «Моих лотов» в течение дня (GitHub МЭТС не открывает) — фоновый процесс
    до 09:50 завтра; второй экземпляр сам не запустится (замок mets_watch.lock)."""
    script = os.path.join(HERE, "mets_watch.py")
    if dry or not os.path.exists(script):
        return
    out = open(os.path.join(HERE, "mets_watch.log"), "a")
    subprocess.Popen([sys.executable, "-u", script], cwd=HERE, stdout=out, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    log("фоновая проверка заявок МЭТС запущена (журнал mets_watch.log)")


def main():
    dry = "--dry-run" in sys.argv
    if "--no-update" not in sys.argv:
        self_update()
    start_mets_watch(dry)
    os.makedirs(os.path.dirname(POSTED), exist_ok=True)
    git("fetch", "-q", "origin", "state")
    with open(POSTED, "w") as f:
        f.write(git("show", "origin/state:torgi/posted.json"))
    try:
        hot_posted = git("show", "origin/state:torgi_hot/posted.json")
    except subprocess.CalledProcessError:
        hot_posted = "{}"
    with open(POSTED_HOT, "w") as f:
        f.write(hot_posted)
    try:
        favs = git("show", "origin/state:torgi_fav/favs.json")
    except subprocess.CalledProcessError:
        favs = "{}"
    with open(FAVS, "w") as f:
        f.write(favs)
    log("списки опубликованного взяты из ветки state")

    shutil.rmtree(QUEUE, ignore_errors=True)
    shutil.rmtree(QUEUE_HOT, ignore_errors=True)
    env = dict(os.environ, TORGI_POSTED_FILE=POSTED, TORGI_HOT_POSTED_FILE=POSTED_HOT)
    r = subprocess.run([sys.executable, "-u", os.path.join(WORK, "torgi_monitor.py"),
                        f"--queue={QUEUE}", f"--queue-hot={QUEUE_HOT}",
                        f"--active={os.path.join(QUEUE, 'active.json')}"], cwd=WORK, env=env)
    # НИС: свои правила отбора (от 2005 года, мягче порог), публикуется в «ТОРГИ» и «Крайние предложения»
    shutil.rmtree(QUEUE_NIS, ignore_errors=True)
    shutil.rmtree(QUEUE_NIS_HOT, ignore_errors=True)
    subprocess.run([sys.executable, "-u", os.path.join(WORK, "torgi_monitor.py"), "--source=nis", f"--queue={QUEUE_NIS}",
                    f"--queue-hot={QUEUE_NIS_HOT}", f"--active={os.path.join(QUEUE_NIS, 'active.json')}"], cwd=WORK, env=env)
    # «Мои лоты»: график и заявки по избранным — для уведомлений на GitHub
    subprocess.run([sys.executable, "-u", os.path.join(WORK, "torgi_monitor.py"), f"--fav-lots={FAVS},{FAV_LOTS}"],
                   cwd=WORK, env=env)
    if r.returncode != 0 or not os.path.exists(os.path.join(QUEUE, "queue.json")):
        log(f"сбор не удался (код {r.returncode}) — очередь не отправлена")
        sys.exit(1)
    if dry:
        log(f"--dry-run: очередь в {QUEUE}, не отправляю")
        return

    lock = open(os.path.join(HERE, "inbox.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)  # autoru_collect.py и drom_sweep.py пишут в тот же клон
    git("fetch", "-q", "origin", "inbox")
    git("reset", "-q", "--hard", "origin/inbox")
    for src, name in ((QUEUE, "torgi"), (QUEUE_HOT, "torgi_hot"), (os.path.dirname(FAV_LOTS), "torgi_fav"), (QUEUE_NIS, "torgi_nis"),
                      (QUEUE_NIS_HOT, "torgi_nis_hot")):
        dest = os.path.join(INBOX_REPO, "inbox", name)
        shutil.rmtree(dest, ignore_errors=True)
        if os.path.exists(src):
            shutil.copytree(src, dest)
    git("add", "-A", *[p for p in ("inbox/torgi", "inbox/torgi_hot", "inbox/torgi_fav", "inbox/torgi_nis", "inbox/torgi_nis_hot")
                         if os.path.exists(os.path.join(INBOX_REPO, p)) or git("ls-files", p).strip()])
    if git("status", "--porcelain").strip():
        git("commit", "-q", "-m", "inbox: torgi")
        git("push", "-q", "origin", "HEAD:inbox")
        log("очередь торгов отправлена в ветку inbox → GitHub опубликует")
    else:
        log("очередь не изменилась")
    lock.close()

    run_lux(env)

    # «Торги Сканлот» — после отправки остальных каналов: сверка цен с Дромом для тысяч лотов
    # бывает долгой и не должна задерживать основной канал, «горящие» и НИС.
    # Сканлот временно не отвечает — повторяем через SCAN_RETRY_MIN минут (до SCAN_TRIES раз)
    for attempt in range(1, SCAN_TRIES + 1):
        run_scan(env)
        if source_ok(QUEUE_SCAN, "Сканлот"):
            break
        if attempt < SCAN_TRIES:
            log(f"Сканлот не ответил — повтор через {SCAN_RETRY_MIN} мин (попытка {attempt + 1} из {SCAN_TRIES})")
            time.sleep(SCAN_RETRY_MIN * 60)
    if not source_ok(QUEUE_LUX, "Сканлот") and source_ok(QUEUE_SCAN, "Сканлот"):
        log("«дорогие лоты»: Сканлот снова отвечает — собираю ещё раз")
        run_lux(env)


SCAN_TRIES = 3
SCAN_RETRY_MIN = 40


def source_ok(queue, name):
    """Площадка в отчёте сбора (status.json) ответила. Нет отчёта или площадки в нём — сбор не удался."""
    try:
        with open(os.path.join(queue, "status.json")) as f:
            s = json.load(f).get("sources", {}).get(name)
    except (OSError, ValueError) as e:
        log(f"{name}: нет отчёта о сборе в {os.path.basename(queue)} ({type(e).__name__})")
        return False
    return isinstance(s, dict) and bool(s.get("ok"))


def run_lux(env):
    # «Дорогие лоты» — после отправки основных каналов; сбой здесь ничего больше не задевает
    try:
        try:
            lux_posted = git("show", "origin/state:torgi_lux/posted.json")
        except subprocess.CalledProcessError:
            lux_posted = "{}"
        with open(POSTED_LUX, "w") as f:
            f.write(lux_posted)
        shutil.rmtree(QUEUE_LUX, ignore_errors=True)
        subprocess.run([sys.executable, "-u", os.path.join(WORK, "lux.py"), "daily", QUEUE_LUX, POSTED_LUX,
                        os.path.join(QUEUE, "active.json"), os.path.join(QUEUE_NIS, "active.json")],
                       cwd=WORK, env=env, timeout=2 * 3600)
        if os.path.exists(os.path.join(QUEUE_LUX, "queue.json")):
            lock = open(os.path.join(HERE, "inbox.lock"), "w")
            fcntl.flock(lock, fcntl.LOCK_EX)
            git("fetch", "-q", "origin", "inbox")
            git("reset", "-q", "--hard", "origin/inbox")
            dest = os.path.join(INBOX_REPO, "inbox", "torgi_lux")
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(QUEUE_LUX, dest)
            git("add", "-A", "inbox/torgi_lux")
            if git("status", "--porcelain").strip():
                git("commit", "-q", "-m", "inbox: torgi_lux")
                git("push", "-q", "origin", "HEAD:inbox")
                log("очередь «дорогие лоты» отправлена в ветку inbox → GitHub опубликует")
            lock.close()
    except Exception as e:  # noqa: BLE001
        log(f"«дорогие лоты» не собраны: {type(e).__name__}: {e}")


def run_scan(env):
    # Сканлот: те же правила, что для НИС, публикуется в «ТОРГИ» и «Крайние предложения»
    shutil.rmtree(QUEUE_SCAN, ignore_errors=True)
    shutil.rmtree(QUEUE_SCAN_HOT, ignore_errors=True)
    subprocess.run([sys.executable, "-u", os.path.join(WORK, "torgi_monitor.py"), "--source=scan", f"--queue={QUEUE_SCAN}",
                    f"--queue-hot={QUEUE_SCAN_HOT}",
                    f"--active={os.path.join(QUEUE_SCAN, 'active.json')}"], cwd=WORK, env=env)
    lock = open(os.path.join(HERE, "inbox.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    git("fetch", "-q", "origin", "inbox")
    git("reset", "-q", "--hard", "origin/inbox")
    for src, name in ((QUEUE_SCAN, "torgi_scan"), (QUEUE_SCAN_HOT, "torgi_scan_hot")):
        dest = os.path.join(INBOX_REPO, "inbox", name)
        shutil.rmtree(dest, ignore_errors=True)
        if os.path.exists(src):
            shutil.copytree(src, dest)
        if os.path.exists(dest) or git("ls-files", f"inbox/{name}").strip():
            git("add", "-A", f"inbox/{name}")
    if git("status", "--porcelain").strip():
        git("commit", "-q", "-m", "inbox: torgi_scan")
        git("push", "-q", "origin", "HEAD:inbox")
        log("очередь «Торги Сканлот» отправлена в ветку inbox → GitHub опубликует")
    else:
        log("очередь «Торги Сканлот» не изменилась")
    lock.close()


if __name__ == "__main__":
    main()
