from types import SimpleNamespace

import config
import main
import middleware
import models


def _chat(chat_id="-100777", title="Chan", username="chan"):
    return SimpleNamespace(id=int(chat_id), title=title, username=username, type="channel")


def _member(status="administrator", can_post=True, is_bot=False):
    return SimpleNamespace(status=status, can_post_messages=can_post, is_bot=is_bot)


def _chat_row(db, chat_id="-100777", added_by="555", can_post=1, type="channel"):
    return db.new(models.BotChat, chat_id=chat_id, title=f"Chat {chat_id}", type=type,
                  can_post=can_post, added_by=added_by)


def _bot_member(can_post=True):
    def get_chat_member(chat_id, user_id):
        if str(user_id) == "42":
            return SimpleNamespace(status="administrator", can_post_messages=can_post)
        return SimpleNamespace(status="creator", can_post_messages=True)

    return get_chat_member


# ======================= АВТООБНАРУЖЕНИЕ =======================
def test_my_chat_member_registers_channel(db, bot, make_user):
    update = SimpleNamespace(chat=_chat(), from_user=make_user(555),
                             new_chat_member=_member())
    main.on_my_chat_member(update)

    rows = db.select_all(models.BotChat)
    assert len(rows) == 1
    assert rows[0].chat_id == "-100777"
    assert rows[0].added_by == "555"
    assert rows[0].can_post == 1


def test_my_chat_member_marks_group_postable(db, bot, make_user):
    chat = SimpleNamespace(id=-2002, title="Group", username="", type="supergroup")
    update = SimpleNamespace(chat=chat, from_user=make_user(555),
                             new_chat_member=_member(can_post=False))
    main.on_my_chat_member(update)

    row = db.get_one(models.BotChat, chat_id="-2002")
    assert row.can_post == 1


def test_my_chat_member_does_not_repeat_add_notification(db, bot, make_user):
    _chat_row(db)
    update = SimpleNamespace(chat=_chat(), from_user=make_user(555),
                             old_chat_member=_member(status="administrator"),
                             new_chat_member=_member())
    before = len(bot.sent)

    main.on_my_chat_member(update)

    assert len(bot.sent) == before


def test_manual_add_works_when_autodetect_disabled(db, bot, monkeypatch):
    monkeypatch.setattr(config, "AUTO_DETECT_CHANNELS", False)
    middleware.remember_chat(_chat(), 555, can_post=True)

    row = db.get_one(models.BotChat, chat_id="-100777")
    assert row is not None and row.added_by == "555"


def test_autodetect_disabled_ignores_membership_update(db, bot, make_user, monkeypatch):
    monkeypatch.setattr(config, "AUTO_DETECT_CHANNELS", False)
    update = SimpleNamespace(chat=_chat(), from_user=make_user(555),
                             new_chat_member=_member())
    main.on_my_chat_member(update)

    assert db.count(models.BotChat) == 0


def test_my_chat_member_removes_kicked_channel(db, bot, make_user):
    _chat_row(db)
    update = SimpleNamespace(chat=_chat(), from_user=make_user(555),
                             new_chat_member=_member(status="kicked"))
    main.on_my_chat_member(update)
    assert db.count(models.BotChat) == 0


# ======================= СПИСОК КАНАЛОВ =======================
def test_available_channels_includes_coadmin_channel(db, bot, monkeypatch):
    _chat_row(db, added_by="999")
    monkeypatch.setattr(bot, "get_chat_member", _bot_member())

    result = middleware.available_channels(555)

    assert [c.chat_id for c, _ in result] == ["-100777"]
    assert result[0][1] is True


def test_available_channels_refreshes_group_post_capability(db, bot, monkeypatch):
    _chat_row(db, chat_id="-2002", type="supergroup", can_post=0)
    monkeypatch.setattr(bot, "get_chat_member", _bot_member(can_post=False))

    middleware.available_channels(555)

    assert db.get_one(models.BotChat, chat_id="-2002").can_post == 1


