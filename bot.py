#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Бот-контролёр рекламы для Telegram-группы.

Следит за постами рекламодателей в группе и пишет администратору,
если рекламодатель публикуется чаще, чем ему разрешено.

Как считается лимит: не по календарным суткам, а по «скользящему окну».
Например, лимит «1 пост за 22 часа» значит: между двумя постами
должно пройти не меньше 22 часов. Пост в 01:00 и следующий в 00:00
на другой день (23 часа) — это нормально, а не дубль.

Режимы запуска:
  python bot.py          — работает постоянно (компьютер или сервер)
  python bot.py --once   — забирает накопившиеся сообщения, проверяет
                           и завершается (для GitHub Actions по расписанию)
"""

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests


# ---------------------------------------------------------------- настройки

def load_dotenv(path=".env"):
    """Прочитать настройки из файла .env, если он есть."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()


def _int_set(raw):
    return {int(x) for x in re.split(r"[,\s;]+", raw or "")
            if x.strip().lstrip("-").isdigit()}


TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_IDS = _int_set(os.environ.get("ADMIN_IDS"))
GROUP_IDS = _int_set(os.environ.get("GROUP_IDS"))          # пусто = все группы
TZ_NAME = os.environ.get("TIMEZONE", "Asia/Tashkent")
TZ = ZoneInfo(TZ_NAME)
TZ_LABEL = "по Ташкенту" if TZ_NAME == "Asia/Tashkent" else TZ_NAME
DATA_FILE = os.environ.get("DATA_FILE", "data.json")
DEFAULT_LIMIT = int(os.environ.get("DEFAULT_LIMIT", "1"))
DEFAULT_WINDOW = float(os.environ.get("DEFAULT_WINDOW_HOURS", "22"))
MATCH_MENTIONS = os.environ.get("MATCH_MENTIONS", "1").strip().lower() not in (
    "0", "false", "no", "нет", "off")
KEEP_DAYS = 60                                            # сколько дней хранить историю

API_URL = f"https://api.telegram.org/bot{TOKEN}/"
log = logging.getLogger("ad-monitor")


# ---------------------------------------------------------------- Telegram API

def api(method, **params):
    for k, v in list(params.items()):
        if isinstance(v, (list, dict)):
            params[k] = json.dumps(v)
    r = requests.post(API_URL + method, data=params, timeout=90)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"{method}: {j.get('description')}")
    return j["result"]


def _split(text, size=3900):
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > size and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


def send(chat_id, text):
    for chunk in _split(text):
        try:
            api("sendMessage", chat_id=chat_id, text=chunk, parse_mode="HTML",
                link_preview_options={"is_disabled": True})
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось отправить сообщение %s: %s", chat_id, e)


def notify_admins(text):
    for admin in ADMIN_IDS:
        send(admin, text)


# ---------------------------------------------------------------- данные

def load_data():
    data = {}
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
    data.setdefault("offset", 0)
    data.setdefault("advertisers", {})
    data.setdefault("posts", [])
    data.setdefault("chats", {})
    data.setdefault("notify_all", False)
    for adv in data["advertisers"].values():
        for i, acc in enumerate(adv["accounts"]):
            if re.fullmatch(r"\d{11,15}", acc):      # раньше длинный номер считался ID
                adv["accounts"][i] = "tel:" + acc
                if adv.get("name") in (f"ID {acc}", "@" + acc):
                    adv["name"] = show_account("tel:" + acc)
    return data


def save_data(data):
    border = time.time() - KEEP_DAYS * 86400
    data["posts"] = [p for p in data["posts"] if p["ts"] >= border]
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_FILE)


# ---------------------------------------------------------------- форматирование

def esc(s):
    return html.escape(str(s), quote=False)


def fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")


def fmt_dur(sec):
    sec = int(round(abs(sec)))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d:
        parts.append(f"{d} д")
    if h:
        parts.append(f"{h} ч")
    if m or not parts:
        parts.append(f"{m} мин")
    return " ".join(parts)


def fmt_h(hours):
    return f"{hours:g} ч"


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} {few}"
    return f"{n} {many}"


def posts_word(n):
    return plural(n, "пост", "поста", "постов")


def rule_text(adv):
    s = f"{posts_word(adv['limit'])} за {fmt_h(adv['window'])}"
    if adv.get("gap"):
        s += f", между постами не меньше {fmt_h(adv['gap'])}"
    return s


# ---------------------------------------------------------------- аккаунты

USERNAME = r"[A-Za-z][A-Za-z0-9_]{3,31}"
PHONE_RE = re.compile(r"\+?\d[\d\s\-().]{6,}\d")
TME_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:s/)?(" + USERNAME + r")",
                    re.IGNORECASE)
AT_RE = re.compile(r"(?<![\w.@])@(" + USERNAME + r")")


def norm_account(raw):
    """@Shop, shop, t.me/shop, https://t.me/shop → 'shop'; ID → '123…';
    всё остальное (телефон, сайт, t.me/+приглашение) → 'kw:фрагмент'."""
    a = raw.strip().strip(",")
    if not a:
        return None
    m = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:s/)?(" + USERNAME + r")/?",
                     a, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    if a.startswith("@") and re.fullmatch(USERNAME, a[1:]):
        return a[1:].lower()
    digits = re.sub(r"\D", "", a)
    if re.fullmatch(r"\+?[\d\-().]+", a) and (a.startswith("+") or len(digits) >= 11) \
            and len(digits) >= 9:
        return "tel:" + digits
    if re.fullmatch(r"-?\d{5,}", a):
        return a
    if re.fullmatch(USERNAME, a):
        return a.lower()
    if len(a) >= 3:
        return "kw:" + a.lower()
    return None


def show_account(acc):
    if acc.startswith("tel:"):
        return "тел. +" + acc[4:]
    if acc.startswith("kw:"):
        return f"«{acc[3:]}»"
    if acc.lstrip("-").isdigit():
        return f"ID {acc}"
    return "@" + acc


def find_key(data, accounts):
    for key, adv in data["advertisers"].items():
        if set(adv["accounts"]) & set(accounts):
            return key
    return None


# ---------------------------------------------------------------- распознавание рекламы

