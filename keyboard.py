from urllib.parse import quote

import telebot

import config
from tool import (T, TD, boost_link, bot_username, fmt_dt, get_user, ikb, is_users_admin,
                  short, user_tz)

PAGE_SIZE = 8


# ---- Reply-клавиатуры ----
def main_menu(user_id):
    b = T(user_id)["menu"]["buttons"]
    kb = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(b["create"], b["my"])
    kb.row(b["analytics"], b["channels"])
    kb.row(b["invite"], b["lang"])
    kb.row(b["support"], b["help"])
    user = get_user(user_id)
    if is_users_admin(user_id, getattr(user, "username", None) if user else None):
        kb.row(b["admin"])
    return kb


def back_kb(user_id):
    kb = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(T(user_id)["common"]["back"])
    return kb


def media_kb(user_id):
    t = T(user_id)
    kb = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(t["draw"]["skip_media"])
    kb.row(t["common"]["back"])
    return kb


# ---- Каналы (автообнаружение) ----
def channels_kb(user_id, chats, mode="create", draw_id=None):
    """chats = [(BotChat, is_user_admin), ...]"""
    t = T(user_id)["channels"]
    rows = []
    for chat, is_admin in chats:
        title = short(chat.title or chat.chat_id, 40)
        if mode == "pubs":
            rows.append([(f"📣 {title}", f"pub:{draw_id}:{chat.chat_id}")])
        elif is_admin or mode != "create":
            data = f"ch:{chat.chat_id}" if mode == "create" else f"sub:{draw_id}:{chat.chat_id}"
            mark = "✅ " if is_admin else "📣 "
            rows.append([(f"{mark}{title}", data)])
        else:
            rows.append([(f"🔒 {title}", f"chn:{chat.chat_id}")])
    if mode == "create":
        rows.append([(t["refresh"], "chr"), (t["manual"], "chm")])
    elif mode == "pubs":
        rows.append([(t["refresh"], f"pubr:{draw_id}")])
    else:
        rows.append([(t["refresh"], f"chrs:{draw_id}"), (t["manual"], f"subm:{draw_id}")])
    return ikb(rows)


def pubs_kb(user_id, d, posts):
    t = T(user_id)["draw"]["posts"]
    rows = []
    for post in posts:
        title = short(post.channel_name or post.channel_id, 36)
        primary = str(post.channel_id) == str(d.channel_id)
        mark = "⭐ " if primary else ""
        if primary:
            rows.append([(f"{mark}{title}", "noop")])
        else:
            rows.append([(f"{mark}{title}", "noop"), (t["remove"], f"pubdel:{post.id}")])
    rows.append([(t["add"], f"pubsadd:{d.id}")])
    rows.append([(T(user_id)["common"]["back"], f"dr:{d.id}")])
    return ikb(rows)


# ---- Быстрые кнопки мастера ----
QUICK_WINNERS = (1, 2, 3, 5, 10, 25, 50, 100)
QUICK_MAX = (0, 10, 50, 100, 500, 1000)
QUICK_TARGET = (10, 50, 100, 500, 1000)
QUICK_END = (("h1", 60), ("h6", 360), ("h12", 720),
             ("d1", 1440), ("d3", 4320), ("d7", 10080), ("d30", 43200))


def quick_kb(user_id, field, draw_id=None):
    t = T(user_id)["quick"]
    i = draw_id or 0
    if field == "winners":
        rows = [[(str(n), f"qw:{i}:{n}") for n in QUICK_WINNERS[j:j + 4]]
                for j in range(0, len(QUICK_WINNERS), 4)]
        rows.append([(t["custom"], f"qwc:{i}")])
    elif field == "max":
        rows = [[(t["no_limit"] if n == 0 else str(n), f"qm:{i}:{n}") for n in QUICK_MAX[j:j + 3]]
                for j in range(0, len(QUICK_MAX), 3)]
        rows.append([(t["custom"], f"qmc:{i}")])
    elif field == "target":
        rows = [[(str(n), f"qt:{i}:{n}") for n in QUICK_TARGET[j:j + 3]]
                for j in range(0, len(QUICK_TARGET), 3)]
        rows.append([(t["custom_target"], f"qtc:{i}")])
    elif field == "start":
        rows = [[(t["now"], f"qs:{i}:now")], [(t["custom"], f"qsc:{i}")]]
    elif field == "end":
        rows = [[(t[key], f"qe:{i}:{minutes}") for key, minutes in QUICK_END[j:j + 3]]
                for j in range(0, len(QUICK_END), 3)]
        rows.append([(t["custom"], f"qec:{i}")])
    else:
        return None
    return ikb(rows)


# ---- Кнопка под постом в канале ----
def _pretty_join_label(label):
    """Добавляет эмодзи, если автор его не поставил, чтобы кнопка выглядела живой."""
    label = (label or "").strip()
    if label and not any(ord(ch) > 0x2100 for ch in label):
        label = f"🎉 {label}"
    return label or "🎉"


