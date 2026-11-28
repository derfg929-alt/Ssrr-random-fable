from datetime import timedelta
from types import SimpleNamespace

import keyboard
import main
import middleware
import models
from models import utcnow
from tool import TEXTS

POST = TEXTS["RU"]["post"]


def _draw(db, **kwargs):
    defaults = dict(owner_id="555", channel_id="-1001", channel_name="Ch",
                    channel_username="ch", text="Prize", file_type="text",
                    status="active", winners_count=1, max_players=0, message_id=77,
                    end_at=utcnow() + timedelta(hours=1), language="RU",
                    entry_mode="reaction")
    defaults.update(kwargs)
    return db.new(models.Draw, **defaults)


def _reaction(uid=700, chat_id="-1001", message_id=77, reaction=True, is_bot=False,
              anonymous=False):
    user = None if anonymous else SimpleNamespace(
        id=uid, is_bot=is_bot, first_name="Ann", last_name=None,
        username="ann", language_code="ru")
    return SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=message_id,
                           user=user, new_reaction=["👍"] if reaction else [],
                           old_reaction=[])


def test_reaction_joins_draw(db, bot):
    draw = _draw(db)
    assert middleware.handle_reaction(_reaction()) is True
    assert db.count(models.Player, draw_id=draw.id) == 1


def test_reaction_is_idempotent(db, bot):
    draw = _draw(db)
    middleware.handle_reaction(_reaction())
    assert middleware.handle_reaction(_reaction()) is False
    assert db.count(models.Player, draw_id=draw.id) == 1


def test_reaction_does_not_send_ticket_dm(db, bot):
    _draw(db)
    middleware.handle_reaction(_reaction())
    assert not any(chat == 700 for chat, _, _ in bot.sent)


def test_reaction_ignored_in_button_mode(db, bot):
    draw = _draw(db, entry_mode="button")
    assert middleware.handle_reaction(_reaction()) is False
    assert db.count(models.Player, draw_id=draw.id) == 0


def test_reaction_ignored_for_other_message(db, bot):
    draw = _draw(db)
    assert middleware.handle_reaction(_reaction(message_id=99)) is False
    assert db.count(models.Player, draw_id=draw.id) == 0


def test_reaction_removed_is_ignored(db, bot):
    draw = _draw(db)
    assert middleware.handle_reaction(_reaction(reaction=False)) is False
    assert db.count(models.Player, draw_id=draw.id) == 0


def test_anonymous_and_bot_reactions_are_ignored(db, bot):
    draw = _draw(db)
    assert middleware.handle_reaction(_reaction(anonymous=True)) is False
    assert middleware.handle_reaction(_reaction(is_bot=True)) is False
    assert db.count(models.Player, draw_id=draw.id) == 0


def test_reaction_respects_full_draw(db, bot):
    draw = _draw(db, max_players=1)
    db.new(models.Player, draw_id=draw.id, user_id="1", name="first")
    assert middleware.handle_reaction(_reaction()) is False
    assert db.count(models.Player, draw_id=draw.id) == 1


def test_reaction_respects_extra_subscriptions(db, bot):
    draw = _draw(db)
    db.new(models.DrawChannel, draw_id=draw.id, channel_id="-1002", title="Extra")
    bot.chat_members[("-1002", "700")] = "left"
    assert middleware.handle_reaction(_reaction()) is False
    assert db.count(models.Player, draw_id=draw.id) == 0


def test_begin_join_explains_reaction_entry(db, bot, make_user):
    draw = _draw(db)
    text, alert = middleware.begin_join(make_user(700), draw.id)
    assert (text, alert) == (POST["reaction_hint"], True)


def test_join_kb_uses_reaction_callback(db, bot):
    draw = _draw(db)
    kb = keyboard.join_kb(draw, 3)
    button = kb.keyboard[0][0]
    assert button.callback_data == f"rjoin:{draw.id}"
    assert POST["reaction_button"] in button.text and "3" in button.text


def test_publish_reaction_post_adds_hint(db, bot):
    draw = _draw(db, status="scheduled", seed="", seed_hash="")
    assert middleware.publish_draw(draw.id)[0] is True
    post = next(text for chat, text, _ in bot.sent if chat == "-1001")
    assert POST["reaction_post_hint"] in post


def test_settings_toggle_switches_entry_mode(db, bot, make_call):
    draw = _draw(db, status="draft", message_id=None)
    main.route_callback(make_call(f"tog:{draw.id}:entry"))
    assert db.get_one(models.Draw, id=draw.id).entry_mode == "button"

    main.route_callback(make_call(f"tog:{draw.id}:entry"))
    assert db.get_one(models.Draw, id=draw.id).entry_mode == "reaction"


def test_rjoin_callback_shows_hint(db, bot, make_call):
    draw = _draw(db)
    main.route_callback(make_call(f"rjoin:{draw.id}"))
    assert bot.answers[-1] == (POST["reaction_hint"], True)


def test_card_summary_shows_entry_mode(db, bot):
    draw = _draw(db, status="draft", owner_id="555")
    text = middleware.draw_summary(555, draw)
    assert TEXTS["RU"]["draw"]["summary"]["entry_reaction"] in text