def collect_signals(msg):
    """Собрать всё, по чему пост можно связать с рекламодателем.
    Возвращает ({идентификатор: как найден}, весь текст поста в нижнем регистре)."""
    ids = {}

    def add(val, reason, weak=False):
        if val is None or val == "" or (weak and not MATCH_MENTIONS):
            return
        ids.setdefault(str(val).lower().lstrip("@"), reason)

    def add_obj(obj, reason, weak=False):
        if obj:
            add(obj.get("id"), reason, weak)
            add(obj.get("username"), reason, weak)

    add_obj(msg.get("from"), "автор поста")
    add_obj(msg.get("sender_chat"), "опубликовано от имени")
    origin = msg.get("forward_origin") or {}
    for k in ("sender_user", "chat", "sender_chat"):
        add_obj(origin.get(k), "переслано от")
    add_obj(msg.get("forward_from"), "переслано от")
    add_obj(msg.get("forward_from_chat"), "переслано от")
    add_obj(msg.get("via_bot"), "через бота")

    text = msg.get("text") or msg.get("caption") or ""
    parts = [text]
    for e in (msg.get("entities") or []) + (msg.get("caption_entities") or []):
        if e.get("type") == "text_link":
            parts.append(e.get("url", ""))
        elif e.get("type") == "text_mention":
            add_obj(e.get("user"), "упоминание", weak=True)
    for row in (msg.get("reply_markup") or {}).get("inline_keyboard") or []:
        for button in row:
            if button.get("url"):
                parts.append(button["url"])
    blob = "\n".join(parts)
    for m in AT_RE.finditer(blob):
        add(m.group(1), "упоминание", weak=True)
    for m in TME_RE.finditer(blob):
        add(m.group(1), "ссылка", weak=True)
    phones = {re.sub(r"\D", "", m.group(0)) for m in PHONE_RE.finditer(blob)}
    return ids, blob.lower(), phones


def find_advertisers(data, msg):
    ids, blob, phones = collect_signals(msg)
    found = []
    for key, adv in data["advertisers"].items():
        for acc in adv["accounts"]:
            if acc.startswith("tel:"):
                tail = acc[4:][-9:]       # последние 9 цифр: +7 961…, 8 961…, +998 90…
                if MATCH_MENTIONS and any(p.endswith(tail) for p in phones):
                    found.append((key, f"в тексте есть телефон +{acc[4:]}"))
                    break
            elif acc.startswith("kw:"):
                if MATCH_MENTIONS and acc[3:] in blob:
                    found.append((key, f"в тексте есть «{acc[3:]}»"))
                    break
            elif acc in ids:
                found.append((key, f"{ids[acc]} {show_account(acc)}"))
                break
    return found


# ---------------------------------------------------------------- проверка лимитов

def next_allowed(adv, times):
    """Самое раннее время, когда следующий пост уже не нарушит лимит."""
    if not times:
        return None
    times = sorted(times)
    window = adv["window"] * 3600
    limit = adv["limit"]
    nxt = times[-limit] + window if len(times) >= limit else 0
    if adv.get("gap"):
        nxt = max(nxt, times[-1] + adv["gap"] * 3600)
    return nxt


def evaluate(adv, prev, ts):
    """prev — время предыдущих постов (unix), ts — время нового поста."""
    window = adv["window"] * 3600
    in_window = [t for t in prev if ts - window < t <= ts]
    problems = []
    if len(in_window) + 1 > adv["limit"]:
        problems.append(f"это {len(in_window) + 1}-й пост за {fmt_h(adv['window'])}, "
                        f"а разрешено {posts_word(adv['limit'])}")
    last = max(prev) if prev else None
    if adv.get("gap") and last is not None and ts - last < adv["gap"] * 3600:
        problems.append(f"после прошлого поста прошло {fmt_dur(ts - last)}, "
                        f"а нужно не меньше {fmt_h(adv['gap'])}")
    return problems, last


def msg_link(chat, msg_id):
    if chat.get("username"):
        return f"https://t.me/{chat['username']}/{msg_id}"
    cid = str(chat["id"])
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{msg_id}"
    return None


SERVICE_KEYS = ("new_chat_members", "left_chat_member", "pinned_message", "new_chat_title",
                "new_chat_photo", "delete_chat_photo", "group_chat_created",
                "supergroup_chat_created", "migrate_to_chat_id", "migrate_from_chat_id")


def handle_group_message(data, msg):
    chat = msg["chat"]
    cid = chat["id"]
    if GROUP_IDS and cid not in GROUP_IDS:
        return
    data["chats"][str(cid)] = {"title": chat.get("title", ""), "username": chat.get("username")}
    if any(k in msg for k in SERVICE_KEYS):
        return

    found = find_advertisers(data, msg)
    if not found:
        return
    ts, mid, album = msg["date"], msg["message_id"], msg.get("media_group_id")

    for key, reason in found:
        adv = data["advertisers"][key]
        same = [p for p in data["posts"] if p["adv"] == key and p["chat"] == cid]
        # уже учтён (повторная обработка или следующая картинка того же альбома)
        if any(p["msg"] == mid or (album and p.get("album") == album) for p in same):
            continue
        prev = sorted(p["ts"] for p in same if not p.get("forgotten") and p["ts"] <= ts)
        problems, last = evaluate(adv, prev, ts)

        post = {"adv": key, "chat": cid, "msg": mid, "ts": ts, "violation": bool(problems)}
        if album:
            post["album"] = album
        link = msg_link(chat, mid)
        if link:
            post["link"] = link
        data["posts"].append(post)
        log.info("Пост %s: %s, %s", adv["name"], fmt_time(ts),
                 "НАРУШЕНИЕ" if problems else "ок")

        if problems or data.get("notify_all"):
            nxt = next_allowed(adv, prev + [ts])
            head = (f"⚠️ <b>Нарушение лимита: {esc(adv['name'])}</b>" if problems
                    else f"✅ <b>Рекламный пост учтён: {esc(adv['name'])}</b>")
            lines = [head]
            if len(data["chats"]) > 1:
                lines.append(f"Группа: {esc(chat.get('title', cid))}")
            post_ref = f'<a href="{link}">пост</a>' if link else "пост"
            lines.append(f"Опубликован {post_ref}: {fmt_time(ts)} ({TZ_LABEL})")
            lines.append(f"Как узнал: {esc(reason)}")
            lines.append(f"Лимит: {rule_text(adv)}")
            if last is not None:
                lines.append(f"Предыдущий пост: {fmt_time(last)}, {fmt_dur(ts - last)} назад")
            else:
                lines.append("Предыдущих постов не было")
            for p in problems:
                lines.append(f"❗ {esc(p)}")
            if nxt:
                lines.append(f"Следующий пост можно не раньше: <b>{fmt_time(nxt)}</b>")
            notify_admins("\n".join(lines))