def join_kb(draw, count=0, preview=False, styled=True):
    t = TD(draw)["post"]
    reaction = getattr(draw, "entry_mode", "button") == "reaction"
    username = "" if preview else bot_username()
    if reaction:
        label = t["reaction_button"] + (f" · {count}" if count else "")
        target = "noop" if preview else f"rjoin:{draw.id}"
    else:
        label = _pretty_join_label(draw.button_text or t["join_default"])
        if count:
            label = f"{label} · {count}"
        if preview:
            target = "noop"
        else:
            # Кнопка-ссылка открывает бота и переживает пересылку поста.
            target = f"https://t.me/{username}?start=join_{draw.id}" if username else f"join:{draw.id}"
    label = short(label, 64)
    style = "success" if styled else None
    row = (label, target) + ((style,) if style else ())
    rows = [[row]]
    if getattr(draw, "boost_enabled", 0):
        boost_target = "noop" if preview else boost_link(draw)
        if boost_target:
            n = getattr(draw, "boost_tickets", 0) or config.BOOST_TICKETS_DEFAULT
            rows.append([(t["boost_button"].format(n=n), boost_target, "primary")])
    return ikb(rows)


# ---- Капча: выбор номера картинки ----
def captcha_kb(draw_id, nonce):
    def btn(n):
        return (f"{n}️⃣", f"cap:{draw_id}:{nonce}:{n - 1}", "primary")

    return ikb([[btn(1), btn(2)], [btn(3), btn(4)]])


# ---- Редактор черновика ----
def draft_kb(user_id, d):
    b = T(user_id)["draw"]["editor"]
    i = d.id
    return ikb([
        [(b["start"], f"ed:{i}:start"), (b["end"], f"ed:{i}:end")],
        [(b["winners"], f"ed:{i}:winners"), (b["text"], f"ed:{i}:text")],
        [(b["media"], f"ed:{i}:media"), (b["button"], f"ed:{i}:btn")],
        [(b["subs"], f"subs:{i}"), (b["max"], f"ed:{i}:max")],
        [(b["posts"], f"pubs:{i}")],
        [(b["settings"], f"fmt:{i}")],
        [(b["publish"], f"pub:{i}")],
        [(b["delete"], f"cf:{i}:del")],
    ])


def mode_kb(user_id, draw_id=0):
    t = T(user_id)["draw"]["mode"]
    i = draw_id or 0
    return ikb([
        [(t["time"], f"mode:{i}:time")],
        [(t["count"], f"mode:{i}:count")],
        [(t["both"], f"mode:{i}:both")],
    ])


def settings_kb(user_id, d):
    t = T(user_id)["draw"]["settings"]
    i = d.id
    mode = getattr(d, "finish_mode", "time") or "time"
    if mode == "both" and not d.max_players:
        mode = "time"

    def mode_btn(key):
        mark = "✅ " if mode == key else ""
        return (mark + t["mode_" + key], f"mode:{i}:{key}")

    rows = [
        [mode_btn("time"), mode_btn("count")],
        [mode_btn("both")],
    ]
    if mode in ("count", "both"):
        rows.append([(t["target"].format(n=d.max_players or 0), f"ed:{i}:target")])
    else:
        limit = d.max_players or T(user_id)["common"]["unlimited"]
        rows.append([(t["limit"].format(n=limit), f"ed:{i}:max")])
    rows.append([(t["entry_reaction"] if getattr(d, "entry_mode", "button") == "reaction"
                  else t["entry_button"], f"tog:{i}:entry")])
    rows.append([(t["refs_on"] if d.refs_enabled else t["refs_off"], f"tog:{i}:refs")])
    rows.append([(t["boost_on"].format(n=d.boost_tickets or config.BOOST_TICKETS_DEFAULT)
                  if d.boost_enabled else t["boost_off"], f"tog:{i}:boost")])
    rows.append([(t["dice_on"] if getattr(d, "dice_enabled", 0) else t["dice_off"],
                  f"tog:{i}:dice")])
    rows.append([(t["subs_check_on"] if getattr(d, "strict_subs", 1) else t["subs_check_off"],
                  f"tog:{i}:subs")])
    rows.append([(t["back"], f"dr:{i}")])
    return ikb(rows)


def results_kb(user_id, draw_id, back=True, button=False):
    t = T(user_id)
    rows = []
    if back:
        rows.append([(t["common"]["back"], f"v:{draw_id}")])
    if button:
        rows.append([(t["post"]["results_button"], f"res:{draw_id}")])
    return ikb(rows) if rows else None


def subs_kb(user_id, d, subs):
    t = T(user_id)["subs"]
    rows = [[(f"❌ {short(s.title, 30)}", f"subdel:{d.id}:{s.id}")] for s in subs]
    rows.append([(t["add"], f"subadd:{d.id}")])
    rows.append([(t["done"], f"dr:{d.id}")])
    return ikb(rows)