def test_available_channels_falls_back_when_telegram_is_down(db, bot, monkeypatch):
    _chat_row(db, added_by="555", can_post=1)

    def get_chat_member(chat_id, user_id):
        raise RuntimeError("api down")

    monkeypatch.setattr(bot, "get_chat_member", get_chat_member)

    result = middleware.available_channels(555)
    assert [c.chat_id for c, _ in result] == ["-100777"]


def test_invalidate_chat_cache_refreshes_channel_list(db, bot, monkeypatch):
    _chat_row(db, chat_id="-100777")
    monkeypatch.setattr(bot, "get_chat_member", _bot_member())

    assert len(middleware.available_channels(555)) == 1
    _chat_row(db, chat_id="-100888")
    assert len(middleware.available_channels(555)) == 1

    middleware.invalidate_chat_cache()
    assert len(middleware.available_channels(555)) == 2


def test_channel_post_throttles_unchanged_updates(db, bot):
    middleware.remember_chat(_chat(title="Old"), 555, can_post=True)
    seen = db.get_one(models.BotChat, chat_id="-100777").seen_at

    middleware.remember_chat(_chat(title="New"), None, can_post=True)
    row = db.get_one(models.BotChat, chat_id="-100777")
    assert row.title == "Old" and row.seen_at == seen

    middleware.remember_chat(_chat(title="New"), None, can_post=False)
    assert db.get_one(models.BotChat, chat_id="-100777").can_post == 0


def test_available_channels_hides_foreign_channel(db, bot, monkeypatch):
    _chat_row(db, added_by="999")
    monkeypatch.setattr(bot, "get_chat_member", lambda chat_id, user_id: SimpleNamespace(
        status="administrator" if str(user_id) == "42" else "member",
        can_post_messages=True))

    assert middleware.available_channels(555) == []


def test_sub_channels_do_not_need_post_rights(db, bot, monkeypatch):
    _chat_row(db, chat_id="-100888", can_post=0)
    monkeypatch.setattr(bot, "get_chat_member", _bot_member(can_post=False))

    assert [c.chat_id for c, _ in middleware.available_channels(555, need_post=False)] == [
        "-100888"]


def test_show_channels_lists_admin_channel_without_post_rights(db, bot, monkeypatch):
    _chat_row(db, chat_id="-100888", can_post=0)
    monkeypatch.setattr(bot, "get_chat_member", _bot_member(can_post=False))

    main.show_channels(555)

    labels = [b.text for row in bot.sent[-1][2]["reply_markup"].keyboard for b in row]
    assert any("Chat -100888" in label for label in labels)


def test_check_chat_access_reports_missing_bot_admin_first(db, bot, monkeypatch):
    def get_chat_member(chat_id, user_id):
        if str(user_id) == "42":
            raise RuntimeError("bot is not a member")
        return SimpleNamespace(status="creator", can_post_messages=True)

    monkeypatch.setattr(bot, "get_chat_member", get_chat_member)

    _, err = middleware._check_chat_access(_chat(), 555)
    assert err == "bot_not_admin"


def test_locked_no_post_channel_hidden_for_create_but_visible_for_subs(db, bot, monkeypatch):
    _chat_row(db, chat_id="-100888", can_post=0)

    def get_chat_member(chat_id, user_id):
        if str(user_id) == "42":
            return SimpleNamespace(status="administrator", can_post_messages=False)
        return SimpleNamespace(status="member", can_post_messages=False)

    monkeypatch.setattr(bot, "get_chat_member", get_chat_member)

    assert middleware.available_channels(555, need_post=True) == []
    assert [c.chat_id for c, _ in middleware.available_channels(555, need_post=False)] == [
        "-100888"]


# ======================= ОБЯЗАТЕЛЬНЫЕ ПОДПИСКИ =======================
def test_sub_channel_does_not_require_user_admin(db, bot, monkeypatch):
    _chat_row(db, added_by="999")

    def get_chat_member(chat_id, user_id):
        if str(user_id) == "42":
            return SimpleNamespace(status="administrator", can_post_messages=True)
        return SimpleNamespace(status="member", can_post_messages=False)

    monkeypatch.setattr(bot, "get_chat_member", get_chat_member)

    chat, err = middleware.verify_channel_for_user(555, "-100777", need_post=False)
    assert err is None and chat.id == -100777
    _, err = middleware.verify_channel_for_user(555, "-100777", need_post=True)
    assert err == "not_admin"