def handle_membership(data, upd):
    chat = upd["chat"]
    status = upd["new_chat_member"]["status"]
    title = esc(chat.get("title") or chat["id"])
    if chat["type"] not in ("group", "supergroup", "channel"):
        return
    if status == "administrator":
        data["chats"][str(chat["id"])] = {"title": chat.get("title", ""),
                                          "username": chat.get("username")}
        notify_admins(f"Меня сделали администратором в «{title}» "
                      f"(ID <code>{chat['id']}</code>). Начинаю следить за рекламой.")
    elif status == "member":
        notify_admins(f"Меня добавили в «{title}» (ID <code>{chat['id']}</code>).\n"
                      "Сделайте меня администратором группы (права можно не давать никакие) — "
                      "иначе я не увижу все сообщения.")
    elif status in ("left", "kicked"):
        notify_admins(f"Меня удалили из «{title}».")


# ---------------------------------------------------------------- команды администратора

HELP = f"""<b>Контроль рекламы</b>

<b>Добавить рекламодателя</b>
/add @аккаунт [лимит] [окно_часов] [интервал_часов]
• /add @shop — 1 пост за {fmt_h(DEFAULT_WINDOW)} (по умолчанию)
• /add @shop 2 — 2 поста за {fmt_h(DEFAULT_WINDOW)}
• /add @shop 2 22 8 — 2 поста за 22 ч, и между ними не меньше 8 ч
• /add @shop @shop_bot t.me/shopnews — у одного рекламодателя несколько аккаунтов

Вместо @аккаунта можно указать ссылку t.me/…, числовой ID или фрагмент текста, который всегда есть в его рекламе (телефон, сайт). Телефон пишите без пробелов: /add +79612658754

<b>Управление</b>
/limit @shop 2 [окно] [интервал] — изменить лимит
/del @shop — удалить рекламодателя
/list — все рекламодатели, лимиты и когда можно следующий пост
/history @shop — последние посты и интервалы между ними
/forget ссылка_на_пост — не учитывать пост (например, его удалили)
/notify on — сообщать о каждом рекламном посте
/notify off — сообщать только о нарушениях
/chats — в каких группах я работаю

Время показываю {TZ_LABEL}. Лимит считается не по календарным суткам, а от времени предыдущего поста."""


def parse_args(args, with_names=False):
    accounts, nums, names = [], [], {}
    for a in args:
        if re.fullmatch(r"\d{1,3}([.,]\d+)?", a):
            nums.append(float(a.replace(",", ".")))
        else:
            n = norm_account(a)
            if n:
                accounts.append(n)
                names.setdefault(n, a.strip(","))
    return (accounts, nums, names) if with_names else (accounts, nums)


def check_nums(nums):
    if len(nums) > 0 and not 1 <= nums[0] <= 50:
        return "Лимит должен быть от 1 до 50 постов"
    if len(nums) > 1 and not 0.5 <= nums[1] <= 720:
        return "Окно должно быть от 0.5 до 720 часов"
    if len(nums) > 2 and not 0 <= nums[2] <= 720:
        return "Интервал должен быть от 0 до 720 часов"
    if len(nums) > 3:
        return ("Слишком много чисел. Формат: /add @shop [лимит] [окно_часов] [интервал_часов]. "
                "Телефон пишите слитно: +998901234567")
    return None


def apply_nums(adv, nums):
    if len(nums) > 0:
        adv["limit"] = max(1, int(nums[0]))
    if len(nums) > 1:
        adv["window"] = max(0.5, nums[1])
    if len(nums) > 2:
        adv["gap"] = max(0.0, nums[2])


def cmd_add(data, args):
    accounts, nums, names = parse_args(args, with_names=True)
    if not accounts:
        return "Укажите аккаунт: /add @shop [лимит] [окно_часов] [интервал_часов]"
    error = check_nums(nums)
    if error:
        return error
    key = find_key(data, accounts)
    if key:
        adv = data["advertisers"][key]
        for a in accounts:
            if a not in adv["accounts"]:
                adv["accounts"].append(a)
        apply_nums(adv, nums)
        verb = "Обновлён"
    else:
        key = accounts[0]
        raw = names[key]
        name = ("@" + raw.lstrip("@")) if not key.startswith(("kw:", "tel:")) and not key.lstrip("-").isdigit() \
            and not raw.lower().startswith(("http", "t.me", "telegram.me")) else show_account(key)
        adv = {"name": name, "accounts": list(dict.fromkeys(accounts)),
               "limit": DEFAULT_LIMIT, "window": DEFAULT_WINDOW, "gap": 0}
        apply_nums(adv, nums)
        data["advertisers"][key] = adv
        verb = "Добавлен"
    return (f"{verb} рекламодатель <b>{esc(adv['name'])}</b>\n"
            f"Аккаунты: {esc(', '.join(show_account(a) for a in adv['accounts']))}\n"
            f"Лимит: {rule_text(adv)}")


def _get_adv(data, args):
    accounts, nums = parse_args(args)
    key = find_key(data, accounts) if accounts else None
    return key, nums


def cmd_limit(data, args):
    key, nums = _get_adv(data, args)
    if not key:
        return "Не нашёл такого рекламодателя. Список: /list"
    if not nums:
        return "Укажите лимит: /limit @shop 2 [окно_часов] [интервал_часов]"
    error = check_nums(nums)
    if error:
        return error
    adv = data["advertisers"][key]
    apply_nums(adv, nums)
    return f"Лимит для <b>{esc(adv['name'])}</b>: {rule_text(adv)}"


def cmd_del(data, args):
    key, _ = _get_adv(data, args)
    if not key:
        return "Не нашёл такого рекламодателя. Список: /list"
    adv = data["advertisers"].pop(key)
    data["posts"] = [p for p in data["posts"] if p["adv"] != key]
    return f"Удалён рекламодатель <b>{esc(adv['name'])}</b>"


def _status(data, key, now):
    adv = data["advertisers"][key]
    by_chat = {}
    for p in data["posts"]:
        if p["adv"] == key and not p.get("forgotten"):
            by_chat.setdefault(p["chat"], []).append(p["ts"])
    if not by_chat:
        return ["  постов пока не было"]
    out = []
    for cid, times in by_chat.items():
        times.sort()
        prefix = ""
        if len(data["chats"]) > 1:
            prefix = esc(data["chats"].get(str(cid), {}).get("title") or cid) + ": "
        nxt = next_allowed(adv, times)
        state = ("можно публиковать" if not nxt or nxt <= now
                 else f"следующий не раньше {fmt_time(nxt)}")
        out.append(f"  {prefix}последний {fmt_time(times[-1])}, {state}")
    return out


