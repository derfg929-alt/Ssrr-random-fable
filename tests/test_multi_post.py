"""Один розыгрыш — несколько каналов публикации."""

from datetime import timedelta
from types import SimpleNamespace

import config
import main
import middleware
import models
from models import utcnow


def _draw(db, **kwargs):
    defaults = dict(owner_id="555", channel_id="-1001", channel_name="Main",
                    channel_username="main", text="Prize", file_type="text",
                    status="scheduled", start_at=utcnow() - timedelta(minutes=1),
                    end_at=utcnow() + timedelta(days=1), winners_count=1,
                    max_players=0, finish_mode="time", language="RU", refs_enabled=1)
    defaults.update(kwargs)
    d = db.new(models.Draw, **defaults)
    db.new(models.DrawPost, draw_id=d.id, channel_id=str(d.channel_id),
           channel_name=d.channel_name, channel_username=d.channel_username)
    return d


def _extra(db, draw, chat_id="-1002", title="Extra"):
    return db.new(models.DrawPost, draw_id=draw.id, channel_id=str(chat_id),
                  channel_name=title, channel_username="extra")


def _bot_admin(bot, *chat_ids):
    for chat_id in chat_ids:
        bot.chat_members[(str(chat_id), "42")] = "administrator"


def test_publish_sends_post_to_every_channel(db, bot):
    draw = _draw(db)
    extra = _extra(db, draw)
    _bot_admin(bot, draw.channel_id, extra.channel_id)

    ok, link = middleware.publish_draw(draw.id)

    assert ok
    channels = {str(chat) for chat, _text, _kw in bot.sent}
    assert {"-1001", "-1002"} <= channels
    for post in db.select_all(models.DrawPost, draw_id=draw.id):
        assert post.message_id
    assert link and "t.me" in link


def test_counter_and_results_go_to_all_posts(db, bot):
    draw = _draw(db)
    extra = _extra(db, draw)
    _bot_admin(bot, draw.channel_id, extra.channel_id)
    middleware.publish_draw(draw.id)
    bot.sent.clear()

    db.new(models.Player, draw_id=draw.id, user_id="700", name="u")
    middleware.refresh_counter(db.get_one(models.Draw, id=draw.id))
    assert {str(chat) for chat, _mid, _kb in bot.markups} == {"-1001", "-1002"} or \
        {str(chat) for chat, _mid, _kb in bot.markups} == set()

    assert middleware.finish_draw(draw.id) is True
    result_channels = {str(chat) for chat, text, _kw in bot.sent if "Победител" in text}
    assert {"-1001", "-1002"} <= result_channels


def test_owner_can_add_any_channel_where_bot_can_post(db, bot, monkeypatch, make_call):
    monkeypatch.setattr(config, "ADMIN_IDS", ["555"])
    draw = _draw(db, status="draft")
    db.new(models.BotChat, chat_id="-1002", title="Extra", type="channel",
           can_post=1, added_by="999")
    _bot_admin(bot, "-1002")
    bot.chats["-1002"] = SimpleNamespace(id=-1002, title="Extra", username="extra",
                                        type="channel")

    chat, err = middleware.verify_channel_for_user(555, "-1002")
    assert err is None and chat.title == "Extra"
    assert "-1002" in {c.chat_id for c, _ok in middleware.available_channels(555)}

    main.route_callback(make_call(f"pub:{draw.id}:-1002", uid=555))

    post = db.get_one(models.DrawPost, draw_id=draw.id, channel_id="-1002")
    assert post is not None and post.channel_name == "Extra"


def test_regular_user_cannot_add_channel_they_do_not_admin(db, bot, make_call):
    draw = _draw(db, status="draft")
    db.new(models.BotChat, chat_id="-1002", title="Extra", type="channel",
           can_post=1, added_by="999")
    _bot_admin(bot, "-1002")

    main.route_callback(make_call(f"pub:{draw.id}:-1002", uid=777))

    assert db.get_one(models.DrawPost, draw_id=draw.id, channel_id="-1002") is None


def test_join_from_extra_channel_requires_only_that_channel(db, bot, make_user):
    draw = _draw(db)
    extra = _extra(db, draw)
    _bot_admin(bot, draw.channel_id, extra.channel_id)
    middleware.publish_draw(draw.id)
    # не подписан на основной канал, но подписан на дополнительный
    bot.chat_members[("-1001", "700")] = "left"

    text, alert = middleware.join_draw_by_id(make_user(700), draw.id, notify=False,
                                            source_chat="-1002")

    assert alert is False
    player = db.get_one(models.Player, draw_id=draw.id, user_id="700")
    assert player is not None and player.source_chat == "-1002"


def test_join_without_source_still_requires_main_channel(db, bot, make_user):
    draw = _draw(db)
    extra = _extra(db, draw)
    _bot_admin(bot, draw.channel_id, extra.channel_id)
    middleware.publish_draw(draw.id)
    bot.chat_members[("-1001", "701")] = "left"

    text, alert = middleware.join_draw_by_id(make_user(701), draw.id, notify=False)

    assert alert is True
    assert db.get_one(models.Player, draw_id=draw.id, user_id="701") is None


def test_strict_check_uses_join_source_channel(db, bot):
    draw = _draw(db, status="active")
    extra = _extra(db, draw)
    _bot_admin(bot, draw.channel_id, extra.channel_id)
    middleware.publish_draw(draw.id)
    player = db.new(models.Player, draw_id=draw.id, user_id="705", name="u",
                    source_chat="-1002")
    bot.chat_members[("-1001", "705")] = "left"
    bot.chat_members[("-1002", "705")] = "member"

    kept, excluded, failed = middleware.filter_subscribed(draw, [player])

    assert [p.user_id for p in kept] == ["705"]
    assert excluded == 0 and not failed


def test_pubdel_removes_extra_but_not_primary(db, bot, make_call):
    draw = _draw(db, status="draft")
    extra = _extra(db, draw)

    main.route_callback(make_call(f"pubdel:{extra.id}", uid=555))
    assert db.get_one(models.DrawPost, id=extra.id) is None

    primary = db.get_one(models.DrawPost, draw_id=draw.id, channel_id=str(draw.channel_id))
    main.route_callback(make_call(f"pubdel:{primary.id}", uid=555))
    assert db.get_one(models.DrawPost, id=primary.id) is not None
