import csv
import io
import json
import logging
import re
import signal
from datetime import datetime, timedelta
from urllib.parse import quote

import telebot
from telebot.apihelper import ApiTelegramException

import config
import keyboard
import middleware
import models
from app import bot, db, fsm
from models import utcnow
from tool import (BACK_LABELS, MENU_ACTIONS, MENU_LABELS, NOW_LABELS, SKIP_LABELS, T, bot_username,
                  ensure_user, esc, fmt_dt, get_user, html_text, ikb, is_owner, is_users_admin,
                  lang_of, parse_local_time, plain_len, short, tz_name, user_tz)

log = logging.getLogger("bot.main")


# ======================= ВАЛИДАТОРЫ ПОЛЕЙ =======================
# Каждый возвращает (значения_для_Draw, None) или (None, текст_ошибки).
# Одни и те же функции используются и при создании, и при редактировании.
def _int(m, lo, hi):
    if m.content_type != "text" or not re.fullmatch(r"\d{1,7}", (m.text or "").strip()):
        return None
    n = int(m.text.strip())
    return n if lo <= n <= hi else None


def v_text(m, t, ctx):
    if m.content_type != "text":
        return None, t["need_text"]
    long_ = ctx.get("file_type", "text") != "text"
    limit, n = (1024 if long_ else 4096), len(m.text)
    if n > limit:
        return None, t["caption_too_long" if long_ else "text_too_long"].format(n=n, limit=limit)
    return {"text": html_text(m)}, None  # html_text сохраняет жирный/курсив/ссылки


def _media_val(m):
    ct = m.content_type
    if ct == "photo":
        return "photo", m.photo[-1].file_id  # [-1] = максимальное качество
    if ct == "animation":
        return "animation", m.animation.file_id
    if ct == "video":
        return "video", m.video.file_id
    if ct == "document":
        return "document", m.document.file_id
    return None


def v_media(m, t, ctx):
    val = _media_val(m)
    if val is None:
        if m.content_type == "text" and m.text in SKIP_LABELS:
            val = ("text", "")
        else:
            return None, t["need_media"]
    n = plain_len(ctx.get("text"))
    if val[0] != "text" and n > 1024:
        return None, t["media_caption_long"].format(n=n)
    return {"file_type": val[0], "file_id": val[1]}, None


def v_winners(m, t, ctx):
    n = _int(m, 1, config.MAX_WINNERS)
    if n is None:
        return None, t["bad_range"].format(max=config.MAX_WINNERS)
    return {"winners_count": n}, None


def v_start(m, t, ctx):
    if m.content_type != "text":
        return None, t["invalid_format_time"]
    if m.text in NOW_LABELS:
        return {"start_at": None}, None
    dt = parse_local_time(m.text, ctx["tz"])
    if dt is None:
        return None, t["invalid_format_time"]
    if dt < utcnow() - timedelta(minutes=1):
        return None, t["over_time"]
    if ctx.get("end_at") and dt >= ctx["end_at"]:
        return None, t["end_before_start"]
    return {"start_at": dt}, None


def v_end(m, t, ctx):
    if m.content_type != "text":
        return None, t["invalid_format_time"]
    dt = parse_local_time(m.text, ctx["tz"])
    if dt is None:
        return None, t["invalid_format_time"]
    if dt <= utcnow():
        return None, t["over_time"]
    if ctx.get("start_at") and dt <= ctx["start_at"]:
        return None, t["end_before_start"]
    return {"end_at": dt}, None


def v_btn(m, t, ctx):
    s = (m.text or "").strip() if m.content_type == "text" else ""
    if not 1 <= len(s) <= 40:
        return None, t["button_too_long"]
    return {"button_text": s}, None


def v_max(m, t, ctx):
    n = _int(m, 0, 1_000_000)
    if n is None:
        return None, t["bad_max"]
    return {"max_players": n}, None


def v_target(m, t, ctx):
    n = _int(m, 1, 1_000_000)
    if n is None:
        return None, t["bad_target"]
    return {"max_players": n}, None


FIELDS = {
    "text": (v_text, "prompt_text"),
    "media": (v_media, "prompt_media"),
    "winners": (v_winners, "prompt_winners"),
    "start": (v_start, "prompt_start"),
    "end": (v_end, "prompt_end"),
    "btn": (v_btn, "prompt_btn"),
    "max": (v_max, "prompt_max"),
    "target": (v_target, "prompt_target"),
}
CREATE_FLOW = ["c_text", "c_media", "c_winners", "c_start", "c_mode", "c_target", "c_end"]
FIELD_OF = {"c_text": "text", "c_media": "media", "c_winners": "winners",
            "c_start": "start", "c_target": "target", "c_end": "end"}


def ser(values):
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in values.items()}


def make_ctx(uid, data):
    ctx = dict(data)
    for k in ("start_at", "end_at"):
        if ctx.get(k):
            ctx[k] = datetime.fromisoformat(ctx[k])
    ctx["tz"] = user_tz(uid)
    return ctx


def kb_for(uid, field, draw_id=None):
    if field == "media":
        return keyboard.media_kb(uid)
    quick = keyboard.quick_kb(uid, field, draw_id)
    if quick is not None:
        return quick
    return keyboard.back_kb(uid)


def ask(uid, field, draw_id=None):
    t = T(uid)["draw"]
    bot.send_message(uid, t[FIELDS[field][1]].format(tz=tz_name(user_tz(uid), uid), max=config.MAX_WINNERS),
                     reply_markup=kb_for(uid, field, draw_id), disable_web_page_preview=True)


def ask_mode(uid):
    t = T(uid)["draw"]
    bot.send_message(uid, t["prompt_mode"], reply_markup=keyboard.mode_kb(uid, 0),
                     disable_web_page_preview=True)


# ======================= ОБЩЕЕ =======================
def answer(call, text=None, alert=False):
    try:
        bot.answer_callback_query(call.id, text, show_alert=alert)
    except Exception:
        pass


def edit_or_send(uid, message, text, kb):
    if message is not None:
        try:
            return bot.edit_message_text(text, message.chat.id, message.message_id, reply_markup=kb,
                                         disable_web_page_preview=True)
        except ApiTelegramException as e:
            if "not modified" in str(e):
                return
        except Exception:
            pass
    bot.send_message(uid, text, reply_markup=kb, disable_web_page_preview=True)


def send_menu(uid):
    bot.send_message(uid, T(uid)["menu"]["welcome_text"], reply_markup=keyboard.main_menu(uid))


def show_list(uid, page=0, message=None):
    t = T(uid)
    draws = db.select_all(models.Draw, order_by=models.Draw.id.desc(), owner_id=str(uid))
    if not draws:
        return edit_or_send(uid, message, t["my"]["no_draws"], None)
    pages = (len(draws) + keyboard.PAGE_SIZE - 1) // keyboard.PAGE_SIZE
    page = max(0, min(page, pages - 1))
    chunk = draws[page * keyboard.PAGE_SIZE:(page + 1) * keyboard.PAGE_SIZE]
    edit_or_send(uid, message, t["my"]["list_title"].format(page=page + 1, pages=pages),
                 keyboard.list_kb(uid, chunk, page, len(draws)))


def show_card(uid, d, message=None):
    link = middleware.post_link(d) if d.status in ("active", "finished") else None
    edit_or_send(uid, message, middleware.draw_summary(uid, d), keyboard.card_kb(uid, d, link))


def show_settings(uid, d, message=None):
    edit_or_send(uid, message, middleware.draw_summary(uid, d), keyboard.settings_kb(uid, d))