def cmd_list(data, args):
    if not data["advertisers"]:
        return "Рекламодателей пока нет. Добавьте: /add @shop"
    now = time.time()
    lines = [f"<b>Рекламодатели</b> (время {TZ_LABEL})"]
    for key, adv in sorted(data["advertisers"].items(), key=lambda kv: kv[1]["name"].lower()):
        lines.append("")
        lines.append(f"<b>{esc(adv['name'])}</b> — {rule_text(adv)}")
        if len(adv["accounts"]) > 1:
            lines.append("  " + esc(", ".join(show_account(a) for a in adv["accounts"])))
        lines.extend(_status(data, key, now))
    return "\n".join(lines)


def cmd_history(data, args):
    key, nums = _get_adv(data, args)
    if not key:
        return "Укажите рекламодателя: /history @shop"
    adv = data["advertisers"][key]
    count = int(nums[0]) if nums else 10
    posts = sorted((p for p in data["posts"] if p["adv"] == key), key=lambda p: p["ts"])
    if not posts:
        return f"У {esc(adv['name'])} постов пока не было"
    lines = [f"<b>{esc(adv['name'])}</b> — {rule_text(adv)}", f"Последние посты ({TZ_LABEL}):"]
    prev_ts = None
    shown = []
    for p in posts:
        gap = ""
        if not p.get("forgotten"):
            if prev_ts is not None:
                gap = f" (через {fmt_dur(p['ts'] - prev_ts)})"
            prev_ts = p["ts"]
        mark = "🚫 не учитывается" if p.get("forgotten") else ("⚠️" if p["violation"] else "✅")
        when = fmt_time(p["ts"])
        if p.get("link"):
            when = f'<a href="{p["link"]}">{when}</a>'
        shown.append(f"{mark} {when}{gap}")
    lines.extend(shown[-count:])
    return "\n".join(lines)


def cmd_forget(data, args):
    if not args:
        return "Пришлите ссылку на пост: /forget https://t.me/группа/123"
    ref = args[0]
    m = re.search(r"(\d+)/?$", ref)
    if not m:
        return "Не понял ссылку. Пример: /forget https://t.me/группа/123"
    mid = int(m.group(1))
    chat_id = None
    m2 = re.search(r"t\.me/c/(\d+)/", ref)
    if m2:
        chat_id = int("-100" + m2.group(1))
    m3 = re.search(r"t\.me/([A-Za-z][A-Za-z0-9_]{3,})/\d+", ref)
    hits = []
    for p in data["posts"]:
        if p["msg"] != mid:
            continue
        if chat_id is not None and p["chat"] != chat_id:
            continue
        if m3 and m3.group(1).lower() != "c":
            uname = (data["chats"].get(str(p["chat"]), {}).get("username") or "").lower()
            if uname and uname != m3.group(1).lower():
                continue
        hits.append(p)
    if not hits:
        return "Такого поста в учёте нет"
    for p in hits:
        p["forgotten"] = True
    names = {data["advertisers"].get(p["adv"], {}).get("name", p["adv"]) for p in hits}
    return f"Пост больше не учитывается ({esc(', '.join(sorted(names)))})"


def cmd_notify(data, args):
    if args and args[0].lower() in ("on", "вкл", "да", "1"):
        data["notify_all"] = True
        return "Буду сообщать о каждом рекламном посте"
    if args and args[0].lower() in ("off", "выкл", "нет", "0"):
        data["notify_all"] = False
        return "Буду сообщать только о нарушениях"
    state = "о каждом посте" if data.get("notify_all") else "только о нарушениях"
    return f"Сейчас сообщаю {state}. /notify on или /notify off"


def cmd_chats(data, args):
    if not data["chats"]:
        return ("Я пока не видел ни одной группы. Добавьте меня в группу "
                "и сделайте администратором.")
    lines = ["<b>Группы</b>"]
    for cid, c in data["chats"].items():
        name = esc(c.get("title") or "")
        if c.get("username"):
            name += f" (@{esc(c['username'])})"
        lines.append(f"• {name} — ID <code>{cid}</code>")
    return "\n".join(lines)


COMMANDS = {
    "/start": lambda d, a: HELP, "/help": lambda d, a: HELP,
    "/add": cmd_add, "/limit": cmd_limit, "/del": cmd_del, "/list": cmd_list,
    "/history": cmd_history, "/forget": cmd_forget, "/notify": cmd_notify,
    "/chats": cmd_chats,
}


def handle_private(data, msg):
    uid = msg["from"]["id"]
    text = (msg.get("text") or "").strip()
    if uid not in ADMIN_IDS:
        send(uid, "Этот бот только для администратора.\n"
                  f"Ваш Telegram ID: <code>{uid}</code>\n"
                  "Чтобы получить доступ, впишите его в настройку ADMIN_IDS.")
        return
    if not text.startswith("/"):
        send(uid, "Я понимаю только команды. Список: /help")
        return
    cmd, *args = text.split()
    cmd = cmd.split("@")[0].lower()
    handler = COMMANDS.get(cmd)
    if not handler:
        send(uid, "Нет такой команды. Список: /help")
        return
    send(uid, handler(data, args))


# ---------------------------------------------------------------- основной цикл

def process_update(data, upd):
    if "my_chat_member" in upd:
        handle_membership(data, upd["my_chat_member"])
        return
    msg = upd.get("message") or upd.get("channel_post")
    if not msg:
        return
    chat_type = msg["chat"]["type"]
    if chat_type == "private":
        handle_private(data, msg)
    elif chat_type in ("group", "supergroup", "channel"):
        handle_group_message(data, msg)


def run(once=False):
    if not TOKEN:
        sys.exit("Не задан BOT_TOKEN (токен от @BotFather)")
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS пуст — уведомления никому не придут. "
                    "Напишите боту /start, он покажет ваш ID.")
    data = load_data()
    allowed = ["message", "channel_post", "my_chat_member"]
    errors = 0
    while True:
        try:
            updates = api("getUpdates", offset=data["offset"], timeout=0 if once else 50,
                          allowed_updates=allowed)
            errors = 0
        except Exception as e:  # noqa: BLE001
            errors += 1
            log.error("Ошибка связи с Telegram: %s", e)
            if "Conflict" in str(e):
                log.error("Похоже, бот уже запущен где-то ещё (или у него настроен webhook). "
                          "Одновременно должен работать только один экземпляр.")
            if once and errors >= 3:
                sys.exit(1)
            time.sleep(min(60, 5 * errors))
            continue
        for upd in updates:
            data["offset"] = upd["update_id"] + 1
            try:
                process_update(data, upd)
            except Exception:  # noqa: BLE001
                log.exception("Ошибка при обработке сообщения")
        if updates:
            save_data(data)
        elif once:
            break
    log.info("Проверка завершена")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Контроль рекламы в Telegram-группе")
    parser.add_argument("--once", action="store_true",
                        help="обработать накопившиеся сообщения и выйти (для GitHub Actions)")
    opts = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        run(once=opts.once)
    except KeyboardInterrupt:
        pass
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Бот-контролёр рекламы для Telegram-группы.

