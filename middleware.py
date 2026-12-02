import csv
import io
import json
import logging
import queue
import random
import re
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import quote

import telebot
from telebot.apihelper import ApiTelegramException

import captcha
import config
import fair
import keyboard
import models
from app import bot, db
from base import IntegrityError
from models import utcnow
from tool import (T, TD, boost_link, bot_username, esc, fmt_dt, ikb, is_users_admin,
                  plain_len, short, tz_name, user_tz)

log = logging.getLogger("bot.middleware")

OK_STATUSES = ("member", "administrator", "creator")
FINISH_MODES = ("time", "count", "both")
_bot_id = None
_last_edit = {}          # draw_id -> время последнего обновления счётчика
_synced = set()          # draw_id, у которых кнопка уже переведена на URL-вид
_ref_cache = None        # user_id -> число приглашённых (см. ref_counts)
_rng = random.SystemRandom()


def _mode(d):
    mode = getattr(d, "finish_mode", "time") or "time"
    return mode if mode in FINISH_MODES else "both"


def finish_mode(d):
    """both без цели фактически работает как time (совместимость со старыми розыгрышами)."""
    mode = _mode(d)
    if mode == "both" and not getattr(d, "max_players", 0):
        return "time"
    return mode


def invite_link(user_id, draw_id=None):
    username = bot_username()
    if not username:
        return ""
    if draw_id:
        return f"https://t.me/{username}?start=dref_{draw_id}_{user_id}"
    return f"https://t.me/{username}?start=ref_{user_id}"


def _fetch_boost_count(d, user_id):
    """Сколько бустов пользователь дал каналу. 0, если проверить не удалось."""
    if not getattr(d, "boost_enabled", 0):
        return 0
    try:
        result = bot.get_user_chat_boosts(d.channel_id, int(user_id))
        return len(getattr(result, "boosts", None) or [])
    except Exception:
        return 0


def refresh_boost_count(d, user_id):
    return _fetch_boost_count(d, user_id)


def ref_counts():
    """user_id пригласившего -> сколько пользователей он пригласил.

    Кэш: раньше здесь был полный скан всех пользователей на каждый вход в
    розыгрыш (сотни миллисекунд на большой базе).
    """
    global _ref_cache
    if _ref_cache is None:
        counts = {}
        for user in db.select_all(models.User):
            inviter = str(getattr(user, "referred_by", "") or "")
            if inviter:
                counts[inviter] = counts.get(inviter, 0) + 1
        _ref_cache = counts
    return _ref_cache


def invalidate_ref_counts():
    global _ref_cache
    _ref_cache = None


def draw_ref_counts(draw_id):
    """user_id пригласившего -> сколько участников он привёл именно в этот розыгрыш."""
    counts = {}
    for ref in db.select_all(models.DrawRef, draw_id=draw_id):
        inviter = str(ref.inviter_id or "")
        if inviter:
            counts[inviter] = counts.get(inviter, 0) + 1
    return counts


def draw_ref_total(draw_id):
    return db.count(models.DrawRef, draw_id=draw_id)


# ---- Фоновые задачи ----
_tasks = queue.Queue()
_bg_thread = None
_worker_thread = None
_stop = threading.Event()


def run_in_background(fn, *args):
    """Тяжёлая работа не должна занимать поток обработчика.

    До start_worker (например, в тестах) задача выполняется синхронно.
    """
    if _bg_thread is None or not _bg_thread.is_alive():
        return fn(*args)
    _tasks.put((fn, args))
    return None


def _bg_loop():
    while True:
        item = _tasks.get()
        try:
            if item is None:
                return
            fn, args = item
            try:
                fn(*args)
            except Exception:
                log.exception("фоновая задача %s", getattr(fn, "__name__", fn))
        finally:
            _tasks.task_done()


def tickets_for(d, player, refs=0, boost=None):
    boost = getattr(player, "boost_count", 0) if boost is None else boost
    boost = boost or 0
    refs = refs or 0
    tickets = 1
    if getattr(d, "refs_enabled", 0):
        tickets += refs * config.REF_BONUS_TICKETS
    if getattr(d, "boost_enabled", 0):
        per_boost = getattr(d, "boost_tickets", 0) or config.BOOST_TICKETS_DEFAULT
        tickets += boost * per_boost
    return max(1, tickets)


def total_tickets(d, players=None, refs=None):
    players = players if players is not None else db.select_all(models.Player, draw_id=d.id)
    refs = refs if refs is not None else draw_ref_counts(d.id)
    return sum(tickets_for(d, p, refs.get(str(p.user_id), 0), p.boost_count) for p in players)


def ticket_text(d, user_id, refs=None):
    player = db.get_one(models.Player, draw_id=d.id, user_id=str(user_id))
    if not player:
        return ""
    refs = refs if refs is not None else draw_ref_counts(d.id)
    player_refs = refs.get(str(user_id), 0)
    tickets = tickets_for(d, player, player_refs, player.boost_count)
    total = total_tickets(d, refs=refs)
    chance = (tickets * 100.0 / total) if total else 0.0
    t = T(user_id)["post"]
    parts = [t["tickets_title"].format(tickets=tickets)]
    if getattr(d, "refs_enabled", 0) or getattr(d, "boost_enabled", 0):
        extras = [t["tickets_base"]]
        if getattr(d, "refs_enabled", 0):
            extras.append(t["tickets_refs"].format(refs=player_refs))
        if getattr(d, "boost_enabled", 0):
            extras.append(t["tickets_boost"].format(
                boost=player.boost_count or 0,
                per_boost=getattr(d, "boost_tickets", 0) or config.BOOST_TICKETS_DEFAULT,
            ))
        parts.append(" · ".join(extras))
    parts.append(t["tickets_total"].format(total=total, chance=f"{chance:.2f}"))
    return "\n".join(parts)


def send_ticket_info(user, d):
    """Сообщение участнику с его билетами и кнопками «пригласить»/«забустить»."""
    if not (getattr(d, "refs_enabled", 0) or getattr(d, "boost_enabled", 0)):
        return
    text = ticket_text(d, user.id)
    if not text:
        return
    texts = T(user.id, getattr(user, "language_code", None))
    t = texts["post"]
    rows = []
    link = invite_link(user.id, d.id)
    if getattr(d, "refs_enabled", 0) and link:
        text += "\n" + t["invite_link_line"].format(link=f"<code>{link}</code>")
        rows.append([(t["invite_button"], f"inv:{d.id}")])
        rows.append([(t["ref_top_button"], f"rtop:{d.id}")])
    if getattr(d, "boost_enabled", 0):
        boost = boost_link(d)
        if boost:
            rows.append([(t["boost_button"].format(n=getattr(d, "boost_tickets", 0) or config.BOOST_TICKETS_DEFAULT),
                          boost, "primary")])
        rows.append([(t["boost_check"], f"boost:{d.id}")])
    post = post_link(d)
    if post:
        rows.append([(t["share_button"], "https://t.me/share/url?url=" + quote(post, safe="")
                      + "&text=" + quote(t["share_text"], safe=""))])
    try:
        bot.send_message(user.id, text, reply_markup=ikb(rows) if rows else None,
                         disable_web_page_preview=True)
    except Exception:
        pass


def bot_id():
    global _bot_id
    if _bot_id is None:
        _bot_id = bot.get_me().id
    return _bot_id


# ======================= АВТООБНАРУЖЕНИЕ КАНАЛОВ =======================
_chat_cache = {}          # (user_id, need_post) -> (время, [(BotChat, is_admin), ...])


def remember_chat(chat, user_id=None, can_post=None):
    """Сохраняет канал/группу, куда добавлен бот, чтобы показывать её кнопкой."""
    if chat is None or chat.type == "private":
        return
    chat_id = str(chat.id)
    existing = db.get_one(models.BotChat, chat_id=chat_id)
    if existing and existing.seen_at \
            and (utcnow() - existing.seen_at).total_seconds() < 60 \
            and (can_post is None or bool(existing.can_post) == bool(can_post)):
        return  # частые посты в канале не должны писать в БД на каждое сообщение
    fields = {
        "title": chat.title or "",
        "username": chat.username or "",
        "type": chat.type,
        "seen_at": utcnow(),
    }
    if can_post is not None:
        fields["can_post"] = 1 if can_post else 0
    if existing:
        if user_id and not existing.added_by:
            fields["added_by"] = str(user_id)
        db.update(models.BotChat, fields, chat_id=chat_id)
    else:
        try:
            db.new(models.BotChat, chat_id=chat_id, added_by=str(user_id or ""), **fields)
        except Exception:  # параллельный update уже вставил строку
            db.update(models.BotChat, fields, chat_id=chat_id)
    _chat_cache.clear()