def show_results(uid, d, message=None, call=None, public=False):
    """Итоги: текущие победители и все, кого заменили переигровками."""
    parts = middleware.split_text(middleware.results_text(d, uid))
    if public:
        try:
            for i, part in enumerate(parts):
                bot.send_message(uid, part,
                                 reply_markup=keyboard.results_kb(uid, d.id, back=False)
                                 if i == len(parts) - 1 else None,
                                 disable_web_page_preview=True)
            if call:
                answer(call)
        except Exception:
            if call:
                answer(call, T(uid)["post"]["results_dm_hint"], True)
        return

    kb = keyboard.results_kb(uid, d.id, back=True)
    start = 0
    if message is not None:
        try:
            bot.edit_message_text(parts[0], message.chat.id, message.message_id,
                                  reply_markup=kb if len(parts) == 1 else None,
                                  disable_web_page_preview=True)
            start = 1
        except Exception:
            pass
    for i in range(start, len(parts)):
        bot.send_message(uid, parts[i], reply_markup=kb if i == len(parts) - 1 else None,
                         disable_web_page_preview=True)


# ======================= ПОЛЬЗОВАТЕЛИ БОТА (ТОЛЬКО ВЛАДЕЛЕЦ) =======================
USERS_PAGE_SIZE = 30
USERS_LABELS = {"пользователи", "пользватели", "пользователь", "users", "юзеры"}


def _users_command(m):
    if m.chat.type != "private" or m.content_type != "text":
        return False
    words = (m.text or "").strip().lower().split()
    if not words:
        return False
    if words[0].split("@")[0].lstrip("/").strip(".,!?") not in USERS_LABELS:
        return False
    user = m.from_user
    if not is_users_admin(user.id, getattr(user, "username", None)):
        return False
    state, _ = fsm.get_state(user.id)
    return state == "idle"


def _user_label(u):
    if u.username:
        return f"@{u.username}"
    name = (u.user_name or "").strip()
    return f"{name} · id {u.user_id}" if name else f"id {u.user_id}"


def _user_sort_key(u):
    try:
        return int(u.user_id)
    except (TypeError, ValueError):
        return 0


def show_users(uid, page=0, message=None):
    t = T(uid)["admin"]
    users = db.select_all(models.User)
    users.sort(key=_user_sort_key)
    if not users:
        return edit_or_send(uid, message, t["users_empty"], keyboard.users_kb(0, 1, uid))
    pages = (len(users) + USERS_PAGE_SIZE - 1) // USERS_PAGE_SIZE
    page = max(0, min(page, pages - 1))
    start = page * USERS_PAGE_SIZE
    chunk = users[start:start + USERS_PAGE_SIZE]
    named = sum(1 for u in users if u.username)
    lines = [t["users_title"].format(users=len(users), named=named, anon=len(users) - named),
             f"{t['page']} {page + 1}/{pages}", ""]
    lines += [f"{start + i + 1}. {esc(_user_label(u))}" for i, u in enumerate(chunk)]
    return edit_or_send(uid, message, "\n".join(lines), keyboard.users_kb(page, pages, uid))


