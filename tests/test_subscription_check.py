"""Перепроверка подписки перед выбором победителей."""

import json
from datetime import timedelta

from telebot.apihelper import ApiTelegramException

import config
import fair
import main
import middleware
import models
from models import utcnow


def _draw(db, **kwargs):
    defaults = dict(owner_id="555", channel_id="-1001", channel_name="Ch",
                    channel_username="ch", text="Prize", file_type="text",
                    status="active", winners_count=1, max_players=0,
                    end_at=utcnow() + timedelta(hours=1), language="RU")
    defaults.update(kwargs)
    return db.new(models.Draw, **defaults)


def _players(db, draw, *ids):
    return [db.new(models.Player, draw_id=draw.id, user_id=str(i), name=f"u{i}") for i in ids]


def _owner_messages(bot, uid="555"):
    return [text for chat, text, _ in bot.sent if str(chat) == str(uid)]


def test_finish_excludes_unsubscribed_from_main_channel(db, bot):
    draw = _draw(db)
    _players(db, draw, 1, 2)
    bot.chat_members[("-1001", "1")] = "left"

    assert middleware.finish_draw(draw.id) is True

    stored = db.get_one(models.Draw, id=draw.id)
    assert [w["id"] for w in json.loads(stored.winners)] == ["2"]
    audit = json.loads(stored.fair)
    assert audit["players"] == [["2", 1]]
    assert audit["digest"] == fair.players_digest([tuple(e) for e in audit["players"]])
    assert "Исключено отписавшихся: 1" in "\n".join(_owner_messages(bot))


def test_finish_excludes_unsubscribed_from_extra_channel(db, bot):
    draw = _draw(db)
    db.new(models.DrawChannel, draw_id=draw.id, channel_id="-1002", title="Sponsor")
    _players(db, draw, 1, 2)
    bot.chat_members[("-1002", "1")] = "left"

    middleware.finish_draw(draw.id)

    stored = db.get_one(models.Draw, id=draw.id)
    assert [w["id"] for w in json.loads(stored.winners)] == ["2"]
    assert json.loads(stored.fair)["players"] == [["2", 1]]


def test_finish_keeps_everyone_when_check_fails(db, bot):
    draw = _draw(db)
    _players(db, draw, 1, 2)
    bot.fail["get_chat_member"] = RuntimeError("telegram is down")

    middleware.finish_draw(draw.id)

    stored = db.get_one(models.Draw, id=draw.id)
    assert len(json.loads(stored.fair)["players"]) == 2
    report = "\n".join(_owner_messages(bot))
    assert "Часть подписок проверить не удалось" in report


def test_finish_strict_check_can_be_disabled(db, bot, monkeypatch):
    monkeypatch.setattr(config, "STRICT_SUBS_CHECK", False)
    draw = _draw(db)
    _players(db, draw, 1, 2)
    bot.chat_members[("-1001", "1")] = "left"

    middleware.finish_draw(draw.id)

    stored = db.get_one(models.Draw, id=draw.id)
    assert [uid for uid, _ in json.loads(stored.fair)["players"]] == ["1", "2"]


def test_finish_without_subscribers_has_no_winners(db, bot):
    draw = _draw(db)
    _players(db, draw, 1, 2)
    bot.chat_members[("-1001", "1")] = "left"
    bot.chat_members[("-1001", "2")] = "left"

    middleware.finish_draw(draw.id)

    stored = db.get_one(models.Draw, id=draw.id)
    assert json.loads(stored.winners) == []
    assert json.loads(stored.fair)["players"] == []
    assert "Исключено отписавшихся: 2" in "\n".join(_owner_messages(bot))


def test_finish_skips_check_when_too_many_players(db, bot, monkeypatch):
    monkeypatch.setattr(config, "STRICT_SUBS_MAX", 1)
    draw = _draw(db)
    _players(db, draw, 1, 2)
    bot.chat_members[("-1001", "1")] = "left"

    middleware.finish_draw(draw.id)

    stored = db.get_one(models.Draw, id=draw.id)
    assert len(json.loads(stored.fair)["players"]) == 2
    assert "Часть подписок проверить не удалось" in "\n".join(_owner_messages(bot))


def test_filter_retries_flood_wait(db, monkeypatch):
    draw = _draw(db)
    player = db.new(models.Player, draw_id=draw.id, user_id="1", name="u")
    calls = []

    def flaky(chat_id, user_id):
        calls.append((chat_id, user_id))
        if len(calls) == 1:
            raise ApiTelegramException(
                "get_chat_member", None,
                {"error_code": 429, "description": "Too Many Requests",
                 "parameters": {"retry_after": 0}})
        return True

    monkeypatch.setattr(middleware, "is_subscribed", flaky)
    monkeypatch.setattr(middleware.time, "sleep", lambda _seconds: None)

    kept, excluded, failed = middleware.filter_subscribed(draw, [player])

    assert kept == [player] and excluded == 0 and failed is False
    assert len(calls) == 2


def test_check_button_reports_counts(db, bot, make_call):
    draw = _draw(db)
    _players(db, draw, 1, 2)
    bot.chat_members[("-1001", "1")] = "left"

    main.route_callback(make_call(f"chk:{draw.id}", uid=555))

    text, alert = bot.answers[-1]
    assert alert is True
    assert "1 из 2" in text and "отписались: 1" in text


def test_per_draw_toggle_disables_check(db, bot):
    draw = _draw(db, strict_subs=0)
    _players(db, draw, 1, 2)
    bot.chat_members[("-1001", "1")] = "left"

    middleware.finish_draw(draw.id)

    stored = db.get_one(models.Draw, id=draw.id)
    assert [uid for uid, _ in json.loads(stored.fair)["players"]] == ["1", "2"]


def test_settings_toggle_flips_strict_subs(db, bot, make_call):
    draw = _draw(db, status="draft")

    main.route_callback(make_call(f"tog:{draw.id}:subs", uid=555))

    assert db.get_one(models.Draw, id=draw.id).strict_subs == 0


def test_clone_copies_strict_subs(db, bot):
    draw = _draw(db, status="draft", strict_subs=0)

    clone = middleware.clone_draw(draw.id, 555)

    assert clone is not None and clone.strict_subs == 0