def confirm_kb(user_id, draw_id, action):
    c = T(user_id)["common"]
    return ikb([[(c["yes"], f"do:{draw_id}:{action}"), (c["no"], f"v:{draw_id}")]])


# ---- Пользователи бота (только для владельца) ----
def users_kb(page, pages, user_id=None):
    nav = []
    if page > 0:
        nav.append(("◀️", f"usr:{page - 1}"))
    if page + 1 < pages:
        nav.append(("▶️", f"usr:{page + 1}"))
    rows = [nav] if nav else []
    if user_id is not None:
        rows.append([(T(user_id)["admin"]["back"], "ad:main")])
    return ikb(rows)


# ---- Админ-панель (только для владельца) ----
def admin_kb(user_id):
    t = T(user_id)["admin"]
    return ikb([
        [(t["live"], "ad:live"), (t["stats"], "ad:stats")],
        [(t["users"], "ad:users"), (t["chats"], "ad:chats")],
        [(t["draws"], "ad:draws"), (t["export"], "ad:export")],
        [(t["backup"], "ad:backup"), (t["restore"], "ad:restore")],
        [(t["refresh"], "ad:main")],
    ])


def analytics_kb(user_id):
    t = T(user_id)["analytics"]
    return ikb([[(t["refresh"], "an:main")]])


# ---- Статистика (только для владельца) ----
def stats_kb(user_id):
    t = T(user_id)["admin"]
    return ikb([
        [(t["users"], "ad:users"), (t["chats"], "ad:chats")],
        [(t["draws"], "ad:draws"), (t["refresh"], "st:main")],
        [(t["back"], "ad:main")],
    ])


def stats_back_kb(user_id):
    t = T(user_id)["admin"]
    return ikb([[(t["back"], "ad:main")]])


def live_kb(user_id):
    t = T(user_id)["admin"]
    return ikb([[(t["refresh"], "ad:live"), (t["back"], "ad:main")]])


# ---- Мои данные ----
def mydata_kb(user_id):
    t = T(user_id)["menu"]
    return ikb([[(t["delete_data"], "mydel:ask")]])


def mydata_confirm_kb(user_id):
    c = T(user_id)["common"]
    return ikb([[(c["yes"], "mydel:yes"), (c["no"], "noop")]])


# ---- Мои розыгрыши ----
def list_kb(user_id, draws, page, total):
    t = T(user_id)
    tz = user_tz(user_id)
    icons = t["status_icons"]
    rows = []
    for d in draws:
        mode = getattr(d, "finish_mode", "time")
        when = f"👥 {d.max_players}" if (mode == "count" or (mode == "both" and d.max_players)) \
            else fmt_dt(d.end_at, tz)
        label = f"{icons[d.status]} #{d.id} {short(d.channel_name, 18)} · {when}"
        rows.append([(label, f"v:{d.id}")])
    nav = []
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    if page > 0:
        nav.append(("◀️", f"lst:{page - 1}"))
    if page + 1 < pages:
        nav.append(("▶️", f"lst:{page + 1}"))
    if nav:
        rows.append(nav)
    return ikb(rows)


def share_url(user_id, d, link):
    text = T(user_id)["my"]["share_text"].format(id=d.id, channel=d.channel_name or "")
    return "https://t.me/share/url?url=" + quote(link, safe="") + "&text=" + quote(text, safe="")


def card_kb(user_id, d, link=None):
    b = T(user_id)["my"]["btn"]
    i = d.id
    rows = []
    if d.status in ("draft", "scheduled"):
        rows.append([(b["edit"], f"ed:{i}:open"), (b["delete"], f"cf:{i}:del")])
    elif d.status == "active":
        rows.append([(b["players"], f"pl:{i}"), (b["finish"], f"cf:{i}:fin")])
        rows.append([(b["check_subs"], f"chk:{i}")])
        if getattr(d, "refs_enabled", 0):
            rows.append([(b["ref_stats"], f"rtop:{i}")])
        rows.append([(b["cancel"], f"cf:{i}:cancel")]
                    + ([(b["share"], share_url(user_id, d, link))] if link else []))
    elif d.status == "finished":
        rows.append([(b["results"], f"res:{i}"), (b["players"], f"pl:{i}")])
        rows.append([(b["reroll"], f"cf:{i}:rr"), (b["reroll_exclude"], f"cf:{i}:rrx")])
        if getattr(d, "refs_enabled", 0):
            rows.append([(b["ref_stats"], f"rtop:{i}")])
        rows.append(([(b["share"], share_url(user_id, d, link))] if link else [])
                    + [(b["delete"], f"cf:{i}:del")])
    elif d.status == "cancelled":
        rows.append([(b["delete"], f"cf:{i}:del")])
    rows.append([(b["clone"], f"dup:{i}")])
    if link:
        rows.append([(b["link"], link)])
    rows.append([(b["back"], "lst:0")])
    return ikb(rows)