def forget_chat(chat_id):
    db.delete(models.BotChat, chat_id=str(chat_id))
    _chat_cache.clear()


def invalidate_chat_cache():
    _chat_cache.clear()


def _as_chat_ref(chat_id):
    s = str(chat_id)
    return int(s) if re.fullmatch(r"-?\d+", s) else s


def _check_chat_access(chat, user_id, need_post=True, require_post=None):
    if require_post is None:
        require_post = need_post
    if chat.type == "private":
        return None, "bad_chat"
    try:
        bm = bot.get_chat_member(chat.id, bot_id())
    except Exception:
        return None, "bot_not_admin"
    if bm.status not in ("creator", "administrator"):
        return None, "bot_not_admin"
    if need_post:
        try:
            um = bot.get_chat_member(chat.id, user_id)
        except Exception:
            return None, "not_admin"
        if um.status not in ("creator", "administrator"):
            return None, "not_admin"
    can_post = (chat.type != "channel" or bm.status == "creator"
                or bool(getattr(bm, "can_post_messages", False)))
    if require_post and chat.type == "channel" and not can_post:
        return None, "bot_cant_post"
    remember_chat(chat, user_id, can_post=can_post)
    return chat, None


def verify_channel_for_user(user_id, chat_id, need_post=True):
    """Проверяет права пользователя и бота. Возвращает (chat, None) или (None, ключ_ошибки)."""
    try:
        chat = bot.get_chat(_as_chat_ref(chat_id))
    except Exception:
        return None, "chat_not_found"
    if need_post and is_users_admin(user_id):
        return _check_chat_access(chat, user_id, need_post=False, require_post=True)
    return _check_chat_access(chat, user_id, need_post)


def available_channels(user_id, need_post=True):
    """Каналы, где бот администратор.

    Для создания розыгрыша пользователь должен быть администратором канала, а бот —
    иметь право публикации. Для дополнительных каналов подписки достаточно, чтобы
    бот был администратором: пользователю не нужно быть админом такого канала.
    """
    key = str(user_id)
    cache_key = (key, bool(need_post))
    cached = _chat_cache.get(cache_key)
    if cached and time.time() - cached[0] < config.CHANNEL_CACHE_TTL:
        return cached[1]
    result = []
    admin_all = is_users_admin(user_id)
    for c in db.select_all(models.BotChat, order_by=models.BotChat.title):
        try:
            bm = bot.get_chat_member(c.chat_id, bot_id())
        except Exception:
            bm = None
        if bm is not None:
            if bm.status not in ("creator", "administrator"):
                db.delete(models.BotChat, chat_id=c.chat_id)
                continue
            bot_can_post = (c.type != "channel" or bm.status == "creator"
                            or bool(getattr(bm, "can_post_messages", False)))
        else:
            # Telegram временно недоступен — доверяем сохранённому состоянию.
            bot_can_post = bool(c.can_post)
        try:
            um = bot.get_chat_member(c.chat_id, user_id)
            is_admin = um.status in ("creator", "administrator")
        except Exception:
            is_admin = str(c.added_by or "") == key
        if need_post and not is_admin and str(c.added_by or "") != key and not admin_all:
            continue
        if need_post and not bot_can_post and not is_admin and not admin_all:
            continue
        if bool(c.can_post) != bot_can_post:
            db.update(models.BotChat, {"can_post": 1 if bot_can_post else 0},
                      chat_id=c.chat_id)
            c.can_post = 1 if bot_can_post else 0
        if is_admin and not c.added_by:
            db.update(models.BotChat, {"added_by": key}, chat_id=c.chat_id)
            c.added_by = key
        result.append((c, is_admin))
        if len(result) >= config.MAX_LISTED_CHANNELS:
            break
    _chat_cache[cache_key] = (time.time(), result)
    return result


# ======================= КАНАЛЫ / ЧАТЫ =======================
def extract_chat_ref(message):
    """Достаёт канал из пересланного поста, @username, ссылки t.me/... или числового id."""
    chat = getattr(message, "forward_from_chat", None)
    if chat is None:
        origin = getattr(message, "forward_origin", None)
        chat = getattr(origin, "chat", None) if origin else None
    if chat is not None:
        return chat.id
    text = (message.text or "").strip()
    m = re.match(r"^(?:https?://)?t\.me/([A-Za-z0-9_]{4,})/?$", text)
    if m:
        return "@" + m.group(1)
    if re.match(r"^@[A-Za-z0-9_]{4,}$", text):
        return text
    if re.match(r"^-\d{5,}$", text):
        return int(text)
    return None


def resolve_chat(message, user_id, need_post=True):
    """Возвращает (chat, None) или (None, ключ_ошибки из texts['draw'])."""
    ref = extract_chat_ref(message)
    if ref is None:
        return None, "chat_not_found"
    try:
        chat = bot.get_chat(ref)
    except Exception:
        return None, "chat_not_found"
    return _check_chat_access(chat, user_id, need_post)


def post_link(d):
    post = next((p for p in db.select_all(models.DrawPost, order_by=models.DrawPost.id, draw_id=d.id)
                 if p.message_id and str(p.channel_id) == str(d.channel_id)), None)
    if post is None:
        post = next((p for p in db.select_all(models.DrawPost, order_by=models.DrawPost.id, draw_id=d.id)
                     if p.message_id), None)
    if post is not None:
        return _chat_post_link(post.channel_username, post.channel_id, post.message_id)
    if not d.message_id:
        return None
    return _chat_post_link(d.channel_username, d.channel_id, d.message_id)


