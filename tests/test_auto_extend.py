"""Авто-продление розыгрыша, если к концу не набралось участников."""

from datetime import timedelta

import config
import middleware
import models
from models import utcnow


def _draw(db, **kwargs):
    defaults = dict(owner_id="555", channel_id="-1001", channel_name="Ch",
                    channel_username="ch", text="Prize", file_type="text",
                    status="active", winners_count=1, max_players=0,
                    end_at=utcnow() - timedelta(minutes=1), finish_mode="time",
                    language="RU")
    defaults.update(kwargs)
    return db.new(models.Draw, **defaults)


def _player(db, draw, uid="1"):
    return db.new(models.Player, draw_id=draw.id, user_id=str(uid), name=f"u{uid}")


def _owner_messages(bot, uid="555"):
    return [text for chat, text, _ in bot.sent if str(chat) == str(uid)]


def test_tick_extends_draw_when_not_enough_players(db, bot, monkeypatch):
    monkeypatch.setattr(config, "AUTO_EXTEND_MIN", 3)
    monkeypatch.setattr(config, "AUTO_EXTEND_HOURS", 2)
    monkeypatch.setattr(config, "AUTO_EXTEND_MAX", 1)
    draw = _draw(db)
    _player(db, draw)
    before = utcnow()

    middleware.tick()

    stored = db.get_one(models.Draw, id=draw.id)
    assert stored.status == "active"
    assert stored.extended == 1
    assert stored.end_at > before
    assert "Продлил" in "\n".join(_owner_messages(bot))


def test_tick_finishes_after_extension_limit(db, bot, monkeypatch):
    monkeypatch.setattr(config, "AUTO_EXTEND_MIN", 3)
    monkeypatch.setattr(config, "AUTO_EXTEND_HOURS", 2)
    monkeypatch.setattr(config, "AUTO_EXTEND_MAX", 1)
    draw = _draw(db, extended=1)
    _player(db, draw)

    middleware.tick()

    assert db.get_one(models.Draw, id=draw.id).status == "finished"


def test_tick_finishes_when_enough_players(db, bot, monkeypatch):
    monkeypatch.setattr(config, "AUTO_EXTEND_MIN", 1)
    monkeypatch.setattr(config, "AUTO_EXTEND_HOURS", 2)
    monkeypatch.setattr(config, "AUTO_EXTEND_MAX", 3)
    draw = _draw(db)
    _player(db, draw)

    middleware.tick()

    assert db.get_one(models.Draw, id=draw.id).status == "finished"


def test_target_reached_wins_over_extension(db, bot, monkeypatch):
    monkeypatch.setattr(config, "AUTO_EXTEND_MIN", 5)
    monkeypatch.setattr(config, "AUTO_EXTEND_HOURS", 2)
    monkeypatch.setattr(config, "AUTO_EXTEND_MAX", 3)
    draw = _draw(db, finish_mode="both", max_players=1)
    _player(db, draw)

    middleware.tick()

    assert db.get_one(models.Draw, id=draw.id).status == "finished"


def test_count_mode_without_deadline_is_not_extended(db, bot, monkeypatch):
    monkeypatch.setattr(config, "AUTO_EXTEND_MIN", 5)
    monkeypatch.setattr(config, "AUTO_EXTEND_HOURS", 2)
    monkeypatch.setattr(config, "AUTO_EXTEND_MAX", 3)
    draw = _draw(db, finish_mode="count", end_at=None, max_players=10)

    middleware.tick()

    stored = db.get_one(models.Draw, id=draw.id)
    assert stored.status == "active" and stored.extended == 0