Следит за постами рекламодателей в группе и пишет администратору,
если рекламодатель публикуется чаще, чем ему разрешено.

Как считается лимит: не по календарным суткам, а по «скользящему окну».
Например, лимит «1 пост за 22 часа» значит: между двумя постами
должно пройти не меньше 22 часов. Пост в 01:00 и следующий в 00:00
на другой день (23 часа) — это нормально, а не дубль.

Режимы запуска:
  python bot.py          — работает постоянно (компьютер или сервер)
  python bot.py --once   — забирает накопившиеся сообщения, проверяет
                           и завершается (для GitHub Actions по расписанию)
"""

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests


# ---------------------------------------------------------------- настройки

def load_dotenv(path=".env"):
    """Прочитать настройки из файла .env, если он есть."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()


def _int_set(raw):
    return {int(x) for x in re.split(r"[,\s;]+", raw or "")
            if x.strip().lstrip("-").isdigit()}


TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_IDS = _int_set(os.environ.get("ADMIN_IDS"))
GROUP_IDS = _int_set(os.environ.get("GROUP_IDS"))          # пусто = все группы
TZ_NAME = os.environ.get("TIMEZONE", "Asia/Tashkent")
TZ = ZoneInfo(TZ_NAME)
TZ_LABEL = "по Ташкенту" if TZ_NAME == "Asia/Tashkent" else TZ_NAME
DATA_FILE = os.environ.get("DATA_FILE", "data.json")
DEFAULT_LIMIT = int(os.environ.get("DEFAULT_LIMIT", "1"))
DEFAULT_WINDOW = float(os.environ.get("DEFAULT_WINDOW_HOURS", "22"))
MATCH_MENTIONS = os.environ.get("MATCH_MENTIONS", "1").strip().lower() not in (
    "0", "false", "no", "нет", "off")
KEEP_DAYS = 60                                            # сколько дней хранить историю

API_URL = f"https://api.telegram.org/bot{TOKEN}/"
log = logging.getLogger("ad-monitor")


# ---------------------------------------------------------------- Telegram API

def api(method, **params):
    for k, v in list(params.items()):
        if isinstance(v, (list, dict)):
            params[k] = json.dumps(v)
    r = requests.post(API_URL + method, data=params, timeout=90)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"{method}: {j.get('description')}")
    return j["result"]


def _split(text, size=3900):
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > size and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


def send(chat_id, text):
    for chunk in _split(text):
        try:
            api("sendMessage", chat_id=chat_id, text=chunk, parse_mode="HTML",
                link_preview_options={"is_disabled": True})
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось отправить сообщение %s: %s", chat_id, e)


def notify_admins(text):
    for admin in ADMIN_IDS:
        send(admin, text)


# ---------------------------------------------------------------- данные

def load_data():
    data = {}
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
    data.setdefault("offset", 0)
    data.setdefault("advertisers", {})
    data.setdefault("posts", [])
    data.setdefault("chats", {})
    data.setdefault("notify_all", False)
    return data


def save_data(data):
    border = time.time() - KEEP_DAYS * 86400
    data["posts"] = [p for p in data["posts"] if p["ts"] >= border]
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_FILE)


# ---------------------------------------------------------------- форматирование

def esc(s):
    return html.escape(str(s), quote=False)


def fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")


def fmt_dur(sec):
    sec = int(round(abs(sec)))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    parts = []
    if d:
        parts.append(f"{d} д")
    if h:
        parts.append(f"{h} ч")
    if m or not parts:
        parts.append(f"{m} мин")
    return " ".join(parts)


def fmt_h(hours):
    return f"{hours:g} ч"


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} {few}"
    return f"{n} {many}"


def posts_word(n):
    return plural(n, "пост", "поста", "постов")


def rule_text(adv):
    s = f"{posts_word(adv['limit'])} за {fmt_h(adv['window'])}"
    if adv.get("gap"):
        s += f", между постами не меньше {fmt_h(adv['gap'])}"
    return s


# ---------------------------------------------------------------- аккаунты

USERNAME = r"[A-Za-z][A-Za-z0-9_]{3,31}"
TME_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:s/)?(" + USERNAME + r")",
                    re.IGNORECASE)
AT_RE = re.compile(r"(?<![\w.@])@(" + USERNAME + r")")


def norm_account(raw):
    """@Shop, shop, t.me/shop, https://t.me/shop → 'shop'; ID → '123…';
    всё остальное (телефон, сайт, t.me/+приглашение) → 'kw:фрагмент'."""
    a = raw.strip().strip(",")
    if not a:
        return None
    m = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?:s/)?(" + USERNAME + r")/?",
                     a, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    if a.startswith("@") and re.fullmatch(USERNAME, a[1:]):
        return a[1:].lower()
    if re.fullmatch(r"-?\d{5,}", a):
        return a
    if re.fullmatch(USERNAME, a):
        return a.lower()
    if len(a) >= 3:
        return "kw:" + a.lower()
    return None


def show_account(acc):
    if acc.startswith("kw:"):
        return f"«{acc[3:]}»"
    if acc.lstrip("-").isdigit():
        return f"ID {acc}"
    return "@" + acc


def find_key(data, accounts):
    for key, adv in data["advertisers"].items():
        if set(adv["accounts"]) & set(accounts):
            return key
    return None


# ---------------------------------------------------------------- распознавание рекламы