def test_available_channels_lists_foreign_channel_for_subscriptions(db, bot, monkeypatch):
    _chat_row(db, added_by="999")
    monkeypatch.setattr(bot, "get_chat_member", lambda chat_id, user_id: SimpleNamespace(
        status="administrator" if str(user_id) == "42" else "member",
        can_post_messages=True))

    assert middleware.available_channels(555, need_post=True) == []
    result = middleware.available_channels(555, need_post=False)
    assert [c.chat_id for c, _ in result] == ["-100777"]
    assert result[0][1] is False


def test_sub_picker_allows_foreign_channel(db, bot, monkeypatch):
    draw = db.new(models.Draw, owner_id="555", channel_id="-1001", channel_name="Main",
                  text="Prize", status="draft", winners_count=1)
    _chat_row(db, chat_id="-100888", added_by="999", can_post=0)
    monkeypatch.setattr(bot, "get_chat_member", lambda chat_id, user_id: SimpleNamespace(
        status="administrator" if str(user_id) == "42" else "member",
        can_post_messages=False))

    main.show_sub_channels(555, draw.id)

    buttons = [b for row in bot.sent[-1][2]["reply_markup"].keyboard for b in row]
    target = [b for b in buttons if "Chat -100888" in b.text]
    assert target and target[0].callback_data == f"sub:{draw.id}:-100888"


def test_manual_sub_add_does_not_require_user_admin(db, bot, fsm, make_message, monkeypatch):
    draw = db.new(models.Draw, owner_id="555", channel_id="-1001", channel_name="Main",
                  text="Prize", status="draft", winners_count=1)
    _chat_row(db, added_by="999")
    bot.chats["@chan"] = _chat(chat_id="-100777", title="Chan", username="chan")
    monkeypatch.setattr(bot, "get_chat_member", lambda chat_id, user_id: SimpleNamespace(
        status="administrator" if str(user_id) == "42" else "member",
        can_post_messages=True))
    fsm.set_state(555, "s_add", draw_id=draw.id)

    main.h_sub_add(make_message(text="@chan", uid=555), main.T(555),
                   {"draw_id": draw.id}, "s_add")

    subs = db.select_all(models.DrawChannel, draw_id=draw.id)
    assert [s.channel_id for s in subs] == ["-100777"]


def test_show_sub_channels_lists_channel_without_post_rights(db, bot, monkeypatch):
    draw = db.new(models.Draw, owner_id="555", channel_id="-1001", channel_name="Main",
                  text="Prize", status="draft", winners_count=1)
    _chat_row(db, chat_id="-100888", can_post=0)
    monkeypatch.setattr(bot, "get_chat_member", _bot_member(can_post=False))

    main.show_sub_channels(555, draw.id)

    labels = [b.text for row in bot.sent[-1][2]["reply_markup"].keyboard for b in row]
    assert any("Chat -100888" in label for label in labels)


# ======================= ОЖИДАЮЩИЕ ОБНОВЛЕНИЯ =======================
def test_drain_pending_processes_chat_updates_only(bot, monkeypatch):
    chat_update = SimpleNamespace(update_id=1, my_chat_member=object(),
                                  callback_query=object(), message=None)
    post_update = SimpleNamespace(update_id=2, channel_post=object())
    callback_only = SimpleNamespace(update_id=3, callback_query=object())

    offsets = []

    def get_updates(offset=None, **kwargs):
        offsets.append(offset)
        return [chat_update, post_update, callback_only] if offset is None else []

    processed = []
    monkeypatch.setattr(bot, "get_updates", get_updates)
    monkeypatch.setattr(bot, "process_new_updates",
                        lambda updates: processed.extend(updates))

    main._drain_pending_chat_updates(["my_chat_member", "channel_post"])

    assert [u.update_id for u in processed] == [1, 2]
    assert offsets == [None, 4]


# ======================= КОМАНДЫ =======================
def test_verify_command_is_not_advertised(bot):
    main._setup_commands()
    names = [command.command for command in bot.commands]
    assert "verify" not in names
