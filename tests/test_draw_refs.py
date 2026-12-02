"""Рефералы внутри конкретного розыгрыша и лидерборд."""

import json

import main
import middleware
import models
from models import utcnow


def _draw(db, **kwargs):
    defaults = dict(owner_id="555", channel_id="-1001", channel_name="Ch",
                    channel_username="ch", text="Prize", file_type="text",
                    status="active", winners_count=1, max_players=0,
                    end_at=utcnow() + __import__("datetime").timedelta(days=1),
                    language="RU", refs_enabled=1)
    defaults.update(kwargs)
    return db.new(models.Draw, **defaults)


def _user(db, uid):
    return db.new(models.User, user_id=str(uid), user_name=f"u{uid}",
                  username=f"u{uid}", language="RU")


def _player(db, draw, uid):
    return db.new(models.Player, draw_id=draw.id, user_id=str(uid), name=f"u{uid}",
                  username=f"u{uid}")


def _ref(db, draw, inviter, invited):
    return db.new(models.DrawRef, draw_id=draw.id, inviter_id=str(inviter),
                  invited_id=str(invited))


def test_contest_ref_is_credited_only_after_join(db, bot, make_user):
    draw = _draw(db)
    _player(db, draw, 1)
    _user(db, 2)

    assert middleware.register_draw_referral("2", f"{draw.id}_1") is True
    assert middleware.draw_ref_counts(draw.id) == {}

    text, _alert = middleware.join_draw_by_id(make_user(2), draw.id, notify=False)

    assert text == middleware.T("2")["post"]["joined"]
    assert middleware.draw_ref_counts(draw.id) == {"1": 1}
    assert middleware.ref_counts() == {}          # глобальный реф не создаётся
    assert db.get_one(models.User, user_id="2").pending_ref == ""
    assert any(str(chat) == "1" for chat, _text, _kw in bot.sent)


def test_contest_ref_rejects_self_non_participant_and_disabled(db, bot):
    draw = _draw(db)
    _player(db, draw, 1)
    _user(db, 2)

    assert middleware.register_draw_referral("1", f"{draw.id}_1") is False      # сам себя
    assert middleware.register_draw_referral("2", f"{draw.id}_999") is False    # не участник
    assert middleware.register_draw_referral("2", "bad_payload") is False

    off = _draw(db, refs_enabled=0)
    _player(db, off, 1)
    assert middleware.register_draw_referral("2", f"{off.id}_1") is False


def test_ref_ticket_bonus_is_per_draw(db, bot, make_user):
    first = _draw(db)
    second = _draw(db, channel_id="-1002", channel_name="Ch2")
    for d in (first, second):
        _player(db, d, 1)
    _user(db, 10)
    _ref(db, first, 1, 10)

    p1 = db.get_one(models.Player, draw_id=first.id, user_id="1")
    assert middleware.tickets_for(first, p1, 1) == 2
    assert middleware.tickets_for(second, p1, 0) == 1
    assert "Рефералы: 1" in middleware.ticket_text(first, "1")
    assert "Рефералы: 0" in middleware.ticket_text(second, "1")


def test_leaderboard_sorted_and_shows_own_place(db, bot):
    draw = _draw(db)
    for uid in (1, 2, 10, 11, 12):
        _player(db, draw, uid)
    _ref(db, draw, 1, 10)
    _ref(db, draw, 1, 11)
    _ref(db, draw, 2, 12)

    rows = middleware.referral_leaderboard(draw)
    assert [(r["id"], r["refs"]) for r in rows] == [("1", 2), ("2", 1)]

    text = middleware.referral_leaderboard_text("1", draw)
    assert "🥇" in text and "Ваше место: 1" in text and "2 пригл." in text

    owner_text = middleware.referral_leaderboard_text("555", draw, is_owner=True)
    assert "Рефереров: 2" in owner_text and "приглашений: 3" in owner_text


def test_rtop_callback_shows_leaderboard_and_owner_post_button(db, bot, make_call):
    draw = _draw(db)
    for uid in (1, 2, 10):
        _player(db, draw, uid)
    _ref(db, draw, 1, 10)

    main.route_callback(make_call(f"rtop:{draw.id}", uid=1))
    text = bot.sent[-1][1]
    assert "Топ рефереров" in text and "@u1" in text
    assert bot.sent[-1][2].get("reply_markup") is None

    main.route_callback(make_call(f"rtop:{draw.id}", uid=555))
    markup = bot.sent[-1][2].get("reply_markup")
    assert markup is not None
    assert markup.keyboard[0][0].callback_data == f"rtpost:{draw.id}"


def test_rtpost_publishes_to_channel(db, bot, make_call):
    draw = _draw(db)
    _player(db, draw, 1)
    _user(db, 10)
    _player(db, draw, 10)
    _ref(db, draw, 1, 10)

    main.route_callback(make_call(f"rtpost:{draw.id}", uid=555))

    published = [(chat, text) for chat, text, _kw in bot.sent if str(chat) == "-1001"]
    assert published and "Топ рефереров" in published[-1][1]


def test_delete_user_data_removes_draw_refs(db, bot):
    draw = _draw(db)
    _player(db, draw, 1)
    _user(db, 2)
    _player(db, draw, 2)
    _ref(db, draw, 1, 2)

    middleware.delete_user_data("1")

    assert middleware.draw_ref_counts(draw.id) == {}
    assert db.count(models.DrawRef, invited_id="2") == 0