def collect_signals(msg):
    """Собрать всё, по чему пост можно связать с рекламодателем.
    Возвращает ({идентификатор: как найден}, весь текст поста в нижнем регистре)."""
    ids = {}

    def add(val, reason, weak=False):
        if val is None or val == "" or (weak and not MATCH_MENTIONS):
            return
        ids.setdefault(str(val).lower().lstrip("@"), reason)

    def add_obj(obj, reason, weak=False):
        if obj:
            add(obj.get("id"), reason, weak)
            add(obj.get("username"), reason, weak)

    add_obj(msg.get("from"), "автор поста")
    add_obj(msg.get("sender_chat"), "опубликовано от имени")
    origin = msg.get("forward_origin") or {}
    for k in ("sender_user", "chat", "sender_chat"):
        add_obj(origin.get(k), "переслано от")
    add_obj(msg.get("forward_from"), "переслано от")
    add_obj(msg.get("forward_from_chat"), "переслано от")
    add_obj(msg.get("via_bot"), "через бота")

    text = msg.get("text") or msg.get("caption") or ""
    parts = [text]
    for e in (msg.get("entities") or []) + (msg.get("caption_entities") or []):
        if e.get("type") == "text_link":
            parts.append(e.get("url", ""))
        elif e.get("type") == "text_mention":
            add_obj(e.get("user"), "упоминание", weak=True)
    for row in (msg.get("reply_markup") or {}).get("inline_keyboard") or []:
        for button in row:
            if button.get("url"):
                parts.append(button["url"])
    blob = "\n".join(parts)
    for m in AT_RE.finditer(blob):
        add(m.group(1), "упоминание", weak=True)
    for m in TME_RE.finditer(blob):
        add(m.group(1), "ссылка", weak=True)
    return ids, blob.lower()


def find_advertisers(data, msg):
    ids, blob = collect_signals(msg)
    found = []
    for key, adv in data["advertisers"].items():
        for acc in adv["accounts"]:
            if acc.startswith("kw:"):
                if MATCH_MENTIONS and acc[3:] in blob:
                    found.append((key, f"в тексте есть «{acc[3:]}»"))
                    break
            elif acc in ids:
                found.append((key, f"{ids[acc]} {show_account(acc)}"))
                break
    return found


# ---------------------------------------------------------------- проверка лимитов

def next_allowed(adv, times):
    """Самое раннее время, когда следующий пост уже не нарушит лимит."""
    if not times:
        return None
    times = sorted(times)
    window = adv["window"] * 3600
    limit = adv["limit"]
    nxt = times[-limit] + window if len(times) >= limit else 0
    if adv.get("gap"):
        nxt = max(nxt, times[-1] + adv["gap"] * 3600)
    return nxt


def evaluate(adv, prev, ts):
    """prev — время предыдущих постов (unix), ts — время нового поста."""
    window = adv["window"] * 3600
    in_window = [t for t in prev if ts - window < t <= ts]
    problems = []
    if len(in_window) + 1 > adv["limit"]:
        problems.append(f"это {len(in_window) + 1}-й пост за {fmt_h(adv['window'])}, "
                        f"а разрешено {posts_word(adv['limit'])}")
    last = max(prev) if prev else None
    if adv.get("gap") and last is not None and ts - last < adv["gap"] * 3600:
        problems.append(f"после прошлого поста прошло {fmt_dur(ts - last)}, "
                        f"а нужно не меньше {fmt_h(adv['gap'])}")
    return problems, last


def msg_link(chat, msg_id):
    if chat.get("username"):
        return f"https://t.me/{chat['username']}/{msg_id}"
    cid = str(chat["id"])
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{msg_id}"
    return None


SERVICE_KEYS = ("new_chat_members", "left_chat_member", "pinned_message", "new_chat_title",
                "new_chat_photo", "delete_chat_photo", "group_chat_created",
                "supergroup_chat_created", "migrate_to_chat_id", "migrate_from_chat_id")


def handle_group_message(data, msg):
    chat = msg["chat"]
    cid = chat["id"]
    if GROUP_IDS and cid not in GROUP_IDS:
        return
    data["chats"][str(cid)] = {"title": chat.get("title", ""), "username": chat.get("username")}
    if any(k in msg for k in SERVICE_KEYS):
        return

    found = find_advertisers(data, msg)
    if not found:
        return
    ts, mid, album = msg["date"], msg["message_id"], msg.get("media_group_id")

    for key, reason in found:
        adv = data["advertisers"][key]
        same = [p for p in data["posts"] if p["adv"] == key and p["chat"] == cid]
        # уже учтён (повторная обработка или следующая картинка того же альбома)
        if any(p["msg"] == mid or (album and p.get("album") == album) for p in same):
            continue
        prev = sorted(p["ts"] for p in same if not p.get("forgotten") and p["ts"] <= ts)
        problems, last = evaluate(adv, prev, ts)

        post = {"adv": key, "chat": cid, "msg": mid, "ts": ts, "violation": bool(problems)}
        if album:
            post["album"] = album
        link = msg_link(chat, mid)
        if link:
            post["link"] = link
        data["posts"].append(post)
        log.info("Пост %s: %s, %s", adv["name"], fmt_time(ts),
                 "НАРУШЕНИЕ" if problems else "ок")

        if problems or data.get("notify_all"):
            nxt = next_allowed(adv, prev + [ts])
            head = (f"⚠️ <b>Нарушение лимита: {esc(adv['name'])}</b>" if problems
                    else f"✅ <b>Рекламный пост учтён: {esc(adv['name'])}</b>")
            lines = [head]
            if len(data["chats"]) > 1:
                lines.append(f"Группа: {esc(chat.get('title', cid))}")
            post_ref = f'<a href="{link}">пост</a>' if link else "пост"
            lines.append(f"Опубликован {post_ref}: {fmt_time(ts)} ({TZ_LABEL})")
            lines.append(f"Как узнал: {esc(reason)}")
            lines.append(f"Лимит: {rule_text(adv)}")
            if last is not None:
                lines.append(f"Предыдущий пост: {fmt_time(last)}, {fmt_dur(ts - last)} назад")
            else:
                lines.append("Предыдущих постов не было")
            for p in problems:
                lines.append(f"❗ {esc(p)}")
            if nxt:
                lines.append(f"Следующий пост можно не раньше: <b>{fmt_time(nxt)}</b>")
            notify_admins("\n".join(lines))


def handle_membership(data, upd):
    chat = upd["chat"]
    status = upd["new_chat_member"]["status"]
    title = esc(chat.get("title") or chat["id"])
    if chat["type"] not in ("group", "supergroup", "channel"):
        return
    if status == "administrator":
        data["chats"][str(chat["id"])] = {"title": chat.get("title", ""),
                                          "username": chat.get("username")}
        notify_admins(f"Меня сделали администратором в «{title}» "
                      f"(ID <code>{chat['id']}</code>). Начинаю следить за рекламой.")
    elif status == "member":
        notify_admins(f"Меня добавили в «{title}» (ID <code>{chat['id']}</code>).\n"
                      "Сделайте меня администратором группы (права можно не давать никакие) — "
                      "иначе я не увижу все сообщения.")
    elif status in ("left", "kicked"):
        notify_admins(f"Меня удалили из «{title}».")


