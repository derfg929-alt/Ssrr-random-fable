"""Аналитика: пик онлайна для владельца бота и только свои каналы для остальных."""

import json
from datetime import datetime, timedelta

import config
import main
import middleware
import models
from models import utcnow


def _draw(db, owner="555", channel_id="-1001", **kwargs):
    defaults = dict(owner_id=str(owner), channel_id=str(channel_id), channel_name="Main",
                    channel_username="main", text="Prize", file_type="text", status="active",
                    start_at=utcnow() - timedelta(hours=1), end_at=utcnow() + timedelta(days=1),
                    winners_count=1, max_players=0, finish_mode="time", language="RU")
    defaults.update(kwargs)
    d = db.new(models.Draw, **defaults)
    db.new(models.DrawPost, draw_id=d.id, channel_id=str(channel_id),
          channel_name=defaults["channel_name"], channel_username="main")
    return d


def _player(db, draw, uid, source="", joined_at=None):
    return db.new(models.Player, draw_id=draw.id, user_id=str(uid), name=f"u{uid}",
                  source_chat=source, joined_at=joined_at or utcnow())


def test_track_activity_counts_by_field_and_hour(db, monkeypatch):
    monkeypatch.setattr(middleware, "utcnow", lambda: datetime(2026, 1, 1, 10, 5))

    middleware.track_activity("event")
    middleware.track_activity("event")
    middleware.track_activity("start")
    middleware.track_activity("join")

    row = db.get_one(models.Activity, hour="2026-01-01T10")
    assert (row.events, row.starts, row.joins) == (2, 1, 1)


def test_global_analytics_finds_peak_hour_of_day(db):
    db.new(models.Activity, hour="2026-01-01T10", events=5, joins=5)
    db.new(models.Activity, hour="2026-01-02T10", events=3, joins=2)
    db.new(models.Activity, hour="2026-01-03T18", events=1, joins=0)

    data = middleware.global_analytics()

    assert data["peak"][0] == (10, 15)
    assert data["events"] == 16


def test_owner_analytics_only_counts_own_draws_and_splits_by_source(db):
    own = _draw(db, owner="555")
    extra = db.new(models.DrawPost, draw_id=own.id, channel_id="-1002", channel_name="Extra")
    other = _draw(db, owner="777", channel_id="-2001")

    _player(db, own, 1, source="-1001")
    _player(db, own, 2, source="-1002")
    _player(db, own, 3, source="")          # старые записи без источника → основной канал
    _player(db, other, 4, source="-2001")

    data = middleware.owner_analytics("555")

    assert data["draws"] == 1
    assert data["participants"] == 3
    by_channel = {c["channel_id"]: c for c in data["channels"]}
    assert by_channel["-1001"]["participants"] == 2
    assert by_channel["-1002"]["participants"] == 1
    assert "-2001" not in by_channel


def test_owner_analytics_peak_uses_join_hours(db):
    draw = _draw(db, owner="555")
    _player(db, draw, 1, joined_at=datetime(2026, 1, 1, 9, 0))
    _player(db, draw, 2, joined_at=datetime(2026, 1, 1, 9, 30))
    _player(db, draw, 3, joined_at=datetime(2026, 1, 1, 21, 0))

    data = middleware.owner_analytics("555")

    assert data["peak"] == [(9, 2)]


def test_bot_owner_sees_global_peak_but_channel_owner_does_not(db, monkeypatch):
    monkeypatch.setattr(config, "OWNER_IDS", {"555"})
    db.new(models.Activity, hour="2026-01-01T10", events=7, joins=1)
    _draw(db, owner="777")

    owner_text = main.analytics_text(555)
    user_text = main.analytics_text(777)

    ru = json.load(open("RU.json", encoding="utf-8"))
    assert ru["analytics"]["global_title"] in owner_text
    assert ru["analytics"]["peak_title"] in owner_text
    assert "10:00" in owner_text
    assert ru["analytics"]["global_title"] not in user_text
    assert ru["analytics"]["my_title"] in user_text
    assert ru["analytics"]["hint"] in user_text


def test_channel_owner_without_draws_gets_empty_state(db):
    text = main.analytics_text(888)
    ru = json.load(open("RU.json", encoding="utf-8"))
    assert ru["analytics"]["no_channels"] in text
    assert ru["analytics"]["no_channels"] in main.analytics_text(888)


def test_channel_admin_sees_stats_for_draws_in_their_channel(db, bot):
    draw = _draw(db, owner="777")
    _player(db, draw, 1, source="-1001")
    db.new(models.BotChat, chat_id="-1001", title="Main", type="channel",
          can_post=1, added_by="777")
    bot.chat_members[("-1001", "42")] = "administrator"
    bot.chat_members[("-1001", "555")] = "administrator"

    ids = middleware.channel_admin_ids(555)
    data = middleware.owner_analytics(555, ids)

    assert "-1001" in ids
    assert data["draws"] == 1
    assert data["participants"] == 1
