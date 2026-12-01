import json
from datetime import timedelta

import fair
import main
import middleware
import models
from models import utcnow


def _draw(db, **kwargs):
    defaults = dict(owner_id="555", channel_id="-1001", channel_name="Ch",
                    channel_username="ch", text="Prize", file_type="text",
                    status="finished", winners_count=1, max_players=0,
                    end_at=utcnow() + timedelta(hours=1), language="RU")
    defaults.update(kwargs)
    return db.new(models.Draw, **defaults)


def test_clone_draw_copies_settings_and_subscriptions(db):
    draw = _draw(db, status="active", refs_enabled=1, boost_enabled=1, boost_tickets=5,
                 entry_mode="reaction", dice_enabled=1, finish_mode="both", max_players=100,
                 button_text="Join", start_at=utcnow(), end_at=utcnow() + timedelta(hours=2))
    db.new(models.DrawChannel, draw_id=draw.id, channel_id="-1002", title="Sponsor",
           link="https://t.me/sponsor")

    clone = middleware.clone_draw(draw.id, "555")

    assert clone.id != draw.id
    assert clone.status == "draft"
    assert clone.channel_id == draw.channel_id
    assert clone.text == draw.text
    assert clone.winners_count == draw.winners_count
    assert clone.max_players == draw.max_players
    assert clone.finish_mode == draw.finish_mode
    assert clone.refs_enabled == 1 and clone.boost_enabled == 1 and clone.boost_tickets == 5
    assert clone.entry_mode == "reaction" and clone.dice_enabled == 1
    assert clone.start_at is None and clone.end_at is None
    assert clone.message_id is None and clone.winners == "[]" and clone.rerolls == 0
    subs = db.select_all(models.DrawChannel, draw_id=clone.id)
    assert [(s.channel_id, s.title, s.link) for s in subs] == [
        ("-1002", "Sponsor", "https://t.me/sponsor")]


def test_clone_draw_rejects_foreign_owner(db):
    draw = _draw(db, owner_id="1")
    assert middleware.clone_draw(draw.id, "2") is None


def test_clone_callback_creates_draft(db, bot, make_call):
    draw = _draw(db)
    call = make_call(f"dup:{draw.id}", uid=555)

    main.route_callback(call)

    clones = db.select_all(models.Draw, owner_id="555", status="draft")
    assert len(clones) == 1
    assert bot.answers[-1][0] == main.T(555)["my"]["cloned"].format(id=clones[0].id)


def test_dice_toggle_switches_setting(db, bot, make_call):
    draw = _draw(db, status="draft")
    call = make_call(f"tog:{draw.id}:dice", uid=555)

    main.route_callback(call)
    assert db.get_one(models.Draw, id=draw.id).dice_enabled == 1

    main.route_callback(call)
    assert db.get_one(models.Draw, id=draw.id).dice_enabled == 0


def test_finish_with_dice_uses_value_and_audits_it(db, bot):
    draw = _draw(db, status="active", dice_enabled=1, seed="a" * 32, seed_hash="hash")
    for i in range(5):
        db.new(models.Player, draw_id=draw.id, user_id=str(i), name=f"u{i}")
    bot.next_dice_value = 13

    assert middleware.finish_draw(draw.id) is True

    stored = db.get_one(models.Draw, id=draw.id)
    audit = json.loads(stored.fair)
    assert bot.dice == [("-1001", "🎰", 13, {})]
    assert audit["dice"] == 13
    assert audit["select_seed"] == f"{stored.seed}:dice:13"
    recomputed, _ = fair.select([tuple(e) for e in audit["players"]], audit["count"],
                                audit["select_seed"], audit["round"], audit["exclude"])
    assert recomputed == audit["winners"]


def test_publish_with_dice_adds_hint(db, bot):
    draw = _draw(db, status="scheduled", dice_enabled=1)

    ok, _ = middleware.publish_draw(draw.id)

    assert ok is True
    texts = [text for chat, text, _ in bot.sent if chat == "-1001"]
    assert any("Итоги" in text and "анимацией" in text for text in texts)


def test_finish_without_dice_does_not_send_it(db, bot):
    draw = _draw(db, status="active")
    db.new(models.Player, draw_id=draw.id, user_id="1", name="u")

    middleware.finish_draw(draw.id)

    assert bot.dice == []


def test_dice_failure_does_not_break_finish(db, bot):
    draw = _draw(db, status="active", dice_enabled=1)
    db.new(models.Player, draw_id=draw.id, user_id="1", name="u")
    bot.fail["send_dice"] = RuntimeError("no dice")

    assert middleware.finish_draw(draw.id) is True

    audit = json.loads(db.get_one(models.Draw, id=draw.id).fair)
    assert audit["dice"] == 0
    assert audit["select_seed"] == audit["seed"]