# ---------------------------------------------------------------- команды администратора

HELP = f"""<b>Контроль рекламы</b>

<b>Добавить рекламодателя</b>
/add @аккаунт [лимит] [окно_часов] [интервал_часов]
• /add @shop — 1 пост за {fmt_h(DEFAULT_WINDOW)} (по умолчанию)
• /add @shop 2 — 2 поста за {fmt_h(DEFAULT_WINDOW)}
• /add @shop 2 22 8 — 2 поста за 22 ч, и между ними не меньше 8 ч
• /add @shop @shop_bot t.me/shopnews — у одного рекламодателя несколько аккаунтов

Вместо @аккаунта можно указать ссылку t.me/…, числовой ID или фрагмент текста, который всегда есть в его рекламе (телефон, сайт): /add +998901234567

<b>Управление</b>
/limit @shop 2 [окно] [интервал] — изменить лимит
/del @shop — удалить рекламодателя
/list — все рекламодатели, лимиты и когда можно следующий пост
/history @shop — последние посты и интервалы между ними
/forget ссылка_на_пост — не учитывать пост (например, его удалили)
/notify on — сообщать о каждом рекламном посте
/notify off — сообщать только о нарушениях
/chats — в каких группах я работаю

Время показываю {TZ_LABEL}. Лимит считается не по календарным суткам, а от времени предыдущего поста."""


def parse_args(args, with_names=False):
    accounts, nums, names = [], [], {}
    for a in args:
        if re.fullmatch(r"\d{1,3}([.,]\d+)?", a):
            nums.append(float(a.replace(",", ".")))
        else:
            n = norm_account(a)
            if n:
                accounts.append(n)
                names.setdefault(n, a.strip(","))
    return (accounts, nums, names) if with_names else (accounts, nums)


def check_nums(nums):
    if len(nums) > 0 and not 1 <= nums[0] <= 50:
        return "Лимит должен быть от 1 до 50 постов"
    if len(nums) > 1 and not 0.5 <= nums[1] <= 720:
        return "Окно должно быть от 0.5 до 720 часов"
    if len(nums) > 2 and not 0 <= nums[2] <= 720:
        return "Интервал должен быть от 0 до 720 часов"
    if len(nums) > 3:
        return ("Слишком много чисел. Формат: /add @shop [лимит] [окно_часов] [интервал_часов]. "
                "Телефон пишите слитно: +998901234567")
    return None


def apply_nums(adv, nums):
    if len(nums) > 0:
        adv["limit"] = max(1, int(nums[0]))
    if len(nums) > 1:
        adv["window"] = max(0.5, nums[1])
    if len(nums) > 2:
        adv["gap"] = max(0.0, nums[2])


def cmd_add(data, args):
    accounts, nums, names = parse_args(args, with_names=True)
    if not accounts:
        return "Укажите аккаунт: /add @shop [лимит] [окно_часов] [интервал_часов]"
    error = check_nums(nums)
    if error:
        return error
    key = find_key(data, accounts)
    if key:
        adv = data["advertisers"][key]
        for a in accounts:
            if a not in adv["accounts"]:
                adv["accounts"].append(a)
        apply_nums(adv, nums)
        verb = "Обновлён"
    else:
        key = accounts[0]
        raw = names[key]
        name = ("@" + raw.lstrip("@")) if not key.startswith("kw:") and not key.lstrip("-").isdigit() \
            and not raw.lower().startswith(("http", "t.me", "telegram.me")) else show_account(key)
        adv = {"name": name, "accounts": list(dict.fromkeys(accounts)),
               "limit": DEFAULT_LIMIT, "window": DEFAULT_WINDOW, "gap": 0}
        apply_nums(adv, nums)
        data["advertisers"][key] = adv
        verb = "Добавлен"
    return (f"{verb} рекламодатель <b>{esc(adv['name'])}</b>\n"
            f"Аккаунты: {esc(', '.join(show_account(a) for a in adv['accounts']))}\n"
            f"Лимит: {rule_text(adv)}")


def _get_adv(data, args):
    accounts, nums = parse_args(args)
    key = find_key(data, accounts) if accounts else None
    return key, nums


def cmd_limit(data, args):
    key, nums = _get_adv(data, args)
    if not key:
        return "Не нашёл такого рекламодателя. Список: /list"
    if not nums:
        return "Укажите лимит: /limit @shop 2 [окно_часов] [интервал_часов]"
    error = check_nums(nums)
    if error:
        return error
    adv = data["advertisers"][key]
    apply_nums(adv, nums)
    return f"Лимит для <b>{esc(adv['name'])}</b>: {rule_text(adv)}"


def cmd_del(data, args):
    key, _ = _get_adv(data, args)
    if not key:
        return "Не нашёл такого рекламодателя. Список: /list"
    adv = data["advertisers"].pop(key)
    data["posts"] = [p for p in data["posts"] if p["adv"] != key]
    return f"Удалён рекламодатель <b>{esc(adv['name'])}</b>"


def _status(data, key, now):
    adv = data["advertisers"][key]
    by_chat = {}
    for p in data["posts"]:
        if p["adv"] == key and not p.get("forgotten"):
            by_chat.setdefault(p["chat"], []).append(p["ts"])
    if not by_chat:
        return ["  постов пока не было"]
    out = []
    for cid, times in by_chat.items():
        times.sort()
        prefix = ""
        if len(data["chats"]) > 1:
            prefix = esc(data["chats"].get(str(cid), {}).get("title") or cid) + ": "
        nxt = next_allowed(adv, times)
        state = ("можно публиковать" if not nxt or nxt <= now
                 else f"следующий не раньше {fmt_time(nxt)}")
        out.append(f"  {prefix}последний {fmt_time(times[-1])}, {state}")
    return out


def cmd_list(data, args):
    if not data["advertisers"]:
        return "Рекламодателей пока нет. Добавьте: /add @shop"
    now = time.time()
    lines = [f"<b>Рекламодатели</b> (время {TZ_LABEL})"]
    for key, adv in sorted(data["advertisers"].items(), key=lambda kv: kv[1]["name"].lower()):
        lines.append("")
        lines.append(f"<b>{esc(adv['name'])}</b> — {rule_text(adv)}")
        if len(adv["accounts"]) > 1:
            lines.append("  " + esc(", ".join(show_account(a) for a in adv["accounts"])))
        lines.extend(_status(data, key, now))
    return "\n".join(lines)