def _chat_post_link(username, channel_id, message_id):
    if username:
        return f"https://t.me/{username}/{message_id}"
    cid = str(channel_id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return None


def _ensure_primary_post(d):
    posts = db.select_all(models.DrawPost, order_by=models.DrawPost.id, draw_id=d.id)
    if posts:
        return posts[0]
    return db.new(models.DrawPost, draw_id=d.id, channel_id=str(d.channel_id),
                  channel_name=d.channel_name or "", channel_username=d.channel_username or "",
                  message_id=d.message_id or 0, shown_count=d.shown_count or 0)


def draw_posts(d, sent_only=False):
    posts = db.select_all(models.DrawPost, order_by=models.DrawPost.id, draw_id=d.id)
    if not posts:
        posts = [_ensure_primary_post(d)]
    if sent_only:
        posts = [p for p in posts if p.message_id]
    return posts


def send_post(chat_id, file_type, file_id, text, markup=None, reply_to=None):
    kw = {"reply_markup": markup}
    if reply_to:
        kw["reply_to_message_id"] = reply_to
    if file_type == "photo":
        return bot.send_photo(chat_id, file_id, caption=text, **kw)
    if file_type == "animation":
        return bot.send_animation(chat_id, file_id, caption=text, **kw)
    if file_type == "video":
        return bot.send_video(chat_id, file_id, caption=text, **kw)
    if file_type == "document":
        return bot.send_document(chat_id, file_id, caption=text, **kw)
    return bot.send_message(chat_id, text, **kw)


# ======================= ЧЕРНОВИК / КАРТОЧКА =======================
def draw_summary(uid, d):
    t = T(uid)
    s = t["draw"]["summary"]
    tz = user_tz(uid)
    subs = db.select_all(models.DrawChannel, draw_id=d.id)
    mode = finish_mode(d)
    display_mode = mode
    if display_mode == "count":
        end_text = s["by_count"].format(n=d.max_players)
    elif display_mode == "both":
        end_text = f"{fmt_dt(d.end_at, tz)} / {s['by_count'].format(n=d.max_players)}"
    else:
        end_text = fmt_dt(d.end_at, tz)
    limit = str(d.max_players) if d.max_players else t["common"]["unlimited"]
    refs_text = s["on"] if d.refs_enabled else s["off"]
    boost_text = s["boost_on"].format(n=d.boost_tickets or config.BOOST_TICKETS_DEFAULT) \
        if d.boost_enabled else s["off"]
    lines = [
        s["title"].format(id=d.id, status=f"{t['status_icons'][d.status]} {t['status'][d.status]}"),
        "",
        f"<b>{s['channel']}:</b> {esc(d.channel_name or '')}",
        f"<b>{s['mode']}:</b> {s['mode_' + display_mode]}",
        f"<b>{s['entry']}:</b> "
        + (s["entry_reaction"] if getattr(d, "entry_mode", "button") == "reaction"
           else s["entry_button"]),
        f"<b>{s['start']}:</b> {fmt_dt(d.start_at, tz) if d.start_at else s['on_publish']}",
        f"<b>{s['end']}:</b> {end_text}",
        f"<b>{s['tz']}:</b> {tz_name(tz, uid)}",
        f"<b>{s['winners']}:</b> {d.winners_count}",
        f"<b>{s['target'] if display_mode in ('count', 'both') else s['limit']}:</b> {limit}",
        f"<b>{s['refs']}:</b> {refs_text}",
        f"<b>{s['boost']}:</b> {boost_text}",
        f"<b>{s['dice']}:</b> "
        + (s["on"] if getattr(d, "dice_enabled", 0) else s["off"]),
        f"<b>{s['subs_check']}:</b> "
        + (s["on"] if getattr(d, "strict_subs", 1) else s["off"]),
        f"<b>{s['button']}:</b> {esc(d.button_text or '')}",
        f"<b>{s['subs']}:</b> " + (", ".join(esc(c.title or "") for c in subs) or t["common"]["none"]),
        f"<b>{s['posts_summary']}:</b> "
        + (", ".join(esc(p.channel_name or p.channel_id) for p in draw_posts(d))
           or t["common"]["none"]),
    ]
    if d.status in ("active", "finished"):
        players = db.select_all(models.Player, draw_id=d.id)
        lines.append(f"<b>{s['players']}:</b> {len(players)}")
        lines.append(f"<b>{s['tickets']}:</b> {total_tickets(d, players=players)}")
        boosts = sum(p.boost_count or 0 for p in players)
        if d.boost_enabled and boosts:
            lines.append(f"<b>{s['boosts']}:</b> {boosts}")
    if d.status == "finished" and (d.rerolls or 0):
        lines.append(f"<b>{s['rerolls']}:</b> {d.rerolls}")
    return "\n".join(lines)


def show_draft(uid, draw_id, preview=True):
    d = db.get_one(models.Draw, id=draw_id)
    if not d:
        return
    if preview:
        try:
            send_post(uid, d.file_type, d.file_id, d.text, keyboard.join_kb(d, 0, preview=True))
        except Exception as e:
            bot.send_message(uid, T(uid)["draw"]["preview_failed"].format(err=esc(short(str(e), 200))))
    bot.send_message(uid, draw_summary(uid, d), reply_markup=keyboard.draft_kb(uid, d))


def show_subs(uid, draw_id, message=None):
    d = db.get_one(models.Draw, id=draw_id)
    if not d:
        return
    t = T(uid)["subs"]
    subs = db.select_all(models.DrawChannel, order_by=models.DrawChannel.id, draw_id=d.id)
    lst = "\n".join(
        f"• <a href=\"{c.link}\">{esc(c.title)}</a>" if c.link else f"• {esc(c.title)}" for c in subs
    ) or t["empty"]
    text = t["title"].format(id=d.id, main=esc(d.channel_name or ""), list=lst, limit=config.MAX_SUB_CHANNELS)
    kb = keyboard.subs_kb(uid, d, subs)
    if message is not None:
        try:
            return bot.edit_message_text(text, message.chat.id, message.message_id, reply_markup=kb,
                                         disable_web_page_preview=True)
        except Exception:
            pass
    bot.send_message(uid, text, reply_markup=kb, disable_web_page_preview=True)


# ======================= УЧАСТИЕ =======================
def is_subscribed(chat_id, user_id):
    m = bot.get_chat_member(chat_id, user_id)
    return m.status in OK_STATUSES or (m.status == "restricted" and getattr(m, "is_member", False))


def missing_subscriptions(d, user_id, source_chat=None):
    """(список каналов, на которые не подписан; ошибка_проверки)

    Если участие идёт из конкретного канала публикации, требуем подписку на него,
    а не на основной канал розыгрыша.
    """
    subs = db.select_all(models.DrawChannel, draw_id=d.id)
    if source_chat:
        title = next((p.channel_name for p in draw_posts(d)
                      if str(p.channel_id) == str(source_chat)), None)
        main = [(source_chat, title or str(source_chat))]
    else:
        main = [(d.channel_id, d.channel_name)]
    targets = main + [(c.channel_id, c.title) for c in subs]
    missing = []
    for cid, title in targets:
        try:
            if not is_subscribed(cid, user_id):
                missing.append(title or str(cid))
        except Exception:
            return [], True
    return missing, False


def _retry_after(exc):
    try:
        params = (getattr(exc, "result_json", None) or {}).get("parameters") or {}
        return max(0, int(params.get("retry_after") or 0))
    except (TypeError, ValueError, AttributeError):
        return 0


def _membership(chat_id, user_id, attempts=2):
    """True/False, или None, если Telegram не дал проверить подписку."""
    for attempt in range(attempts):
        try:
            return is_subscribed(chat_id, user_id)
        except ApiTelegramException as e:
            if e.error_code == 429 and attempt + 1 < attempts:
                time.sleep(min(_retry_after(e) or 1, 30))
                continue
            log.debug("не удалось проверить подписку %s в %s: %s", user_id, chat_id, e)
            return None
        except Exception:
            log.debug("не удалось проверить подписку %s в %s", user_id, chat_id, exc_info=True)
            return None
    return None


def filter_subscribed(d, players):
    """Оставляет только тех, кто всё ещё подписан на свой канал и доп. каналы.

    Участник, пришедший из дополнительного канала публикации, проверяется по нему,
    а не по основному каналу розыгрыша.

    Возвращает (оставшиеся, сколько исключено, была ли ошибка проверки).
    Если Telegram не ответил по участнику, он остаётся в списке: сбой API
    не должен лишать человека шанса.
    """
    posts = {str(p.channel_id): (p.channel_name or str(p.channel_id)) for p in draw_posts(d)}
    subs = [(str(c.channel_id), c.title or str(c.channel_id))
            for c in db.select_all(models.DrawChannel, draw_id=d.id)]
    kept, excluded, failed = [], 0, False
    for i, player in enumerate(players):
        if i and config.STRICT_SUBS_DELAY > 0:
            time.sleep(config.STRICT_SUBS_DELAY)
        source = str(getattr(player, "source_chat", "") or "")
        main = (source, posts[source]) if source in posts else (
            str(d.channel_id), d.channel_name or str(d.channel_id))
        ok = True
        for chat_id, _title in [main] + subs:
            state = _membership(chat_id, player.user_id)
            if state is None:
                failed = True
            elif not state:
                ok = False
                break
        if ok:
            kept.append(player)
        else:
            excluded += 1
    return kept, excluded, failed


def _join_precheck(user, draw_id, source_chat=None):
    """Проверяет, может ли пользователь участвовать. (Draw, None) или (None, (текст, alert))."""
    t = T(user.id, user.language_code)["post"]
    try:
        draw_id = int(draw_id)
    except (TypeError, ValueError):
        return None, (t["finished"], True)
    d = db.get_one(models.Draw, id=draw_id)
    if not d or d.status != "active":
        return None, (t["finished"], True)
    if db.get_one(models.Player, draw_id=d.id, user_id=str(user.id)):
        return None, (t["already"], False)
    if d.max_players and db.count(models.Player, draw_id=d.id) >= d.max_players:
        return None, (t["full"], True)

    source = str(source_chat) if source_chat else None
    posts = {str(p.channel_id) for p in draw_posts(d, sent_only=True)}
    if source and source not in posts:
        source = None
    missing, err = missing_subscriptions(d, user.id, source_chat=source)
    if err:
        return None, (t["check_failed"], True)
    if missing:
        return None, (short(t["not_subscribed"].format(channels=", ".join(missing)), 200), True)
    return d, None


def join_draw_by_id(user, draw_id, notify=True, source_chat=None):
    """Записывает участника (после капчи, по реакции или при выключенной капче)."""
    t = T(user.id, user.language_code)["post"]
    d, err = _join_precheck(user, draw_id, source_chat=source_chat)
    if err:
        return err

    name = " ".join(x for x in (user.first_name, user.last_name) if x) or user.username or str(user.id)
    boost_count = _fetch_boost_count(d, user.id)

    def has_room():
        return not (d.max_players and db.count(models.Player, draw_id=d.id) >= d.max_players)

    try:
        player = db.new(models.Player, _guard=has_room, draw_id=d.id, user_id=str(user.id),
                        name=short(name, 64), username=user.username, boost_count=boost_count,
                        source_chat=str(source_chat) if source_chat else "")
    except IntegrityError:
        return t["already"], False
    if player is None:
        return t["full"], True

    _consume_draw_ref(d, user.id)
    track_activity("join")

    # count/both завершит воркер на ближайшем тике, когда увидит достигнутую цель
    if notify:
        send_ticket_info(user, d)
    return t["joined"], False


def _reaction_draw(chat_id, message_id):
    try:
        message_id = int(message_id)
    except (TypeError, ValueError):
        return None
    post = db.get_one(models.DrawPost, channel_id=str(chat_id), message_id=message_id)
    if post:
        d = db.get_one(models.Draw, id=post.draw_id, status="active")
        if d and getattr(d, "entry_mode", "button") == "reaction":
            return d
    for d in db.select_all(models.Draw, status="active", channel_id=str(chat_id),
                           message_id=message_id):
        if getattr(d, "entry_mode", "button") == "reaction":
            return d
    return None


def handle_reaction(update):
    """Участие по реакции на пост розыгрыша. Возвращает True, если участник записан."""
    user = getattr(update, "user", None)
    if user is None or getattr(user, "is_bot", False):
        return False  # анонимные реакции и боты не дают имени для списка
    if not getattr(update, "new_reaction", None):
        return False  # реакцию сняли — уже записанного не удаляем
    chat = getattr(update, "chat", None)
    d = _reaction_draw(getattr(chat, "id", None), getattr(update, "message_id", None))
    if d is None:
        return False
    try:
        text, _ = join_draw_by_id(user, d.id, notify=False,
                                  source_chat=getattr(chat, "id", None))
    except Exception:
        log.exception("не удалось записать участника по реакции #%s", d.id)
        return False
    return text == T(user.id, getattr(user, "language_code", None))["post"]["joined"]


def start_join(call):
    """Нажатие «Участвовать» в канале: проверяем условия и присылаем капчу в личку."""
    user = call.from_user
    try:
        draw_id = int(call.data.split(":")[1])
    except (IndexError, ValueError):
        return T(user.id, user.language_code)["post"]["finished"], True
    source = None
    msg = getattr(call, "message", None)
    if msg is not None and getattr(getattr(msg, "chat", None), "type", "") in (
            "channel", "supergroup", "group"):
        source = msg.chat.id
    return begin_join(user, draw_id, source_chat=source)


def begin_join(user, draw_id, source_chat=None):
    """Проверка условий + отправка капчи. Возвращает (текст, alert) для ответа на callback."""
    d, err = _join_precheck(user, draw_id, source_chat=source_chat)
    if err:
        return err
    if getattr(d, "entry_mode", "button") == "reaction":
        return T(user.id, user.language_code)["post"]["reaction_hint"], True
    if not config.CAPTCHA_ENABLED:
        return join_draw_by_id(user, d.id, source_chat=source_chat)
    # Повторное нажатие не должно плодить новые капчи: показываем уже выданную.
    existing = captcha.get(user.id)
    if existing and existing.get("draw_id") == d.id:
        return _send_captcha(user, d, existing)
    if not captcha.allow(user.id):
        return T(user.id, user.language_code)["captcha"]["too_many_attempts"], True
    return _send_captcha(user, d, source_chat=source_chat)


def take_pending(user_id):
    """Попытка участия, которую бот не смог начать сам (пользователь не открывал бота)."""
    return captcha.pop_pending(user_id)


def _captcha_caption(uid, item):
    t = T(uid)["captcha"]
    color_key, shape_key = item["target"]
    target = t["target"].format(color=t["colors"][color_key], shape=t["shapes"][shape_key])
    return t["caption"].format(target=target)


def _send_captcha(user, d, item=None, source_chat=None):
    t = T(user.id, user.language_code)["captcha"]
    item = item or captcha.make(d.id, source_chat=source_chat)
    kb = keyboard.captcha_kb(d.id, item["nonce"])
    try:
        msg = bot.send_photo(user.id, io.BytesIO(item["png"]), caption=_captcha_caption(user.id, item),
                             parse_mode="HTML", reply_markup=kb)
    except Exception:
        # Бот не может писать первым: запомним попытку и попросим открыть бота.
        captcha.set_pending(user.id, d.id)
        username = bot_username()
        return t["open_bot"].format(bot=f"@{username}" if username else "бот"), True
    captcha.save(user.id, item, msg.chat.id, msg.message_id)
    return "", False


def handle_captcha(call):
    """Нажатие номера на капче. Возвращает (текст, alert) для ответа на callback."""
    user = call.from_user
    uid = user.id
    t = T(uid, user.language_code)["captcha"]
    p = (call.data or "").split(":")
    if len(p) < 4:
        return "", False
    try:
        draw_id, idx = int(p[1]), int(p[3])
    except ValueError:
        return "", False

    item = captcha.get(uid)
    if not item or item.get("nonce") != p[2] or item.get("draw_id") != draw_id:
        return t["expired"], True

    if idx != item["answer"]:
        tries = item.get("tries", 0) + 1
        if tries >= captcha.MAX_TRIES:
            captcha.drop(uid)
            _delete_message(uid, item.get("message_id"))
            return t["too_many"], True
        fresh = captcha.make(draw_id, source_chat=item.get("source_chat"))
        fresh["tries"] = tries
        captcha.save(uid, fresh, item.get("chat_id", uid), item.get("message_id"))
        _replace_captcha(uid, item.get("message_id"), fresh)
        return t["wrong"], False

    captcha.drop(uid)
    _delete_message(uid, item.get("message_id"))
    text, alert = join_draw_by_id(user, draw_id, source_chat=item.get("source_chat") or None)
    try:
        bot.send_message(uid, text, reply_markup=keyboard.main_menu(uid), disable_web_page_preview=True)
    except Exception:
        pass
    return "", False


def _delete_message(chat_id, message_id):
    if not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass


def _replace_captcha(uid, message_id, item):
    caption = _captcha_caption(uid, item)
    kb = keyboard.captcha_kb(item["draw_id"], item["nonce"])
    if message_id:
        try:
            bot.edit_message_media(
                telebot.types.InputMediaPhoto(io.BytesIO(item["png"]), caption=caption, parse_mode="HTML"),
                chat_id=uid, message_id=message_id, reply_markup=kb)
            return
        except Exception:
            _delete_message(uid, message_id)
    try:
        msg = bot.send_photo(uid, io.BytesIO(item["png"]), caption=caption, parse_mode="HTML", reply_markup=kb)
    except Exception:
        return
    captcha.save(uid, item, msg.chat.id, msg.message_id)


# ======================= ПУБЛИКАЦИЯ / ЗАВЕРШЕНИЕ =======================
def publish_draw(draw_id):
    """scheduled -> active и отправка поста. Возвращает (ok, ссылка_или_ошибка)."""
    if not db.update(models.Draw, {"status": "active"}, id=draw_id, status="scheduled"):
        return False, None  # уже опубликован другим потоком
    d = db.get_one(models.Draw, id=draw_id)
    t = TD(d)["post"]
    seed = d.seed or fair.new_seed()
    commit = fair.commit(seed)
    db.update(models.Draw, {"seed": seed, "seed_hash": commit}, id=d.id)
    d = db.get_one(models.Draw, id=d.id)

    text, extra = _post_text(d, t)
    sent, errors = [], []
    for post in draw_posts(d):
        try:
            msg = send_post(post.channel_id, d.file_type, d.file_id, text, keyboard.join_kb(d, 0))
            db.update(models.DrawPost, {"message_id": msg.message_id, "shown_count": 0}, id=post.id)
            if extra:
                try:
                    bot.send_message(post.channel_id, extra, reply_to_message_id=msg.message_id,
                                     disable_web_page_preview=True)
                except Exception:
                    log.debug("не удалось отправить подсказку к посту #%s", d.id, exc_info=True)
            sent.append((post, msg.message_id))
        except Exception as e:
            errors.append((post.channel_name or post.channel_id, str(e)))
    if not sent:
        db.update(models.Draw, {"status": "draft"}, id=d.id)
        try:
            bot.send_message(d.owner_id, T(d.owner_id)["post"]["failed_post"].format(
                id=d.id, channel=", ".join(esc(n) for n, _ in errors) or esc(d.channel_name or ""),
                err=esc(short(errors[0][1] if errors else "", 300))))
        except Exception:
            pass
        return False, errors[0][1] if errors else None
    primary = next((item for item in sent if str(item[0].channel_id) == str(d.channel_id)), sent[0])
    db.update(models.Draw, {"message_id": primary[1], "shown_count": 0}, id=d.id)
    _synced.add(d.id)
    if errors:
        try:
            bot.send_message(d.owner_id, T(d.owner_id)["post"]["partial_post"].format(
                id=d.id, ok=len(sent), failed=", ".join(esc(n) for n, _ in errors)))
        except Exception:
            pass
    return True, post_link(db.get_one(models.Draw, id=d.id))


def _post_text(d, t):
    """Текст поста. Если подсказка не влезает в лимит — выносим её отдельно."""
    text = d.text or ""
    footer = []
    if getattr(d, "entry_mode", "button") == "reaction":
        footer.append(t["reaction_post_hint"])
    if getattr(d, "dice_enabled", 0):
        footer.append(t["dice_post_hint"])
    if not footer:
        return text, ""
    limit = 1024 if (d.file_type or "text") != "text" else 4096
    candidate = text + "\n\n" + "\n".join(footer)
    if plain_len(candidate) <= limit:
        return candidate, ""
    return text, "\n".join(footer)


def load_winners(d):
    try:
        data = json.loads(getattr(d, "winners", None) or "[]")
        return data if isinstance(data, list) else []
    except (TypeError, ValueError):
        return []


def load_reroll_log(d):
    try:
        data = json.loads(getattr(d, "reroll_log", None) or "[]")
        return data if isinstance(data, list) else []
    except (TypeError, ValueError):
        return []


def results_text(d, uid):
    """Итоги: текущие победители + все, кого заменили переигровками."""
    t = T(uid)["post"]
    tz = user_tz(uid)
    winners = load_winners(d)
    history = load_reroll_log(d)
    lines = [t["results_title"].format(id=d.id), "", t["current_winners"]]
    if winners:
        lines.extend(winner_line(i, w) for i, w in enumerate(winners, 1))
    else:
        lines.append(t["no_winners"])

    lines.append("")
    if history:
        lines.append(t["rerolled_winners"])
        total_rounds = len(history)
        for shown, entry in enumerate(reversed(history), 1):
            if not isinstance(entry, dict):
                continue
            round_no = total_rounds - shown + 1
            at = entry.get("at") or ""
            try:
                at = fmt_dt(datetime.fromisoformat(at), tz)
            except (TypeError, ValueError):
                pass
            lines.append(t["reroll_round"].format(n=round_no, date=at))
            old = entry.get("winners") or []
            if old:
                lines.extend(winner_line(i, w) for i, w in enumerate(old, 1))
            else:
                lines.append(t["no_winners"])
    elif (d.rerolls or 0):
        lines.append(t["reroll_history_missing"].format(n=d.rerolls))
    else:
        lines.append(t["no_rerolls"])

    lines.append("")
    lines.append(t["players_count"].format(n=db.count(models.Player, draw_id=d.id)))
    if history and (d.rerolls or 0) > len(history):
        lines.append(t["reroll_history_missing"].format(n=d.rerolls))
    return "\n".join(lines)


def winner_line(index, w):
    """Строка победителя: @username (ссылка), иначе имя со ссылкой tg://user."""
    if not isinstance(w, dict):
        return f"{index}. {esc(str(w))}"
    username = str(w.get("username") or "").lstrip("@")
    name = esc(str(w.get("name") or ""))
    if username:
        label = f"@{esc(username)}"
        return f'{index}. <a href="https://t.me/{esc(username)}">{label}</a>' + (f" — {name}" if name else "")
    uid = w.get("id")
    if uid:
        return f'{index}. <a href="tg://user?id={esc(str(uid))}">{name or esc(str(uid))}</a>'
    return f"{index}. {name}"


def winners_text(winners):
    return "\n".join(winner_line(i, w) for i, w in enumerate(winners, 1))


def _winner_chunks(winners, limit=3500):
    chunks, cur, size = [], [], 0
    for i, w in enumerate(winners, 1):
        line = winner_line(i, w)
        if cur and size + len(line) + 1 > limit:
            chunks.append("\n".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def split_text(text, limit=3500):
    """Режет длинный HTML-текст по строкам, чтобы Telegram не ругался на лимит 4096."""
    parts, cur, size = [], [], 0
    for line in (text or "").split("\n"):
        while len(line) > limit:
            if cur:
                parts.append("\n".join(cur))
                cur, size = [], 0
            parts.append(line[:limit])
            line = line[limit:]
        if cur and size + len(line) + 1 > limit:
            parts.append("\n".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        parts.append("\n".join(cur))
    return parts or [""]


def entries_for(draw_id, d=None, players=None):
    """[(user_id, билеты), ...] в порядке входа — снимок выбора победителей."""
    d = d if d is not None else db.get_one(models.Draw, id=draw_id)
    if players is None:
        players = db.select_all(models.Player, order_by=models.Player.id, draw_id=draw_id)
    refs = draw_ref_counts(draw_id) if (d and getattr(d, "refs_enabled", 0)) else {}
    return [(str(p.user_id), tickets_for(d, p, refs.get(str(p.user_id), 0), p.boost_count))
            for p in players]


def pick_winners(draw_id, count, exclude_ids=None, rng=None):
    """Выбирает победителей. Возвращает (всего_участников, победители, был_ли_откат)."""
    d = db.get_one(models.Draw, id=draw_id)
    players = db.select_all(models.Player, order_by=models.Player.id, draw_id=draw_id)
    entries = entries_for(draw_id, d)
    pool, fallback = fair.pool_split(entries, count, exclude_ids or ())
    by_id = {str(p.user_id): p for p in players}
    chosen = fair.sample(pool, count, rng or _rng)
    winners = [_winner_entry(by_id.get(uid), uid) for uid in chosen]
    return len(players), winners, fallback


def _winner_entry(player, uid):
    if player is None:
        return {"id": str(uid), "name": str(uid), "username": ""}
    return {"id": player.user_id, "name": player.name or player.username or player.user_id,
            "username": player.username or ""}


def announce(d, winners, reroll, n_players=0):
    """Публикует список победителей ответом на пост в каждом канале.

    Возвращает (успех_хотя_бы_где_то, id_последнего_в_основном_канале, [(chat_id, message_id)]).
    """
    t = TD(d)["post"]
    if winners:
        parts = _winner_chunks(winners)
        parts[0] = t["reroll_title" if reroll else "winners_title"] + "\n" + parts[0]
    else:
        parts = [t["no_winners"]]
    if n_players:
        parts[-1] += "\n\n" + t["players_count"].format(n=n_players)
    markup = keyboard.results_kb(d.owner_id, d.id, back=False, button=True)
    posted_any, primary_last, sent = False, None, []
    for post in (draw_posts(d, sent_only=True) or [draw_posts(d)[0]]):
        last_id = None
        ok = True
        for idx, part in enumerate(parts):
            kw = {}
            if post.message_id:
                kw["reply_to_message_id"] = post.message_id
            if idx == len(parts) - 1 and markup is not None:
                kw["reply_markup"] = markup
            try:
                msg = bot.send_message(post.channel_id, part, **kw)
            except Exception:
                kw.pop("reply_to_message_id", None)
                try:
                    msg = bot.send_message(post.channel_id, part, **kw)
                except Exception:
                    ok = False
                    break
            last_id = getattr(msg, "message_id", last_id)
        if ok:
            posted_any = True
            sent.append((str(post.channel_id), last_id))
            if post.channel_id == d.channel_id or primary_last is None:
                primary_last = last_id
    return posted_any, primary_last, sent


def close_post_button(d, n_players):
    t = TD(d)["post"]
    rows = [[(t["finished_button"].format(n=n_players), "done")],
            [(t["results_button"], f"res:{d.id}")]]
    for post in draw_posts(d, sent_only=True):
        try:
            bot.edit_message_reply_markup(post.channel_id, post.message_id, reply_markup=ikb(rows))
        except Exception:
            pass


def _roll_dice(d):
    """Показывает анимацию выбора. Возвращает значение (0, если отправить не удалось)."""
    try:
        kwargs = {"reply_to_message_id": d.message_id} if d.message_id else {}
        msg = bot.send_dice(d.channel_id, emoji="🎰", **kwargs)
        return int(getattr(getattr(msg, "dice", None), "value", 0) or 0)
    except Exception:
        log.debug("не удалось отправить анимацию розыгрыша #%s", d.id, exc_info=True)
        return 0


def finish_draw(draw_id, reroll=False, exclude_previous=False):
    """Завершает розыгрыш (или переигрывает уже завершённый). Возвращает True/False."""
    if reroll:
        d = db.get_one(models.Draw, id=draw_id, status="finished")
        if not d:
            return False
    else:
        if not db.update(models.Draw, {"status": "finished", "finished_at": utcnow()},
                         id=draw_id, status="active"):
            return False
        d = db.get_one(models.Draw, id=draw_id)

    previous = load_winners(d)
    exclude_ids = (sorted({str(w.get("id")) for w in previous if isinstance(w, dict)})
                   if exclude_previous else [])
    rerolls = (d.rerolls or 0) + (1 if reroll else 0)
    seed = d.seed or fair.new_seed()
    players = db.select_all(models.Player, draw_id=d.id)
    excluded, check_failed = 0, False
    if config.STRICT_SUBS_CHECK and getattr(d, "strict_subs", 1) and players:
        if config.STRICT_SUBS_MAX and len(players) > config.STRICT_SUBS_MAX:
            check_failed = True
        else:
            players, excluded, check_failed = filter_subscribed(d, players)
    entries = entries_for(d.id, d, players=players)
    dice_value = _roll_dice(d) if (getattr(d, "dice_enabled", 0) and entries) else 0
    select_seed = f"{seed}:dice:{dice_value}" if dice_value else seed
    chosen_ids, fallback = fair.select(entries, d.winners_count, select_seed, rerolls, exclude_ids)
    by_id = {str(p.user_id): p for p in players}
    winners = [_winner_entry(by_id.get(uid), uid) for uid in chosen_ids]
    n_players = len(entries)
    audit = {"v": 1, "seed": seed, "select_seed": select_seed, "dice": dice_value,
             "round": rerolls, "count": d.winners_count,
             "exclude": exclude_ids, "players": [[uid, w] for uid, w in entries],
             "winners": chosen_ids, "digest": fair.players_digest(entries)}
    values = {"winners": json.dumps(winners, ensure_ascii=False), "rerolls": rerolls,
              "seed": seed, "seed_hash": d.seed_hash,
              "fair": json.dumps(audit, ensure_ascii=False)}
    if reroll and previous:
        history = load_reroll_log(d)
        history.append({"at": utcnow().isoformat(), "winners": previous})
        values["reroll_log"] = json.dumps(history[-config.MAX_REROLL_LOG:], ensure_ascii=False)
    if not d.finished_at:
        values["finished_at"] = utcnow()
    db.update(models.Draw, values, id=d.id)
    d = db.get_one(models.Draw, id=d.id)
    if not reroll:
        close_post_button(d, n_players)

    posted, last_id, sent = announce(d, winners, reroll, n_players)
    if posted and config.PIN_RESULTS:
        for chat_id, mid in sent:
            if not mid:
                continue
            try:
                bot.pin_chat_message(chat_id, mid, disable_notification=True)
            except Exception:
                log.debug("не удалось закрепить итоги #%s в %s", d.id, chat_id, exc_info=True)
    link = post_link(d)
    t = T(d.owner_id)["post"]

    # отчёт владельцу (режем на части: победителей может быть много)
    report = t["owner_report_reroll" if reroll else "owner_report"].format(
        id=d.id, channel=esc(d.channel_name or ""), n=n_players, rerolls=rerolls,
        winners=winners_text(winners) if winners else t["no_winners"])
    if fallback:
        report += "\n\n" + t["reroll_fallback"]
    if excluded:
        report += "\n\n" + t["excluded_unsubscribed"].format(n=excluded)
    if check_failed:
        report += "\n\n" + t["subs_check_failed"]
    if not posted:
        report += "\n\n" + t["announce_failed"]
    for part in split_text(report):
        try:
            bot.send_message(d.owner_id, part, disable_web_page_preview=True)
        except Exception:
            break

    # личные сообщения победителям — в фоне, чтобы не держать поток обработчика
    run_in_background(_notify_winners, d.id, winners, link)
    _synced.discard(d.id)
    _last_edit.pop(d.id, None)
    return True


def _notify_winners(draw_id, winners, link):
    """Личное сообщение победителям (получат только те, кто запускал бота)."""
    d = db.get_one(models.Draw, id=draw_id)
    if not d:
        return
    for w in winners:
        try:
            wt = T(w["id"])["post"]
            text = wt["winner_dm"].format(channel=esc(d.channel_name or ""))
            if link:
                text += f"\n{link}"
            bot.send_message(w["id"], text, disable_web_page_preview=True)
        except Exception:
            log.debug("не удалось написать победителю %s", w.get("id"), exc_info=True)
        time.sleep(0.05)


def cancel_draw(draw_id):
    """Отменяет запланированный или активный розыгрыш."""
    d = db.get_one(models.Draw, id=draw_id)
    if not d or d.status not in ("scheduled", "active"):
        return False
    old = d.status
    if not db.update(models.Draw, {"status": "cancelled"}, id=draw_id, status=old):
        return False
    t = TD(d)["post"]
    if old == "active":
        n = db.count(models.Player, draw_id=d.id)
        rows = [[(t["cancelled_button"].format(n=n), "done")]]
        for post in draw_posts(d, sent_only=True):
            try:
                bot.edit_message_reply_markup(post.channel_id, post.message_id, reply_markup=ikb(rows))
            except Exception:
                pass
            try:
                bot.send_message(post.channel_id, t["cancelled_announce"],
                                 reply_to_message_id=post.message_id)
            except Exception:
                pass
    _synced.discard(d.id)
    _last_edit.pop(d.id, None)
    return True


def register_referral(invited_id, inviter_id):
    """Запоминает, кто пригласил пользователя, и уведомляет пригласившего."""
    try:
        inviter_id = str(int(inviter_id))
    except (TypeError, ValueError):
        return
    invited_id = str(invited_id)
    if inviter_id == invited_id or not db.get_one(models.User, user_id=inviter_id):
        return
    invited = db.get_one(models.User, user_id=invited_id)
    if not invited or invited.referred_by:
        return
    db.update(models.User, {"referred_by": inviter_id}, user_id=invited_id)
    if _ref_cache is not None:
        _ref_cache[inviter_id] = _ref_cache.get(inviter_id, 0) + 1
    total = referral_count(inviter_id)
    try:
        bot.send_message(inviter_id, T(inviter_id)["menu"]["invited_notice"].format(invited=total),
                         disable_web_page_preview=True)
    except Exception:
        pass


def referral_count(user_id):
    return db.count(models.User, referred_by=str(user_id))


def register_draw_referral(invited_id, payload):
    """Запоминает реферала конкурса из /start dref_<draw_id>_<inviter_id>.

    Засчитывается только когда приглашённый реально вступит в розыгрыш.
    """
    try:
        draw_part, inviter_part = str(payload).split("_", 1)
        draw_id, inviter_id = int(draw_part), str(int(inviter_part))
    except (TypeError, ValueError, AttributeError):
        return False
    invited_id = str(invited_id)
    if inviter_id == invited_id:
        return False
    d = db.get_one(models.Draw, id=draw_id)
    if not d or not getattr(d, "refs_enabled", 0):
        return False
    if not db.get_one(models.Player, draw_id=draw_id, user_id=inviter_id):
        return False
    if db.get_one(models.Player, draw_id=draw_id, user_id=invited_id):
        return False
    if db.get_one(models.DrawRef, draw_id=draw_id, invited_id=invited_id):
        return False
    if not db.get_one(models.User, user_id=invited_id):
        return False
    db.update(models.User, {"pending_ref": json.dumps(
        {"draw_id": draw_id, "inviter_id": inviter_id})}, user_id=invited_id)
    return True


def _consume_draw_ref(d, user_id):
    """При входе в розыгрыш засчитывает отложенный реферал. Возвращает inviter_id."""
    user = db.get_one(models.User, user_id=str(user_id))
    raw = getattr(user, "pending_ref", "") if user else ""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        draw_id, inviter_id = int(data.get("draw_id")), str(data.get("inviter_id") or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        db.update(models.User, {"pending_ref": ""}, user_id=str(user_id))
        return None
    if draw_id != d.id or not getattr(d, "refs_enabled", 0):
        return None
    db.update(models.User, {"pending_ref": ""}, user_id=str(user_id))
    if not inviter_id or inviter_id == str(user_id):
        return None
    if not db.get_one(models.Player, draw_id=d.id, user_id=inviter_id):
        return None
    if db.get_one(models.DrawRef, draw_id=d.id, invited_id=str(user_id)):
        return None
    try:
        db.new(models.DrawRef, draw_id=d.id, inviter_id=inviter_id, invited_id=str(user_id))
    except IntegrityError:
        return None
    try:
        n = draw_ref_counts(d.id).get(inviter_id, 0)
        bot.send_message(inviter_id, T(inviter_id)["post"]["ref_credited"].format(id=d.id, n=n),
                         disable_web_page_preview=True)
    except Exception:
        log.debug("не удалось уведомить реферера %s", inviter_id, exc_info=True)
    return inviter_id


# ======================= АКТИВНОСТЬ ДЛЯ АНАЛИТИКИ =======================
_activity_lock = threading.Lock()


def track_activity(kind="event"):
    """Считает события по часам (UTC): event / start / join."""
    field = {"start": "starts", "join": "joins"}.get(kind, "events")
    hour = utcnow().strftime("%Y-%m-%dT%H")
    with _activity_lock:
        row = db.get_one(models.Activity, hour=hour)
        if row:
            db.update(models.Activity, {field: (getattr(row, field, 0) or 0) + 1}, hour=hour)
            return
        try:
            db.new(models.Activity, hour=hour, **{field: 1})
        except IntegrityError:
            row = db.get_one(models.Activity, hour=hour)
            if row:
                db.update(models.Activity, {field: (getattr(row, field, 0) or 0) + 1}, hour=hour)


def _hour_of_day(value):
    if not value:
        return None
    if isinstance(value, str):
        try:
            return int(value[-2:])
        except ValueError:
            return None
    return getattr(value, "hour", None)


def _peak_hours(counter, limit=3):
    return sorted(((h, n) for h, n in counter.items() if n), key=lambda x: (-x[1], x[0]))[:limit]


def global_analytics():
    """Сводка по всему боту. Доступна только владельцу бота."""
    draws = db.select_all(models.Draw)
    acts = db.select_all(models.Activity, order_by=models.Activity.hour)
    by_hour = {}
    today = utcnow().strftime("%Y-%m-%d")
    today_events = 0
    for a in acts:
        h = _hour_of_day(a.hour)
        if h is not None:
            by_hour[h] = by_hour.get(h, 0) + (a.events or 0) + (a.joins or 0) + (a.starts or 0)
        if str(a.hour).startswith(today):
            today_events += (a.events or 0) + (a.joins or 0) + (a.starts or 0)
    return {
        "users": db.count(models.User),
        "draws": len(draws),
        "active_draws": sum(1 for d in draws if d.status == "active"),
        "players": db.count(models.Player),
        "events": sum((a.events or 0) + (a.joins or 0) + (a.starts or 0) for a in acts),
        "today_events": today_events,
        "peak": _peak_hours(by_hour),
    }


def channel_admin_ids(user_id):
    """Каналы, где пользователь админ, а бот может публиковать."""
    try:
        return {c.chat_id for c, is_admin in available_channels(user_id, need_post=False)
                if is_admin}
    except Exception:
        log.debug("не удалось получить каналы пользователя %s", user_id, exc_info=True)
        return set()


def owner_analytics(owner_id, channel_ids=None):
    """Статистика по своим розыгрышам и каналам, где пользователь админ."""
    draws = list(db.select_all(models.Draw, owner_id=str(owner_id)))
    if channel_ids:
        ids = {str(c) for c in channel_ids}
        for d in db.select_all(models.Draw):
            if d.owner_id == str(owner_id):
                continue
            if str(d.channel_id) in ids or any(
                    str(p.channel_id) in ids for p in draw_posts(d)):
                draws.append(d)
    draws.sort(key=lambda d: d.id, reverse=True)
    channels = {}
    peak = {}
    participants = 0
    last_join = None
    for d in draws:
        posts = {str(p.channel_id): p.channel_name for p in draw_posts(d)}
        if not posts:
            posts = {str(d.channel_id): d.channel_name}
        players = db.select_all(models.Player, draw_id=d.id)
        participants += len(players)
        for p in players:
            source = str(p.source_chat or d.channel_id)
            name = posts.get(source) or d.channel_name or source
            item = channels.setdefault(source, {"channel_id": source, "name": name,
                                                "participants": 0, "draws": set(),
                                                "active_draws": set()})
            item["participants"] += 1
            item["draws"].add(d.id)
            if d.status == "active":
                item["active_draws"].add(d.id)
            h = _hour_of_day(p.joined_at)
            if h is not None:
                peak[h] = peak.get(h, 0) + 1
            if p.joined_at and (last_join is None or p.joined_at > last_join):
                last_join = p.joined_at
        # даже каналы без участников показываем в списке
        for cid, name in posts.items():
            channels.setdefault(cid, {"channel_id": cid, "name": name,
                                      "participants": 0, "draws": set(),
                                      "active_draws": set()})
    items = []
    for item in channels.values():
        item = dict(item)
        item["draws"] = len(item["draws"])
        item["active"] = len(item.pop("active_draws", ()))
        items.append(item)
    items.sort(key=lambda x: (-x["participants"], x["name"]))
    return {
        "draws": len(draws),
        "active": sum(1 for d in draws if d.status == "active"),
        "participants": participants,
        "channels": items,
        "peak": _peak_hours(peak, limit=1),
        "last_join": last_join,
    }


def referral_leaderboard(d, limit=None):
    """[{'id','refs','player'}] — только участники этого розыгрыша."""
    counts = draw_ref_counts(d.id)
    players = {str(p.user_id): p for p in db.select_all(models.Player, draw_id=d.id)}
    rows = [{"id": uid, "refs": n, "player": players[uid]}
            for uid, n in counts.items() if uid in players]
    rows.sort(key=lambda r: (-r["refs"], r["id"]))
    return rows[:limit] if limit else rows


def _ref_person(w):
    username = str(w.get("username") or "").lstrip("@")
    name = esc(str(w.get("name") or ""))
    if username:
        return f'<a href="https://t.me/{esc(username)}">@{esc(username)}</a>'
    return f'<a href="tg://user?id={esc(str(w["id"]))}">{name or esc(str(w["id"]))}</a>'


def _ref_lines(d, rows, t, limit=10):
    medals = ("🥇", "🥈", "🥉")
    lines = []
    for i, row in enumerate(rows[:limit], 1):
        p = row["player"]
        tickets = tickets_for(d, p, row["refs"], p.boost_count)
        medal = medals[i - 1] if i <= len(medals) else f"{i}."
        lines.append(t["ref_top_line"].format(
            place=medal, person=_ref_person({"id": p.user_id, "name": p.name,
                                              "username": p.username}),
            refs=row["refs"], tickets=tickets))
    return lines


def referral_leaderboard_text(uid, d, is_owner=False):
    t = T(uid)["post"]
    rows = referral_leaderboard(d, None)
    total = sum(r["refs"] for r in rows)
    lines = [t["ref_top_title"].format(id=d.id)]
    if rows:
        lines += _ref_lines(d, rows, t)
    else:
        lines.append(t["ref_top_empty"])
    uid = str(uid)
    my_rank = next((i for i, r in enumerate(rows, 1) if r["id"] == uid), 0)
    my_refs = draw_ref_counts(d.id).get(uid, 0)
    if my_rank:
        lines.append(t["ref_top_you"].format(place=my_rank, refs=my_refs))
    elif db.get_one(models.Player, draw_id=d.id, user_id=uid):
        lines.append(t["ref_top_you_zero"])
    if is_owner:
        lines.append(t["ref_top_owner"].format(inviters=len(rows), refs=total))
    return "\n".join(lines)


def referral_leaderboard_channel_text(d):
    t = TD(d)["post"]
    rows = referral_leaderboard(d, 10)
    lines = [t["ref_top_title"].format(id=d.id)]
    lines += _ref_lines(d, rows, t) if rows else [t["ref_top_empty"]]
    return "\n".join(lines)


def post_referral_leaderboard(d):
    """Публикует лидерборд рефералов во все каналы публикации розыгрыша."""
    text = referral_leaderboard_channel_text(d)
    sent = 0
    for post in draw_posts(d, sent_only=True) or draw_posts(d):
        try:
            kw = {"disable_web_page_preview": True}
            if post.message_id:
                kw["reply_to_message_id"] = post.message_id
            bot.send_message(post.channel_id, text, **kw)
            sent += 1
        except Exception:
            log.debug("не удалось опубликовать лидерборд #%s в %s", d.id, post.channel_id, exc_info=True)
    return sent


def players_csv(draw_id):
    players = db.select_all(models.Player, order_by=models.Player.id, draw_id=draw_id)
    winner_ids = {str(w.get("id")) for w in load_winners(db.get_one(models.Draw, id=draw_id) or models.Draw())}
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["n", "user_id", "username", "name", "is_winner", "joined_utc"])
    for i, p in enumerate(players, 1):
        w.writerow([i, p.user_id, p.username or "", p.name or "",
                    "yes" if str(p.user_id) in winner_ids else "",
                    p.joined_at.strftime("%Y-%m-%d %H:%M:%S") if p.joined_at else ""])
    data = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    data.name = f"participants_{draw_id}.csv"
    return data, len(players)


def delete_draw(draw_id):
    db.delete(models.Player, draw_id=draw_id)
    db.delete(models.DrawChannel, draw_id=draw_id)
    db.delete(models.DrawPost, draw_id=draw_id)
    db.delete(models.DrawRef, draw_id=draw_id)
    db.delete(models.Draw, id=draw_id)
    _last_edit.pop(draw_id, None)
    _synced.discard(draw_id)


CLONE_FIELDS = ("channel_id", "channel_name", "channel_username", "text", "file_type",
                "file_id", "winners_count", "max_players", "button_text", "language",
                "finish_mode", "refs_enabled", "boost_enabled", "boost_tickets",
                "entry_mode", "strict_subs", "dice_enabled")


def clone_draw(draw_id, owner_id):
    """Копирует розыгрыш в новый черновик, сохраняя настройки и доп. подписки."""
    d = db.get_one(models.Draw, id=draw_id, owner_id=str(owner_id))
    if not d:
        return None
    values = {field: getattr(d, field) for field in CLONE_FIELDS}
    clone = db.new(models.Draw, owner_id=str(owner_id), status="draft", **values)
    for sub in db.select_all(models.DrawChannel, order_by=models.DrawChannel.id, draw_id=d.id):
        db.new(models.DrawChannel, draw_id=clone.id, channel_id=sub.channel_id,
               title=sub.title, link=sub.link)
    for post in draw_posts(d):
        if str(post.channel_id) == str(clone.channel_id):
            continue
        db.new(models.DrawPost, draw_id=clone.id, channel_id=post.channel_id,
               channel_name=post.channel_name, channel_username=post.channel_username)
    return clone


# ======================= ВОРКЕР =======================
def refresh_counter(d):
    posts = draw_posts(d, sent_only=True)
    if not posts:
        return
    n = db.count(models.Player, draw_id=d.id)
    first = d.id not in _synced
    if not first and time.time() - _last_edit.get(d.id, 0) < config.COUNTER_EDIT_INTERVAL:
        return
    if not first and n == d.shown_count:
        return
    for post in posts:
        try:
            bot.edit_message_reply_markup(post.channel_id, post.message_id,
                                          reply_markup=keyboard.join_kb(d, n))
        except ApiTelegramException as e:
            if e.error_code == 429:
                retry = ((getattr(e, "result_json", None) or {}).get("parameters") or {}).get("retry_after", 5)
                _last_edit[d.id] = time.time() + retry
                return
        except Exception:
            pass
        else:
            db.update(models.DrawPost, {"shown_count": n}, id=post.id)
    _synced.add(d.id)
    db.update(models.Draw, {"shown_count": n}, id=d.id)
    _last_edit[d.id] = time.time()


def _try_extend(d, players):
    """Продлевает розыгрыш, если к концу не набралось минимума участников."""
    if not config.AUTO_EXTEND_MIN or not config.AUTO_EXTEND_HOURS:
        return False
    if players >= config.AUTO_EXTEND_MIN or not d.end_at:
        return False
    if (d.extended or 0) >= config.AUTO_EXTEND_MAX:
        return False
    end_at = d.end_at + timedelta(hours=config.AUTO_EXTEND_HOURS)
    db.update(models.Draw, {"end_at": end_at, "extended": (d.extended or 0) + 1}, id=d.id)
    t = T(d.owner_id)["post"]
    tz = user_tz(d.owner_id)
    try:
        bot.send_message(d.owner_id, t["extended_owner"].format(
            id=d.id, n=players, need=config.AUTO_EXTEND_MIN,
            end=fmt_dt(end_at, tz), tz=tz_name(tz, d.owner_id)), disable_web_page_preview=True)
    except Exception:
        log.debug("не удалось сообщить о продлении #%s", d.id, exc_info=True)
    return True


def tick():
    now = utcnow()
    captcha.sweep()
    for d in db.select_all(models.Draw, status="scheduled"):
        if d.start_at is None or d.start_at <= now:
            _safe(publish_draw, d.id)
    for d in db.select_all(models.Draw, status="active"):
        mode = finish_mode(d)
        players = db.count(models.Player, draw_id=d.id)
        reached = mode in ("count", "both") and d.max_players and players >= d.max_players
        timed = mode in ("time", "both") and d.end_at and d.end_at <= now
        if reached:
            _safe(finish_draw, d.id)
        elif timed and _try_extend(d, players):
            _safe(refresh_counter, d)
        elif timed:
            _safe(finish_draw, d.id)
        else:
            _safe(refresh_counter, d)
            _safe(remind_owner, d)


def remind_owner(d):
    """Напоминание владельцу за 24 часа и за час до конца розыгрыша."""
    if not config.REMINDERS_ENABLED or not d.end_at:
        return
    left = (d.end_at - utcnow()).total_seconds()
    if left <= 0:
        return
    if left <= 3600:
        flag, key = "reminded_1h", "reminder_1h"
    elif left <= 86400:
        flag, key = "reminded_24h", "reminder_24h"
    else:
        return
    if getattr(d, flag):
        return
    db.update(models.Draw, {flag: 1}, id=d.id)
    t = T(d.owner_id)["post"]
    tz = user_tz(d.owner_id)
    text = t[key].format(id=d.id, channel=esc(d.channel_name or ""),
                         players=db.count(models.Player, draw_id=d.id),
                         end=fmt_dt(d.end_at, tz), tz=tz_name(tz, d.owner_id))
    try:
        bot.send_message(d.owner_id, text, disable_web_page_preview=True)
    except Exception:
        log.debug("не удалось отправить напоминание по #%s", d.id, exc_info=True)


def _safe(fn, *args):
    try:
        return fn(*args)
    except Exception:
        log.exception("ошибка в %s", getattr(fn, "__name__", fn))


def worker_loop():
    while not _stop.is_set():
        _safe(tick)
        _stop.wait(config.WORKER_TICK)


def start_worker():
    global _bg_thread, _worker_thread
    if _worker_thread is None or not _worker_thread.is_alive():
        _stop.clear()
        _worker_thread = threading.Thread(target=worker_loop, daemon=True, name="draw-worker")
        _worker_thread.start()
    if _bg_thread is None or not _bg_thread.is_alive():
        _bg_thread = threading.Thread(target=_bg_loop, daemon=True, name="draw-bg")
        _bg_thread.start()


def stop_worker():
    _stop.set()
    if _bg_thread is not None and _bg_thread.is_alive():
        _tasks.put(None)


def delete_user_data(user_id):
    """Удаляет данные пользователя по его запросу (/mydata)."""
    uid = str(user_id)
    removed = db.delete(models.Player, user_id=uid)
    db.delete(models.DrawRef, inviter_id=uid)
    db.delete(models.DrawRef, invited_id=uid)
    db.delete(models.UserState, user_id=uid)
    for user in db.select_all(models.User, referred_by=uid):
        db.update(models.User, {"referred_by": ""}, user_id=user.user_id)
    db.delete(models.User, user_id=uid)
    captcha.forget(uid)
    invalidate_ref_counts()
    return removed
