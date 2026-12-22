"""Проверка здоровья сбора торгов (GitHub Actions). Пишет владельцу в личку, только если что-то не так:
  • площадка не ответила (ошибка при сборе);
  • лотов с площадки резко меньше, чем в прошлый раз (вдвое и больше);
  • домашний iMac сегодня не прислал данные.
Одно и то же сообщение за день не повторяется.

    python torgi/health.py <папка inbox> <state-папка>
Данные: inbox/torgi/status.json и inbox/torgi_nis/status.json (пишет iMac),
владельцы — torgi_fav/favs.json (owners), память — torgi_health.json.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

TOKEN = os.environ["TORGI_BOT_TOKEN"]
CHANNELS = {"torgi": "«ТОРГИ» и горящие", "torgi_nis": "НИС (в «ТОРГИ»)", "torgi_scan": "Сканлот (в «ТОРГИ»)",
            "torgi_lux": "дорогие лоты"}
KNOWN = {"ЦДТ", "МЭТС", "ТоргГрупп", "НИС", "Сканлот", "Профит", "АрбБитЛот", "Южная ЭТП", "АукционПРО"}


def kind(s):
    """Вид сбоя по данным сбора (тип ошибки и код ответа), из фиксированного списка."""
    k, code = s.get("kind"), s.get("status")
    if k is None and not s.get("ok"):         # отчёт старой версии сборщика — вид сбоя не угадываем
        return "не ответила (вид сбоя не определён — посмотрите журнал iMac)"
    if k == "tls":
        return "ошибка защищённого соединения (сертификат) — проверьте интернет на iMac, возможна подмена"
    if k == "antibot":
        return ("закрылась проверкой браузера (DDoS-Guard) — в браузере открывается, а программе не отдаёт данные. "
                "Обходить защиту не будем; в «Моих лотах» такие лоты берутся со Сканлота по VIN")
    if k == "parse":
        return "открывается, но карточки лотов не читаются — похоже, изменила сайт"
    if k == "timeout":
        return "не ответила вовремя"
    if k == "http" and isinstance(code, int):
        if code in (403, 429):
            return f"не пускает (ошибка {code})"
        if 400 <= code < 500:
            return f"отклонила запрос (ошибка {code} — похоже, изменила сайт)"
        if code >= 500:
            return f"у площадки сбой на сервере (ошибка {code})"
    if k == "connection":
        return "нет связи"
    return "не ответила"


def now_msk():
    return datetime.utcnow() + timedelta(hours=3)


def main():
    inbox, state = Path(sys.argv[1]), Path(sys.argv[2])
    mem_file = state / "torgi_health.json"
    mem = json.loads(mem_file.read_text()) if mem_file.exists() else {}
    today = now_msk().strftime("%Y-%m-%d")
    problems, chronic = [], []
    for folder, label in CHANNELS.items():
        f = inbox / folder / "status.json"
        if not f.exists():
            if now_msk().hour >= 12:
                problems.append(f"⚠️ {label}: нет отчёта о сборе — iMac ещё ни разу не прислал новые данные")
            continue
        st = json.loads(f.read_text())
        created = str(st.get("created", ""))[:10]
        if created != today:
            if now_msk().hour >= 12:      # сбор в 10:00 и идёт до ~11:30
                problems.append(f"⚠️ {label}: iMac сегодня не прислал данные (последний сбор {created or '—'}). "
                                "Проверьте, что iMac включён и подключён к интернету.")
            continue
        prev = mem.get("counts", {}).get(folder, {})
        for src, s in (st.get("sources") or {}).items():
            if not isinstance(s, dict) or src not in KNOWN:
                continue
            if s.get("ok") and s.get("kind") == "tls":
                problems.append(f"⚠️ {label}: площадка {src} ответила не с первого раза — была {kind(s)}")
            elif not s.get("ok"):
                key = f"{folder}|{src}|antibot"
                if s.get("kind") == "antibot":   # постоянная блокировка — напоминать раз в неделю, не каждый день
                    last = mem.setdefault("chronic", {}).get(key, "")
                    if last and last > (now_msk() - timedelta(days=7)).strftime("%Y-%m-%d"):
                        continue
                    chronic.append(key)       # отметим, только когда сообщение дойдёт
                problems.append(f"❌ {label}: площадка {src} {kind(s)}")
            elif isinstance(prev.get(src), int) and prev[src] >= 50 and s.get("count", 0) < prev[src] / 2:
                problems.append(f"⚠️ {label}: с площадки {src} пришло {s.get('count')} лотов, в прошлый раз {prev[src]} — "
                                "возможно, площадка изменила сайт")
        mem.setdefault("counts", {})[folder] = {k: v.get("count") for k, v in (st.get("sources") or {}).items()
                                                if isinstance(v, dict) and v.get("ok")}
    sig = today + "|" + "|".join(sorted(problems))
    if problems and mem.get("last") != sig:
        owners = []
        fav = state / "torgi_fav" / "favs.json"
        if fav.exists():
            owners = json.loads(fav.read_text()).get("owners", [])
        text = "🩺 Проверка сбора торгов\n\n" + "\n".join(problems) + "\n\nНапишите Claude — он разберётся."
        sent = 0
        for uid in owners:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data={"chat_id": uid, "text": text[:4000]}, timeout=30)
            sent += bool(r.ok and r.json().get("ok"))
        print(f"проблем: {len(problems)}, отправлено владельцам: {sent} из {len(owners)}")
        if sent:
            mem["last"] = sig
            for key in chronic:
                mem.setdefault("chronic", {})[key] = today
    else:
        print(f"проблем: {len(problems)}" + (" (уже сообщалось)" if problems else ""))
    mem["checked"] = now_msk().strftime("%Y-%m-%dT%H:%M")
    mem_file.write_text(json.dumps(mem, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