def cmd_history(data, args):
    key, nums = _get_adv(data, args)
    if not key:
        return "Укажите рекламодателя: /history @shop"
    adv = data["advertisers"][key]
    count = int(nums[0]) if nums else 10
    posts = sorted((p for p in data["posts"] if p["adv"] == key), key=lambda p: p["ts"])
    if not posts:
        return f"У {esc(adv['name'])} постов пока не было"
    lines = [f"<b>{esc(adv['name'])}</b> — {rule_text(adv)}", f"Последние посты ({TZ_LABEL}):"]
    prev_ts = None
    shown = []
    for p in posts:
        gap = ""
        if not p.get("forgotten"):
            if prev_ts is not None:
                gap = f" (через {fmt_dur(p['ts'] - prev_ts)})"
            prev_ts = p["ts"]
        mark = "🚫 не учитывается" if p.get("forgotten") else ("⚠️" if p["violation"] else "✅")
        when = fmt_time(p["ts"])
        if p.get("link"):
            when = f'<a href="{p["link"]}">{when}</a>'
        shown.append(f"{mark} {when}{gap}")
    lines.extend(shown[-count:])
    return "\n".join(lines)


def cmd_forget(data, args):
    if not args:
        return "Пришлите ссылку на пост: /forget https://t.me/группа/123"
    ref = args[0]
    m = re.search(r"(\d+)/?$", ref)
    if not m:
        return "Не понял ссылку. Пример: /forget https://t.me/группа/123"
    mid = int(m.group(1))
    chat_id = None
    m2 = re.search(r"t\.me/c/(\d+)/", ref)
    if m2:
        chat_id = int("-100" + m2.group(1))
    m3 = re.search(r"t\.me/([A-Za-z][A-Za-z0-9_]{3,})/\d+", ref)
    hits = []
    for p in data["posts"]:
        if p["msg"] != mid:
            continue
        if chat_id is not None and p["chat"] != chat_id:
            continue
        if m3 and m3.group(1).lower() != "c":
            uname = (data["chats"].get(str(p["chat"]), {}).get("username") or "").lower()
            if uname and uname != m3.group(1).lower():
                continue
        hits.append(p)
    if not hits:
        return "Такого поста в учёте нет"
    for p in hits:
        p["forgotten"] = True
    names = {data["advertisers"].get(p["adv"], {}).get("name", p["adv"]) for p in hits}
    return f"Пост больше не учитывается ({esc(', '.join(sorted(names)))})"


def cmd_notify(data, args):
    if args and args[0].lower() in ("on", "вкл", "да", "1"):
        data["notify_all"] = True
        return "Буду сообщать о каждом рекламном посте"
    if args and args[0].lower() in ("off", "выкл", "нет", "0"):
        data["notify_all"] = False
        return "Буду сообщать только о нарушениях"
    state = "о каждом посте" if data.get("notify_all") else "только о нарушениях"
    return f"Сейчас сообщаю {state}. /notify on или /notify off"


def cmd_chats(data, args):
    if not data["chats"]:
        return ("Я пока не видел ни одной группы. Добавьте меня в группу "
                "и сделайте администратором.")
    lines = ["<b>Группы</b>"]
    for cid, c in data["chats"].items():
        name = esc(c.get("title") or "")
        if c.get("username"):
            name += f" (@{esc(c['username'])})"
        lines.append(f"• {name} — ID <code>{cid}</code>")
    return "\n".join(lines)


COMMANDS = {
    "/start": lambda d, a: HELP, "/help": lambda d, a: HELP,
    "/add": cmd_add, "/limit": cmd_limit, "/del": cmd_del, "/list": cmd_list,
    "/history": cmd_history, "/forget": cmd_forget, "/notify": cmd_notify,
    "/chats": cmd_chats,
}


def handle_private(data, msg):
    uid = msg["from"]["id"]
    text = (msg.get("text") or "").strip()
    if uid not in ADMIN_IDS:
        send(uid, "Этот бот только для администратора.\n"
                  f"Ваш Telegram ID: <code>{uid}</code>\n"
                  "Чтобы получить доступ, впишите его в настройку ADMIN_IDS.")
        return
    if not text.startswith("/"):
        send(uid, "Я понимаю только команды. Список: /help")
        return
    cmd, *args = text.split()
    cmd = cmd.split("@")[0].lower()
    handler = COMMANDS.get(cmd)
    if not handler:
        send(uid, "Нет такой команды. Список: /help")
        return
    send(uid, handler(data, args))


# ---------------------------------------------------------------- основной цикл

def process_update(data, upd):
    if "my_chat_member" in upd:
        handle_membership(data, upd["my_chat_member"])
        return
    msg = upd.get("message") or upd.get("channel_post")
    if not msg:
        return
    chat_type = msg["chat"]["type"]
    if chat_type == "private":
        handle_private(data, msg)
    elif chat_type in ("group", "supergroup", "channel"):
        handle_group_message(data, msg)


def run(once=False):
    if not TOKEN:
        sys.exit("Не задан BOT_TOKEN (токен от @BotFather)")
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS пуст — уведомления никому не придут. "
                    "Напишите боту /start, он покажет ваш ID.")
    data = load_data()
    allowed = ["message", "channel_post", "my_chat_member"]
    errors = 0
    while True:
        try:
            updates = api("getUpdates", offset=data["offset"], timeout=0 if once else 50,
                          allowed_updates=allowed)
            errors = 0
        except Exception as e:  # noqa: BLE001
            errors += 1
            log.error("Ошибка связи с Telegram: %s", e)
            if "Conflict" in str(e):
                log.error("Похоже, бот уже запущен где-то ещё (или у него настроен webhook). "
                          "Одновременно должен работать только один экземпляр.")
            if once and errors >= 3:
                sys.exit(1)
            time.sleep(min(60, 5 * errors))
            continue
        for upd in updates:
            data["offset"] = upd["update_id"] + 1
            try:
                process_update(data, upd)
            except Exception:  # noqa: BLE001
                log.exception("Ошибка при обработке сообщения")
        if updates:
            save_data(data)
        elif once:
            break
    log.info("Проверка завершена")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Контроль рекламы в Telegram-группе")
    parser.add_argument("--once", action="store_true",
                        help="обработать накопившиеся сообщения и выйти (для GitHub Actions)")
    opts = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        run(once=opts.once)
    except KeyboardInterrupt:
        pass