def _send_users_count(chat_id, user):
    ensure_user(user)
    total = db.count(models.User)
    pages = max(1, (total + USERS_PAGE_SIZE - 1) // USERS_PAGE_SIZE)
    bot.send_message(chat_id, T(chat_id)["admin"]["users_total"].format(users=total),
                     reply_markup=keyboard.users_kb(0, pages, chat_id))


@bot.message_handler(func=_users_command)
def cmd_users(message):
    user = message.from_user
    if not is_users_admin(user.id, getattr(user, "username", None)):
        return
    _send_users_count(message.chat.id, user)


def m_users(m):
    user = m.from_user
    if not is_users_admin(user.id, getattr(user, "username", None)):
        return send_menu(m.chat.id)
    _send_users_count(m.chat.id, user)


# ======================= АНАЛИТИКА =======================
def _bot_owner(uid):
    return is_owner(uid)


def analytics_text(uid):
    t = T(uid)["analytics"]
    owner = _bot_owner(uid)
    lines = [t["title"]]
    if owner:
        g = middleware.global_analytics()
        lines += ["", t["global_title"],
                  t["global_body"].format(users=g["users"], draws=g["draws"],
                                          active=g["active_draws"], players=g["players"],
                                          events=g["events"], today=g["today_events"]),
                  t["peak_title"]]
        if g["peak"]:
            lines += [t["peak_line"].format(hour=f"{h:02d}", n=n) for h, n in g["peak"]]
        else:
            lines.append(t["peak_none"])
    own = middleware.owner_analytics(uid, middleware.channel_admin_ids(uid))
    if own["draws"]:
        avg = f"{own['participants'] / own['draws']:.1f}"
        lines += ["", t["my_title"],
                  t["my_body"].format(draws=own["draws"], active=own["active"],
                                      players=own["participants"], avg=avg)]
        if own["peak"]:
            h, n = own["peak"][0]
            lines.append(t["my_peak"].format(hour=f"{h:02d}", n=n))
        lines += [t["channel_line"].format(name=esc(c["name"]), players=c["participants"],
                                           draws=c["draws"]) for c in own["channels"][:8]]
    else:
        lines += ["", t["no_channels"]]
    if not owner:
        lines += ["", t["hint"]]
    return "\n".join(lines)


def m_analytics(m):
    uid = m.chat.id
    bot.send_message(uid, analytics_text(uid), reply_markup=keyboard.analytics_kb(uid),
                     disable_web_page_preview=True)


# ======================= АДМИН-ПАНЕЛЬ (ТОЛЬКО ВЛАДЕЛЕЦ) =======================
def show_admin(uid, message=None):
    t = T(uid)["admin"]
    edit_or_send(uid, message, t["title"], keyboard.admin_kb(uid))


def m_admin(m):
    user = m.from_user
    if not is_users_admin(user.id, getattr(user, "username", None)):
        return send_menu(m.chat.id)
    show_admin(m.chat.id)


def _time_left(uid, end_at):
    t = T(uid)["admin"]
    if not end_at:
        return t["no_deadline"]
    secs = (end_at - utcnow()).total_seconds()
    if secs <= 0:
        return t["ended"]
    mins = int(secs // 60)
    days, mins = divmod(mins, 1440)
    hours, mins = divmod(mins, 60)
    parts = []
    if days:
        parts.append(f"{days}{t['unit_d']}")
    if hours:
        parts.append(f"{hours}{t['unit_h']}")
    if not days:
        parts.append(f"{mins}{t['unit_m']}")
    return " ".join(parts)


def show_live(uid, message=None):
    t = T(uid)["admin"]
    draws = db.select_all(models.Draw)
    players = db.select_all(models.Player)
    active = [d for d in draws if d.status == "active"]
    active.sort(key=lambda d: (d.end_at is None, d.end_at or utcnow()))
    counts = {}
    for p in players:
        counts[p.draw_id] = counts.get(p.draw_id, 0) + 1
    since = utcnow() - timedelta(hours=24)
    recent = sum(1 for p in players if p.joined_at and p.joined_at >= since)
    lines = [t["live_title"].format(
        time=fmt_dt(utcnow(), user_tz(uid)), tz=tz_name(user_tz(uid), uid),
        users=db.count(models.User), recent=recent,
        chats=db.count(models.BotChat), draws=len(active),
        players=sum(counts.get(d.id, 0) for d in active),
    )]
    if active:
        lines.append(t["live_draws"])
        for d in active[:10]:
            lines.append(t["live_line"].format(
                id=d.id, channel=esc(short(d.channel_name or "", 24)),
                players=counts.get(d.id, 0), left=_time_left(uid, d.end_at)))
        if len(active) > 10:
            lines.append(t["live_more"].format(n=len(active) - 10))
    else:
        lines.append(t["live_no_draws"])
    edit_or_send(uid, message, "".join(lines), keyboard.live_kb(uid))


def _users_csv():
    counts = {}
    for p in db.select_all(models.Player):
        counts[p.user_id] = counts.get(p.user_id, 0) + 1
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["user_id", "username", "name", "language", "referred_by", "draws"])
    for u in sorted(db.select_all(models.User), key=_user_sort_key):
        w.writerow([u.user_id, u.username or "", u.user_name or "", u.language,
                    u.referred_by or "", counts.get(str(u.user_id), 0)])
    data = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    data.name = "users.csv"
    return data


def send_users_csv(uid):
    t = T(uid)["admin"]
    users = db.count(models.User)
    if not users:
        return bot.send_message(uid, t["export_empty"], reply_markup=keyboard.admin_kb(uid))
    bot.send_document(uid, _users_csv(), caption=t["export_caption"].format(n=users))


def send_backup(uid):
    db.save()
    with open(db.path, "rb") as f:
        bot.send_document(uid, f, visible_file_name="bot_data.json",
                          caption=T(uid)["admin"]["backup_caption"])


# ======================= СТАТИСТИКА (ТОЛЬКО ВЛАДЕЛЕЦ) =======================
def _stats_tickets(draws):
    return sum(middleware.total_tickets(d) for d in draws if d.status == "active")


def show_stats(uid, message=None):
    t = T(uid)["admin"]
    draws = db.select_all(models.Draw)
    active = [d for d in draws if d.status == "active"]
    text = t["stats_title"].format(
        users=db.count(models.User),
        chats=db.count(models.BotChat),
        draws=len(draws),
        active=len(active),
        players=db.count(models.Player),
        tickets=_stats_tickets(draws),
    )
    edit_or_send(uid, message, text, keyboard.stats_kb(uid))


def show_stats_chats(uid, message=None):
    t = T(uid)["admin"]
    chats = db.select_all(models.BotChat, order_by=models.BotChat.title)
    if not chats:
        return edit_or_send(uid, message, t["chats_empty"], keyboard.stats_back_kb(uid))
    channels = sum(1 for c in chats if c.type == "channel")
    lines = [t["chats_title"].format(
        chats=len(chats), channels=channels, groups=len(chats) - channels,
        can_post=sum(1 for c in chats if c.can_post))]
    for c in chats[:config.MAX_LISTED_CHANNELS]:
        owner = db.get_one(models.User, user_id=str(c.added_by or ""))
        lines.append(t["chat_line"].format(
            icon="✅" if c.can_post else "🔒",
            title=esc(short(c.title or c.chat_id, 40)),
            kind=t["kind_channel"] if c.type == "channel" else t["kind_group"],
            owner=esc(_user_label(owner)) if owner else "—"))
    if len(chats) > config.MAX_LISTED_CHANNELS:
        lines.append(t["more"].format(n=len(chats) - config.MAX_LISTED_CHANNELS))
    edit_or_send(uid, message, "\n".join(lines), keyboard.stats_back_kb(uid))


def show_stats_draws(uid, message=None):
    t = T(uid)["admin"]
    draws = db.select_all(models.Draw)
    counts = {status: sum(1 for d in draws if d.status == status)
              for status in ("draft", "scheduled", "active", "finished", "cancelled")}
    players = db.select_all(models.Player)
    text = t["draws_title"].format(
        draws=len(draws),
        draft=T(uid)["status"]["draft"], n_draft=counts["draft"],
        scheduled=T(uid)["status"]["scheduled"], n_scheduled=counts["scheduled"],
        active=T(uid)["status"]["active"], n_active=counts["active"],
        finished=T(uid)["status"]["finished"], n_finished=counts["finished"],
        cancelled=T(uid)["status"]["cancelled"], n_cancelled=counts["cancelled"],
        players=len(players),
        uniq=len({p.user_id for p in players}),
        tickets=_stats_tickets(draws),
    )
    edit_or_send(uid, message, text, keyboard.stats_back_kb(uid))


def m_stats(m):
    user = m.from_user
    if not is_users_admin(user.id, getattr(user, "username", None)):
        return send_menu(m.chat.id)
    show_stats(m.chat.id)


# ======================= КАНАЛЫ =======================
def show_channels(uid, message=None):
    t = T(uid)["channels"]
    chats = middleware.available_channels(uid)
    edit_or_send(uid, message, t["title"] if chats else t["empty"],
                 keyboard.channels_kb(uid, chats, "create"))


def begin_create(uid, chat_id, call=None):
    t = T(uid)
    chat, err = middleware.verify_channel_for_user(uid, chat_id)
    if err:
        if call:
            return answer(call, t["draw"][err], True)
        return bot.send_message(uid, t["draw"][err], reply_markup=keyboard.main_menu(uid))
    if call:
        answer(call)
        _clear_buttons(uid, call)
    fsm.set_state(uid, "c_text", channel_id=str(chat.id), channel_name=chat.title or "",
                  channel_username=chat.username or "")
    ask(uid, "text")


def show_sub_channels(uid, draw_id, message=None):
    d = db.get_one(models.Draw, id=draw_id)
    if not d:
        return
    t = T(uid)["subs"]
    existing = {c.channel_id for c in db.select_all(models.DrawChannel, draw_id=d.id)}
    existing.add(str(d.channel_id))
    chats = [(c, ok) for c, ok in middleware.available_channels(uid, need_post=False)
             if c.chat_id not in existing]
    edit_or_send(uid, message, t["pick"] if chats else t["no_more"],
                 keyboard.channels_kb(uid, chats, "subs", d.id))


def show_pub_channels(uid, draw_id, message=None):
    d = db.get_one(models.Draw, id=draw_id)
    if not d:
        return
    t = T(uid)["draw"]["posts"]
    middleware._ensure_primary_post(d)
    existing = {str(p.channel_id) for p in middleware.draw_posts(d)}
    chats = [(c, ok) for c, ok in middleware.available_channels(uid)
             if c.chat_id not in existing]
    edit_or_send(uid, message, t["add_title"] if chats else t["no_channels"],
                 keyboard.channels_kb(uid, chats, "pubs", d.id))


def show_pubs(uid, draw_id, message=None):
    d = db.get_one(models.Draw, id=draw_id)
    if not d:
        return
    t = T(uid)["draw"]["posts"]
    middleware._ensure_primary_post(d)
    posts = middleware.draw_posts(d)
    lines = [t["title"].format(id=d.id, n=len(posts))]
    for post in posts:
        mark = "⭐" if str(post.channel_id) == str(d.channel_id) else "•"
        state = t["sent"] if post.message_id and d.status in ("active", "finished") else t["pending"]
        lines.append(f"{mark} {esc(post.channel_name or post.channel_id)} — {state}")
    edit_or_send(uid, message, "\n".join(lines), keyboard.pubs_kb(uid, d, posts))


def add_pub_channel(uid, d, chat_id, call=None):
    t = T(uid)["draw"]["posts"]
    chat, err = middleware.verify_channel_for_user(uid, chat_id)
    if err:
        text = T(uid)["draw"][err]
        return answer(call, text, True) if call else bot.send_message(uid, text)
    middleware._ensure_primary_post(d)
    if str(chat.id) == str(d.channel_id) or db.get_one(
            models.DrawPost, draw_id=d.id, channel_id=str(chat.id)):
        text = t["dup"]
        return answer(call, text, True) if call else bot.send_message(uid, text)
    if db.count(models.DrawPost, draw_id=d.id) >= config.MAX_PUBLISH_CHANNELS:
        text = t["limit"].format(n=config.MAX_PUBLISH_CHANNELS)
        return answer(call, text, True) if call else bot.send_message(uid, text)
    db.new(models.DrawPost, draw_id=d.id, channel_id=str(chat.id),
           channel_name=chat.title or "", channel_username=chat.username or "")
    if call:
        answer(call, t["added"])
        return show_pubs(uid, d.id, call.message)
    bot.send_message(uid, t["added"])
    return show_pubs(uid, d.id)


def drop_pub_channel(uid, post_id, call=None):
    try:
        post = db.get_one(models.DrawPost, id=int(post_id))
    except (TypeError, ValueError):
        post = None
    d = db.get_one(models.Draw, id=post.draw_id) if post else None
    if not post or not d or str(d.owner_id) != str(uid) or d.status not in ("draft", "scheduled"):
        return answer(call) if call else None
    t = T(uid)["draw"]["posts"]
    if str(post.channel_id) == str(d.channel_id):
        return answer(call, t["primary"], True) if call else None
    db.delete(models.DrawPost, id=post.id)
    if call:
        answer(call, t["removed"])
    return show_pubs(uid, d.id, call.message if call else None)


def notify_channel_added(chat, uid):
    t = T(uid)["channels"]
    try:
        bot.send_message(uid, t["added"].format(title=esc(chat.title or chat.id)),
                         reply_markup=ikb([[(t["create_btn"], f"ch:{chat.id}")]]),
                         disable_web_page_preview=True)
    except Exception:
        pass


def _clear_buttons(uid, call):
    try:
        bot.edit_message_reply_markup(uid, call.message.message_id, reply_markup=None)
    except Exception:
        pass


def _quick_values(field, p, start_at=None):
    if field == "winners":
        n = int(p[2])
        if not 1 <= n <= config.MAX_WINNERS:
            raise ValueError
        return {"winners_count": n}
    if field == "max":
        n = int(p[2])
        if not 0 <= n <= 1_000_000:
            raise ValueError
        return {"max_players": n}
    if field == "target":
        n = int(p[2])
        if not 1 <= n <= 1_000_000:
            raise ValueError
        return {"max_players": n}
    if field == "start":
        return {"start_at": None}
    minutes = int(p[2])
    if minutes <= 0:
        raise ValueError
    now = utcnow()
    base = start_at if (start_at and start_at > now) else now
    return {"end_at": base + timedelta(minutes=minutes)}


def quick_choice(call, cmd, p):
    uid = call.from_user.id
    t = T(uid)
    q = t["quick"]
    try:
        draw_id = int(p[1])
    except (IndexError, ValueError):
        return answer(call)
    if cmd in ("qwc", "qmc", "qsc", "qec", "qtc"):
        hint = {"qwc": q["custom_winners"].format(max=config.MAX_WINNERS),
                "qmc": q["custom_max"],
                "qtc": q["custom_target"],
                "qsc": q["custom_start"].format(tz=tz_name(user_tz(uid), uid)),
                "qec": q["custom_end"].format(tz=tz_name(user_tz(uid), uid))}[cmd]
        return answer(call, hint, True)
    field = {"qw": "winners", "qm": "max", "qt": "target", "qs": "start", "qe": "end"}[cmd]
    if draw_id == 0:
        state, data = fsm.get_state(uid)
        if state != f"c_{field}":
            return answer(call, t["common"]["stale"], True)
        ctx = make_ctx(uid, data)
        try:
            values = _quick_values(field, p, ctx.get("start_at"))
        except (IndexError, ValueError):
            return answer(call)
        answer(call)
        _clear_buttons(uid, call)
        return advance_create(uid, data, field, values)

    d = owned(call, str(draw_id))
    if d is None:
        return
    if d.status != "draft":
        return answer(call, t["draw"]["not_editable"], True)
    try:
        values = _quick_values(field, p, d.start_at)
    except (IndexError, ValueError):
        return answer(call)
    if field == "end" and values["end_at"] <= utcnow():
        return answer(call, t["draw"]["over_time"], True)
    answer(call)
    _clear_buttons(uid, call)
    db.update(models.Draw, values, id=d.id)
    fsm.remove_state(uid)
    bot.send_message(uid, t["common"]["saved"], reply_markup=keyboard.main_menu(uid))
    middleware.show_draft(uid, d.id)


# ======================= КОМАНДЫ И МЕНЮ =======================
@bot.message_handler(commands=["start", "menu", "cancel"], func=lambda m: m.chat.type == "private")
def start(message):
    fsm.remove_state(message.chat.id)
    ensure_user(message.from_user)
    middleware.track_activity("start")
    words = (message.text or "").split(maxsplit=1)
    command = (words[0] if words else "").split("@")[0].lower()
    payload = words[1].strip() if len(words) > 1 else ""
    if command == "/start" and payload.startswith("join_"):
        text, _ = middleware.begin_join(message.from_user, payload[5:])
        if text:
            bot.send_message(message.chat.id, text, reply_markup=keyboard.main_menu(message.chat.id),
                             disable_web_page_preview=True)
        return
    if command == "/start" and payload.startswith("ref_"):
        middleware.register_referral(message.from_user.id, payload[4:])
    if command == "/start" and payload.startswith("dref_"):
        middleware.register_draw_referral(message.from_user.id, payload[5:])
    send_menu(message.chat.id)
    if command == "/start" and not payload:
        pending = middleware.take_pending(message.from_user.id)
        if pending is not None:
            text, _ = middleware.begin_join(message.from_user, pending)
            if text:
                bot.send_message(message.chat.id, text, disable_web_page_preview=True)


def m_create(m):
    show_channels(m.chat.id)


def m_channels(m):
    show_channels(m.chat.id)


def m_my(m):
    show_list(m.chat.id, 0)


def m_lang(m):
    uid = m.chat.id
    user = get_user(uid)
    new = "ENG" if (user is None or user.language == "RU") else "RU"
    db.update(models.User, {"language": new}, user_id=str(uid))
    send_menu(uid)


def m_support(m):
    bot.send_message(m.chat.id, T(m.chat.id)["menu"]["support"])


def send_invite(uid):
    username = bot_username()
    link = f"https://t.me/{username}?start=ref_{uid}" if username else ""
    t = T(uid)["menu"]
    invited = middleware.referral_count(uid)
    text = t["invite"].format(link=f"<code>{link}</code>" if link else "—", invited=invited)
    kb = None
    if link:
        share = ("https://t.me/share/url?url=" + quote(link, safe="")
                 + "&text=" + quote(t["invite_share_text"], safe=""))
        kb = ikb([[(t["invite_share"], share)]])
    bot.send_message(uid, text, disable_web_page_preview=True, reply_markup=kb)


def m_invite(m):
    send_invite(m.chat.id)


def m_help(m):
    uid = m.chat.id
    bot.send_message(uid, T(uid)["menu"]["help_text"], reply_markup=keyboard.main_menu(uid),
                     disable_web_page_preview=True)


def mydata_text(uid):
    t = T(uid)["menu"]
    user = get_user(uid)
    return t["my_data_text"].format(
        id=uid,
        username=f"@{user.username}" if user and user.username else "—",
        lang=(user.language if user else "—"),
        refs=middleware.referral_count(uid),
        invited=db.count(models.User, referred_by=str(uid)),
        draws=len(db.select_all(models.Player, user_id=str(uid))),
    )


def m_mydata(m):
    uid = m.chat.id
    bot.send_message(uid, mydata_text(uid), reply_markup=keyboard.mydata_kb(uid),
                     disable_web_page_preview=True)


def handle_my_data(call, p):
    """Удаление данных пользователя: подтверждение и удаление."""
    uid = call.from_user.id
    action = p[1] if len(p) > 1 else ""
    t = T(uid)
    if action == "ask":
        answer(call)
        return bot.send_message(uid, t["menu"]["delete_confirm"],
                                reply_markup=keyboard.mydata_confirm_kb(uid))
    if action == "yes":
        middleware.delete_user_data(uid)
        fsm.remove_state(uid)
        answer(call, t["menu"]["deleted"], True)
        return send_menu(uid)
    return answer(call)


MENU_HANDLERS = {"create": m_create, "my": m_my, "channels": m_channels,
                 "lang": m_lang, "support": m_support, "invite": m_invite,
                 "help": m_help, "users": m_users, "stats": m_stats, "admin": m_admin,
                 "analytics": m_analytics}


# ======================= КОМАНДЫ =======================
@bot.message_handler(commands=["help"], func=lambda m: m.chat.type == "private")
def cmd_help(message):
    ensure_user(message.from_user)
    m_help(message)


@bot.message_handler(commands=["mydata", "delete_me"], func=lambda m: m.chat.type == "private")
def cmd_mydata(message):
    ensure_user(message.from_user)
    m_mydata(message)


# ======================= АВТООБНАРУЖЕНИЕ КАНАЛОВ =======================
@bot.my_chat_member_handler()
def on_my_chat_member(update):
    try:
        chat = update.chat
        if chat.type == "private":
            return
        status = update.new_chat_member.status
        if status in ("left", "kicked"):
            middleware.forget_chat(chat.id)
            return
        can_post = (chat.type != "channel" or status == "creator"
                    or bool(getattr(update.new_chat_member, "can_post_messages", False)))
        user = getattr(update, "from_user", None)
        if not config.AUTO_DETECT_CHANNELS:
            return
        middleware.remember_chat(chat, getattr(user, "id", None), can_post=can_post)
        old_status = getattr(getattr(update, "old_chat_member", None), "status", None)
        if status in ("administrator", "creator") and user and not user.is_bot \
                and old_status not in ("administrator", "creator"):
            notify_channel_added(chat, user.id)
    except Exception:
        log.exception("on_my_chat_member")


@bot.channel_post_handler(func=lambda m: True)
def on_channel_post(m):
    try:
        if config.AUTO_DETECT_CHANNELS:
            middleware.remember_chat(m.chat, None, can_post=True)
    except Exception:
        log.exception("on_channel_post")


@bot.message_reaction_handler(func=lambda u: True)
def on_reaction(update):
    try:
        middleware.handle_reaction(update)
    except Exception:
        log.exception("on_reaction")


# ======================= ШАГИ (FSM) =======================
def _is_forward(m):
    return bool(getattr(m, "forward_origin", None) or getattr(m, "forward_from_chat", None))


def h_chat(m, t, data, state):
    uid = m.chat.id
    chat, err = middleware.resolve_chat(m, uid)
    if err:
        return bot.send_message(uid, t["draw"][err], reply_markup=keyboard.back_kb(uid))
    payload = {"channel_id": str(chat.id), "channel_name": chat.title or "",
               "channel_username": chat.username or ""}
    field = "text"
    if _is_forward(m):  # пересланный пост сразу становится текстом/медиа розыгрыша
        text = html_text(m)
        if text and plain_len(text) <= 4096:
            payload["text"] = text
            field = "media"
        media = _media_val(m)
        if media:
            if payload.get("text") and plain_len(payload["text"]) > 1024:
                field = "media"
            else:
                payload["file_type"], payload["file_id"] = media
                field = "winners" if payload.get("text") else "text"
    fsm.set_state(uid, f"c_{field}", **payload)
    ask(uid, field)


DRAW_CREATE_FIELDS = ("channel_id", "channel_name", "channel_username", "text", "file_type",
                      "file_id", "winners_count", "max_players", "start_at", "end_at", "finish_mode")


def _create_draw(uid, data):
    vals = {k: data.get(k) for k in DRAW_CREATE_FIELDS if data.get(k) is not None}
    for k in ("start_at", "end_at"):
        v = vals.get(k)
        if isinstance(v, str):
            vals[k] = datetime.fromisoformat(v)
    if vals.get("finish_mode") == "count":
        vals.pop("end_at", None)
    d = db.new(models.Draw, owner_id=str(uid), status="draft", language=lang_of(uid),
               button_text=T(uid)["post"]["join_default"], **vals)
    db.new(models.DrawPost, draw_id=d.id, channel_id=str(d.channel_id),
           channel_name=d.channel_name or "", channel_username=d.channel_username or "")
    fsm.remove_state(uid)
    bot.send_message(uid, T(uid)["common"]["ok"], reply_markup=keyboard.main_menu(uid))
    middleware.show_draft(uid, d.id)


def advance_create(uid, data, field, values):
    data.update(ser(values))
    if field == "start":
        fsm.set_state(uid, "c_mode", **data)
        return ask_mode(uid)
    if field == "target":
        if data.get("finish_mode") == "both":
            fsm.set_state(uid, "c_end", **data)
            return ask(uid, "end")
        return _create_draw(uid, data)
    if field == "end":
        return _create_draw(uid, data)
    nxt = {"text": "c_media", "media": "c_winners", "winners": "c_start"}.get(field)
    if nxt:
        fsm.set_state(uid, nxt, **data)
        return ask(uid, FIELD_OF[nxt])
    return _create_draw(uid, data)


def h_create(m, t, data, state):
    uid = m.chat.id
    field = FIELD_OF[state]
    values, err = FIELDS[field][0](m, t["draw"], make_ctx(uid, data))
    if err:
        return bot.send_message(uid, err, reply_markup=kb_for(uid, field))
    advance_create(uid, data, field, values)


def h_mode(m, t, data, state):
    return ask_mode(m.chat.id)


def h_edit(m, t, data, state):
    uid = m.chat.id
    d = db.get_one(models.Draw, id=data.get("draw_id"))
    if not d or d.owner_id != str(uid) or d.status != "draft":
        fsm.remove_state(uid)
        return send_menu(uid)
    field = data["field"]
    values, err = FIELDS[field][0](m, t["draw"], make_ctx(uid, {
        "file_type": d.file_type, "text": d.text, "start_at": d.start_at and d.start_at.isoformat(),
        "end_at": d.end_at and d.end_at.isoformat()}))
    if err:
        return bot.send_message(uid, err, reply_markup=kb_for(uid, field, d.id))
    if field == "end" and (getattr(d, "finish_mode", "time") == "count"):
        values["finish_mode"] = "both"
    db.update(models.Draw, values, id=d.id)
    if field == "target" and getattr(d, "finish_mode", "time") == "both" and not d.end_at:
        fsm.set_state(uid, "e_input", draw_id=d.id, field="end")
        return ask(uid, "end", d.id)
    fsm.remove_state(uid)
    bot.send_message(uid, t["common"]["saved"], reply_markup=keyboard.main_menu(uid))
    middleware.show_draft(uid, d.id, preview=field in ("text", "media", "btn"))


def h_sub_add(m, t, data, state):
    uid = m.chat.id
    d = db.get_one(models.Draw, id=data.get("draw_id"))
    if not d or d.owner_id != str(uid) or d.status != "draft":
        fsm.remove_state(uid)
        return send_menu(uid)
    chat, err = middleware.resolve_chat(m, uid, need_post=False)
    if err:
        return bot.send_message(uid, t["draw"][err], reply_markup=keyboard.back_kb(uid))
    subs = db.select_all(models.DrawChannel, draw_id=d.id)
    if str(chat.id) == d.channel_id or any(c.channel_id == str(chat.id) for c in subs):
        return bot.send_message(uid, t["subs"]["dup"], reply_markup=keyboard.back_kb(uid))
    if len(subs) >= config.MAX_SUB_CHANNELS:
        return bot.send_message(uid, t["subs"]["limit"].format(n=config.MAX_SUB_CHANNELS),
                                reply_markup=keyboard.back_kb(uid))
    db.new(models.DrawChannel, draw_id=d.id, channel_id=str(chat.id), title=chat.title or str(chat.id),
           link=f"https://t.me/{chat.username}" if chat.username else "")
    fsm.remove_state(uid)
    bot.send_message(uid, t["subs"]["added"], reply_markup=keyboard.main_menu(uid))
    middleware.show_subs(uid, d.id)


STATE_HANDLERS = {**{s: h_create for s in CREATE_FLOW},
                  "c_chat": h_chat, "c_mode": h_mode, "e_input": h_edit, "s_add": h_sub_add}


def go_back(uid, state, data):
    fsm.remove_state(uid)
    bot.send_message(uid, T(uid)["common"]["ok"], reply_markup=keyboard.main_menu(uid))
    draw_id = data.get("draw_id")
    if draw_id and state == "e_input":
        middleware.show_draft(uid, draw_id, preview=False)
    elif draw_id and state == "s_add":
        middleware.show_subs(uid, draw_id)


# ======================= РЕЗЕРВНАЯ КОПИЯ =======================
def _is_admin(user):
    username = (getattr(user, "username", "") or "").lower()
    return bool((username and username == config.ADMIN_USERNAME) or str(user.id) in config.ADMIN_IDS)


@bot.message_handler(commands=["backup"], func=lambda m: m.chat.type == "private")
def cmd_backup(message):
    if not _is_admin(message.from_user):
        return
    try:
        send_backup(message.chat.id)
    except Exception:
        log.exception("backup")


def _restore_command(m):
    words = (m.caption or "").split()
    return bool(words) and words[0].split("@")[0] == "/restore"


@bot.message_handler(content_types=["document"],
                     func=lambda m: m.chat.type == "private" and _restore_command(m))
def cmd_restore(message):
    if not _is_admin(message.from_user):
        return
    try:
        info = bot.get_file(message.document.file_id)
        raw = json.loads(bot.download_file(info.file_path).decode("utf-8"))
        db.replace_all(raw)
        middleware.invalidate_ref_counts()
        bot.send_message(message.chat.id, "✅ Данные восстановлены из резервной копии.")
    except Exception as e:
        log.exception("restore")
        bot.send_message(message.chat.id,
                         f"⚠️ Не удалось восстановить данные: {esc(short(str(e), 200))}")


@bot.message_handler(content_types=["text", "photo", "document", "animation", "video"],
                     func=lambda m: m.chat.type == "private")
def router(m):
    try:
        uid = m.chat.id
        middleware.track_activity("event")
        ensure_user(m.from_user)
        text = m.text if m.content_type == "text" else None

        if text in MENU_LABELS:
            fsm.remove_state(uid)
            return send_menu(uid)
        if text in MENU_ACTIONS:  # кнопка главного меню всегда прерывает текущий шаг
            fsm.remove_state(uid)
            return MENU_HANDLERS[MENU_ACTIONS[text]](m)

        state, data = fsm.get_state(uid)
        if state == "idle":
            return
        if text in BACK_LABELS:
            return go_back(uid, state, data)
        handler = STATE_HANDLERS.get(state)
        if handler is None:
            fsm.remove_state(uid)
            return send_menu(uid)
        handler(m, T(uid), data, state)
    except Exception:
        log.exception("router")
        try:
            bot.send_message(m.chat.id, T(m.chat.id)["common"]["error"])
        except Exception:
            pass


UNSUPPORTED_TYPES = ["voice", "audio", "sticker", "video_note", "location",
                     "contact", "poll", "venue", "dice", "game"]


@bot.message_handler(content_types=UNSUPPORTED_TYPES,
                     func=lambda m: m.chat.type == "private")
def h_unsupported(m):
    """Голосовые, стикеры и прочее: без этого бот молча «зависает» на шаге."""
    uid = m.chat.id
    try:
        ensure_user(m.from_user)
        state, _ = fsm.get_state(uid)
        if state in FIELD_OF:
            markup = kb_for(uid, FIELD_OF[state])
        elif state in ("c_chat", "c_mode", "e_input", "s_add"):
            markup = keyboard.back_kb(uid)
        else:
            markup = keyboard.main_menu(uid)
        bot.send_message(uid, T(uid)["common"]["unsupported"], reply_markup=markup)
    except Exception:
        log.exception("unsupported_message")


# ======================= CALLBACK-КНОПКИ =======================
def owned(call, raw_id):
    t = T(call.from_user.id, call.from_user.language_code)["common"]
    try:
        d = db.get_one(models.Draw, id=int(raw_id))
    except ValueError:
        d = None
    if not d:
        answer(call, t["not_found"], True)
    elif d.owner_id != str(call.from_user.id):
        answer(call, t["not_yours"], True)
    else:
        return d
    return None


def do_publish(uid, d, call):
    t = T(uid)
    now = utcnow()
    start = d.start_at if (d.start_at and d.start_at > now) else now
    mode = middleware.finish_mode(d)
    if mode in ("time", "both"):
        if d.end_at is None:
            return answer(call, t["draw"]["need_end"], True)
        if d.end_at <= now or start >= d.end_at:
            return answer(call, t["draw"]["over_time"], True)
    if mode in ("count", "both") and not d.max_players:
        return answer(call, t["draw"]["need_target"], True)
    if mode in ("count", "both") and d.winners_count > d.max_players:
        return answer(call, t["draw"]["winners_over_target"].format(
            winners=d.winners_count, target=d.max_players), True)
    if not db.update(models.Draw, {"status": "scheduled", "start_at": start}, id=d.id, status="draft"):
        return answer(call, t["draw"]["not_editable"], True)
    answer(call)
    if start > now:
        return bot.send_message(uid, t["draw"]["scheduled"].format(
            start=fmt_dt(start, user_tz(uid)), tz=tz_name(user_tz(uid), uid)), reply_markup=keyboard.main_menu(uid))
    ok, res = middleware.publish_draw(d.id)
    if ok:
        text = t["draw"]["published"] + (f"\n{res}" if res else "")
        if not d.channel_username:
            text += "\n\n" + t["draw"]["private_channel_note"]
        bot.send_message(uid, text, reply_markup=keyboard.main_menu(uid), disable_web_page_preview=True)


def do_action(uid, d, action, call):
    t = T(uid)
    if action == "del" and d.status != "active":
        middleware.delete_draw(d.id)
        answer(call, t["common"]["deleted"])
        return show_list(uid, 0, call.message)
    if action == "cancel" and d.status in ("scheduled", "active"):
        answer(call, t["common"]["cancelled"])
        middleware.cancel_draw(d.id)
        return show_card(uid, db.get_one(models.Draw, id=d.id), call.message)
    if action == "fin" and d.status == "active":
        answer(call, t["my"]["working"])
        middleware.finish_draw(d.id)
    elif action in ("rr", "rrx") and d.status == "finished":
        answer(call, t["my"]["working"])
        middleware.finish_draw(d.id, reroll=True, exclude_previous=(action == "rrx"))
    else:
        return answer(call, t["draw"]["not_editable"], True)
    show_card(uid, db.get_one(models.Draw, id=d.id), call.message)


def channel_reroll(call, raw_id):
    """Кнопка «Переиграть» под постом в канале — доступна только владельцу."""
    uid = call.from_user.id
    d = owned(call, raw_id)
    if d is None:
        return
    if d.status != "finished":
        return answer(call, T(uid)["draw"]["not_editable"], True)
    answer(call, T(uid)["my"]["working"])
    middleware.finish_draw(d.id, reroll=True)


def choose_mode(call, p):
    uid = call.from_user.id
    t = T(uid)
    try:
        draw_id, mode = int(p[1]), p[2]
    except (IndexError, ValueError):
        return answer(call)
    if mode not in ("time", "count", "both"):
        return answer(call)

    if draw_id == 0:
        state, data = fsm.get_state(uid)
        if state != "c_mode":
            return answer(call, t["common"]["stale"], True)
        data["finish_mode"] = mode
        answer(call)
        _clear_buttons(uid, call)
        if mode in ("count", "both"):
            fsm.set_state(uid, "c_target", **data)
            return ask(uid, "target")
        fsm.set_state(uid, "c_end", **data)
        return ask(uid, "end")

    d = owned(call, str(draw_id))
    if d is None:
        return
    if d.status != "draft":
        return answer(call, t["draw"]["not_editable"], True)
    db.update(models.Draw, {"finish_mode": mode, "end_at": None} if mode == "count"
              else {"finish_mode": mode}, id=d.id)
    answer(call)
    _clear_buttons(uid, call)
    d = db.get_one(models.Draw, id=d.id)
    if mode == "both" and not d.max_players:
        fsm.set_state(uid, "e_input", draw_id=d.id, field="target")
        return ask(uid, "target", d.id)
    if mode in ("time", "both") and not d.end_at:
        fsm.set_state(uid, "e_input", draw_id=d.id, field="end")
        return ask(uid, "end", d.id)
    if mode in ("count", "both") and not d.max_players:
        fsm.set_state(uid, "e_input", draw_id=d.id, field="target")
        return ask(uid, "target", d.id)
    return show_settings(uid, d, call.message)


def handle_boost(call):
    uid = call.from_user.id
    t = T(uid, call.from_user.language_code)["post"]
    try:
        draw_id = int((call.data or "").split(":")[1])
    except (IndexError, ValueError):
        return answer(call)
    d = db.get_one(models.Draw, id=draw_id)
    if not d or d.status != "active":
        return answer(call, t["boost_finished"], True)
    if not getattr(d, "boost_enabled", 0):
        return answer(call, t["boost_disabled"], True)
    player = db.get_one(models.Player, draw_id=d.id, user_id=str(uid))
    if not player:
        return answer(call, t["not_participating"], True)
    count = middleware.refresh_boost_count(d, uid)
    db.update(models.Player, {"boost_count": count}, id=player.id)
    middleware.send_ticket_info(call.from_user, d)
    return answer(call, t["boost_checked"].format(n=count))


@bot.callback_query_handler(func=lambda c: True)
def on_callback(call):
    try:
        route_callback(call)
    except Exception:
        log.exception("callback")
        answer(call)


def route_callback(call):
    uid = call.from_user.id
    p = (call.data or "").split(":")
    cmd = p[0]

    if cmd == "noop":
        return answer(call)
    if cmd == "done":
        return answer(call, T(uid, call.from_user.language_code)["post"]["finished"], True)
    ensure_user(call.from_user)
    t = T(uid)
    middleware.track_activity("event")

    if cmd == "an":
        answer(call)
        return edit_or_send(uid, call.message, analytics_text(uid), keyboard.analytics_kb(uid))

    if cmd == "join":
        text, alert = middleware.start_join(call)
        return answer(call, text or None, alert)
    if cmd == "rjoin":
        return answer(call, t["post"]["reaction_hint"], True)
    if cmd == "cap":
        text, alert = middleware.handle_captcha(call)
        return answer(call, text or None, alert)
    if cmd == "boost":
        return handle_boost(call)
    if cmd == "mydel":
        return handle_my_data(call, p)
    if cmd == "res":
        try:
            draw_id = int(p[1])
        except (IndexError, ValueError):
            return answer(call)
        d = db.get_one(models.Draw, id=draw_id)
        if not d or d.status != "finished":
            return answer(call, t["post"]["results_not_ready"], True)
        if call.message is not None and call.message.chat.type == "private" and d.owner_id == str(uid):
            answer(call)
            return show_results(uid, d, call.message)
        return show_results(uid, d, call=call, public=True)

    if cmd == "usr":
        if not is_users_admin(uid, getattr(call.from_user, "username", None)):
            return answer(call)
        try:
            page = int(p[1])
        except (IndexError, ValueError):
            page = 0
        answer(call)
        return show_users(uid, page, call.message)

    if cmd == "st":
        if not is_users_admin(uid, getattr(call.from_user, "username", None)):
            return answer(call)
        answer(call)
        view = p[1] if len(p) > 1 else "main"
        if view == "users":
            return show_users(uid, 0, call.message)
        if view == "chats":
            return show_stats_chats(uid, call.message)
        if view == "draws":
            return show_stats_draws(uid, call.message)
        return show_stats(uid, call.message)

    if cmd == "ad":
        if not is_users_admin(uid, getattr(call.from_user, "username", None)):
            return answer(call)
        answer(call)
        view = p[1] if len(p) > 1 else "main"
        if view == "live":
            return show_live(uid, call.message)
        if view == "stats":
            return show_stats(uid, call.message)
        if view == "users":
            return show_users(uid, 0, call.message)
        if view == "chats":
            return show_stats_chats(uid, call.message)
        if view == "draws":
            return show_stats_draws(uid, call.message)
        if view == "export":
            return send_users_csv(uid)
        if view == "backup":
            return send_backup(uid)
        if view == "restore":
            return bot.send_message(uid, t["admin"]["restore_help"],
                                    reply_markup=keyboard.admin_kb(uid),
                                    disable_web_page_preview=True)
        return show_admin(uid, call.message)

    if cmd == "lst":
        try:
            page = int(p[1])
        except (IndexError, ValueError):
            page = 0
        answer(call)
        return show_list(uid, page, call.message)
    if cmd == "chr":
        answer(call)
        middleware.invalidate_chat_cache()
        return show_channels(uid, call.message)
    if cmd == "chm":
        answer(call)
        fsm.set_state(uid, "c_chat")
        return bot.send_message(uid, t["draw"]["prompt_chat"], reply_markup=keyboard.back_kb(uid),
                                disable_web_page_preview=True)
    if cmd == "chi":
        return answer(call, t["channels"]["how"], True)
    if cmd == "chn":
        return answer(call, t["channels"]["not_admin"], True)
    if cmd == "ch":
        return begin_create(uid, p[1] if len(p) > 1 else "", call)
    if cmd == "mode":
        return choose_mode(call, p)
    if cmd in ("qw", "qm", "qt", "qs", "qe", "qwc", "qmc", "qtc", "qsc", "qec"):
        return quick_choice(call, cmd, p)
    if cmd == "rr":
        return channel_reroll(call, p[1] if len(p) > 1 else "")
    if cmd == "inv":
        answer(call)
        return send_invite(uid)
    if cmd == "pubdel":
        try:
            post_id = int(p[1])
        except (IndexError, ValueError):
            return answer(call)
        return drop_pub_channel(uid, post_id, call)
    if cmd == "rtop":
        try:
            draw_id = int(p[1])
        except (IndexError, ValueError):
            return answer(call)
        d = db.get_one(models.Draw, id=draw_id)
        if not d:
            return answer(call)
        if not getattr(d, "refs_enabled", 0):
            return answer(call, t["post"]["ref_top_disabled"], True)
        answer(call)
        is_owner = str(d.owner_id) == str(uid) or is_users_admin(
            uid, getattr(call.from_user, "username", None))
        text = middleware.referral_leaderboard_text(uid, d, is_owner=is_owner)
        kb = ikb([[(t["post"]["ref_top_post_button"], f"rtpost:{d.id}")]]) if is_owner else None
        return bot.send_message(uid, text, reply_markup=kb, disable_web_page_preview=True)
    if cmd == "rtpost":
        try:
            draw_id = int(p[1])
        except (IndexError, ValueError):
            return answer(call)
        d = db.get_one(models.Draw, id=draw_id)
        if not d or (str(d.owner_id) != str(uid) and not is_users_admin(
                uid, getattr(call.from_user, "username", None))):
            return answer(call)
        answer(call)
        n = middleware.post_referral_leaderboard(d)
        return bot.send_message(uid, t["post"]["ref_top_posted" if n else "ref_top_post_failed"],
                                disable_web_page_preview=True)

    d = owned(call, p[1] if len(p) > 1 else "")
    if d is None:
        return

    if cmd == "dup":
        clone = middleware.clone_draw(d.id, uid)
        if not clone:
            return answer(call, t["common"]["error"], True)
        answer(call, t["my"]["cloned"].format(id=clone.id))
        return show_card(uid, clone, call.message)
    if cmd == "chrs":
        answer(call)
        middleware.invalidate_chat_cache()
        return show_sub_channels(uid, d.id, call.message)
    if cmd == "subm":
        answer(call)
        fsm.set_state(uid, "s_add", draw_id=d.id)
        return bot.send_message(uid, t["subs"]["prompt"], reply_markup=keyboard.back_kb(uid),
                                disable_web_page_preview=True)
    if cmd == "sub":
        if d.status != "draft":
            return answer(call, t["draw"]["not_editable"], True)
        chat_id = p[2] if len(p) > 2 else ""
        chat, err = middleware.verify_channel_for_user(uid, chat_id, need_post=False)
        if err:
            return answer(call, t["draw"][err], True)
        subs = db.select_all(models.DrawChannel, draw_id=d.id)
        if str(chat.id) == d.channel_id or any(c.channel_id == str(chat.id) for c in subs):
            return answer(call, t["subs"]["dup"], True)
        if len(subs) >= config.MAX_SUB_CHANNELS:
            return answer(call, t["subs"]["limit"].format(n=config.MAX_SUB_CHANNELS), True)
        db.new(models.DrawChannel, draw_id=d.id, channel_id=str(chat.id),
               title=chat.title or str(chat.id),
               link=f"https://t.me/{chat.username}" if chat.username else "")
        answer(call, t["subs"]["added"])
        return middleware.show_subs(uid, d.id, call.message)

    if cmd == "v":
        answer(call)
        return show_card(uid, d, call.message)
    if cmd == "dr":
        answer(call)
        return middleware.show_draft(uid, d.id, preview=False)
    if cmd == "pl":
        data, n = middleware.players_csv(d.id)
        if n == 0:
            return answer(call, t["my"]["no_players"], True)
        answer(call)
        return bot.send_document(uid, data, caption=t["my"]["players_caption"].format(id=d.id, n=n))
    if cmd == "chk":
        if d.status != "active":
            return answer(call, t["draw"]["not_editable"], True)
        players = db.select_all(models.Player, draw_id=d.id)
        if not players:
            return answer(call, t["my"]["no_players"], True)
        if config.STRICT_SUBS_MAX and len(players) > config.STRICT_SUBS_MAX:
            return answer(call, t["my"]["subs_check_too_many"].format(n=config.STRICT_SUBS_MAX), True)
        kept, excluded, failed = middleware.filter_subscribed(d, players)
        text = t["my"]["subs_check"].format(ok=len(kept), total=len(players), left=excluded)
        if failed:
            text += " " + t["my"]["subs_check_failed"]
        return answer(call, text, True)
    if cmd == "win":
        answer(call)
        return show_results(uid, d, call.message)
    if cmd == "cf":
        action = p[2] if len(p) > 2 else ""
        ok = {"del": d.status != "active",
              "fin": d.status == "active",
              "rr": d.status == "finished",
              "rrx": d.status == "finished",
              "cancel": d.status in ("scheduled", "active")}.get(action)
        if not ok:
            return answer(call, t["draw"]["not_editable"], True)
        answer(call)
        return edit_or_send(uid, call.message, t["my"]["confirm"][action].format(id=d.id),
                            keyboard.confirm_kb(uid, d.id, action))
    if cmd == "do":
        if len(p) < 3:
            return answer(call)
        return do_action(uid, d, p[2], call)

    # ---- дальше только для черновиков ----
    if cmd == "ed" and len(p) > 2 and p[2] == "open":
        if d.status == "scheduled":
            db.update(models.Draw, {"status": "draft"}, id=d.id, status="scheduled")
        elif d.status != "draft":
            return answer(call, t["draw"]["not_editable"], True)
        answer(call)
        return middleware.show_draft(uid, d.id)
    if d.status != "draft":
        return answer(call, t["draw"]["not_editable"], True)

    if cmd == "fmt":
        answer(call)
        return show_settings(uid, d, call.message)
    if cmd == "tog":
        field = p[2] if len(p) > 2 else ""
        if field not in ("refs", "boost", "entry", "dice", "subs"):
            return answer(call)
        if field == "entry":
            current = getattr(d, "entry_mode", "button")
            db.update(models.Draw, {"entry_mode": "reaction" if current != "reaction" else "button"},
                      id=d.id)
            answer(call)
            return show_settings(uid, db.get_one(models.Draw, id=d.id), call.message)
        if field == "dice":
            db.update(models.Draw, {"dice_enabled": 0 if getattr(d, "dice_enabled", 0) else 1},
                      id=d.id)
            answer(call)
            return show_settings(uid, db.get_one(models.Draw, id=d.id), call.message)
        if field == "subs":
            db.update(models.Draw, {"strict_subs": 0 if getattr(d, "strict_subs", 1) else 1},
                      id=d.id)
            answer(call)
            return show_settings(uid, db.get_one(models.Draw, id=d.id), call.message)
        key = "refs_enabled" if field == "refs" else "boost_enabled"
        new = 0 if getattr(d, key) else 1
        values = {key: new}
        if field == "boost" and new and not d.boost_tickets:
            values["boost_tickets"] = config.BOOST_TICKETS_DEFAULT
        db.update(models.Draw, values, id=d.id)
        answer(call)
        return show_settings(uid, db.get_one(models.Draw, id=d.id), call.message)

    if cmd == "ed" and len(p) > 2 and p[2] in FIELDS:
        answer(call)
        fsm.set_state(uid, "e_input", draw_id=d.id, field=p[2])
        return ask(uid, p[2], d.id)
    if cmd == "pub":
        if len(p) > 2:
            return add_pub_channel(uid, d, p[2], call)
        return do_publish(uid, d, call)
    if cmd == "pubs":
        answer(call)
        return show_pubs(uid, d.id, call.message)
    if cmd == "pubsadd":
        answer(call)
        return show_pub_channels(uid, d.id, call.message)
    if cmd == "pubr":
        answer(call)
        middleware.invalidate_chat_cache()
        return show_pub_channels(uid, d.id, call.message)
    if cmd == "subs":
        answer(call)
        return middleware.show_subs(uid, d.id, call.message)
    if cmd == "subadd":
        if db.count(models.DrawChannel, draw_id=d.id) >= config.MAX_SUB_CHANNELS:
            return answer(call, t["subs"]["limit"].format(n=config.MAX_SUB_CHANNELS), True)
        answer(call)
        return show_sub_channels(uid, d.id, call.message)
    if cmd == "subdel":
        try:
            sub_id = int(p[2])
        except (IndexError, ValueError):
            return answer(call)
        db.delete(models.DrawChannel, id=sub_id, draw_id=d.id)
        answer(call)
        return middleware.show_subs(uid, d.id, call.message)
    answer(call)


def _shutdown(signum, _frame):
    log.info("остановка по сигналу %s", signum)
    middleware.stop_worker()
    try:
        bot.stop_polling()
    except Exception:
        log.debug("stop_polling", exc_info=True)
    db.save()


def _setup_commands():
    try:
        bot.set_my_commands([
            telebot.types.BotCommand("start", "Меню"),
            telebot.types.BotCommand("help", "Как пользоваться ботом"),
            telebot.types.BotCommand("mydata", "Мои данные и удаление"),
            telebot.types.BotCommand("cancel", "Отменить текущий шаг"),
        ])
    except Exception:
        log.debug("не удалось установить список команд", exc_info=True)


PENDING_CHAT_FIELDS = ("my_chat_member", "channel_post",
                       "message_reaction", "message_reaction_count")


def _drain_pending_chat_updates(allowed_updates):
    """Обрабатывает ожидающие обновления о чатах, но не старые кнопки.

    Telegram хранит обновления, пока бот офлайн. skip_pending выбросил бы и
    добавление бота в канал, поэтому забираем только события каналов/реакций.
    """
    offset = None
    for _ in range(100):
        try:
            updates = bot.get_updates(offset=offset, timeout=0, limit=100,
                                      allowed_updates=allowed_updates)
        except Exception:
            log.debug("не удалось прочитать ожидающие обновления", exc_info=True)
            return
        if not updates:
            return
        safe = [u for u in updates
                if any(getattr(u, field, None) is not None for field in PENDING_CHAT_FIELDS)]
        if safe:
            try:
                bot.process_new_updates(safe)
            except Exception:
                log.exception("ошибка обработки ожидающих обновлений")
        offset = updates[-1].update_id + 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    _setup_commands()
    middleware.start_worker()
    log.info("бот запущен")
    allowed_updates = ["message", "callback_query", "my_chat_member", "channel_post",
                       "message_reaction", "message_reaction_count"]
    _drain_pending_chat_updates(allowed_updates)
    try:
        bot.infinity_polling(allowed_updates=allowed_updates, skip_pending=False)
    finally:
        middleware.stop_worker()
        db.save()
        log.info("бот остановлен")
