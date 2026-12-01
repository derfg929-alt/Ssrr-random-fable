import json
from datetime import timedelta

import fair
import main
import middleware
import models
from models import utcnow


def _draw(db, **kwargs):
    defaults = dict(owner_id="1", channel_id="-1001", channel_name="Ch",
                    channel_username="ch", text="Prize", file_type="text",
                    status="active", winners_count=2, max_players=0,
                    seed="a" * 32, seed_hash=fair.commit("a" * 32),
                    end_at=utcnow() + timedelta(hours=1), language="RU")
    defaults.update(kwargs)
    return db.new(models.Draw, **defaults)


def _players(db, draw, n=5):
    for i in range(n):
        db.new(models.Player, draw_id=draw.id, user_id=str(i), name=f"u{i}")


# ======================= ПРИМИТИВЫ =======================
def test_commit_is_stable_and_seed_is_random():
    seed = fair.new_seed()
    assert len(seed) == 32
    assert fair.commit(seed) == fair.commit(seed)
    assert fair.commit(seed) != fair.commit(fair.new_seed())


def test_select_is_deterministic():
    entries = [("1", 1), ("2", 1), ("3", 1), ("4", 1), ("5", 1)]
    first, _ = fair.select(entries, 2, "deadbeef", 0)
    second, _ = fair.select(entries, 2, "deadbeef", 0)
    assert first == second
    assert len(first) == 2 and len(set(first)) == 2


def test_select_respects_weights():
    entries = [("1", 1), ("2", 1000)]
    winners = [fair.select(entries, 1, "seed", 0)[0][0] for _ in range(50)]
    counts = {uid: winners.count(uid) for uid in ("1", "2")}
    assert counts["2"] > counts["1"]


def test_select_excludes_and_falls_back():
    entries = [("1", 1), ("2", 1), ("3", 1)]
    ids, fallback = fair.select(entries, 1, "s", 0, ["1", "2"])
    assert ids == ["3"] and fallback is False

    ids, fallback = fair.select(entries, 2, "s", 0, ["1", "2"])
    assert fallback is True and len(ids) == 2


def test_players_digest_depends_on_weights():
    assert fair.players_digest([("1", 1)]) == fair.players_digest([("1", 1)])
    assert fair.players_digest([("1", 1)]) != fair.players_digest([("1", 3)])


def test_pick_winners_matches_fair_select(db):
    draw = _draw(db)
    _players(db, draw)
    seed = "b" * 32
    expected, _ = fair.select(middleware.entries_for(draw.id), 2, seed, 0)
    _, winners, _ = middleware.pick_winners(draw.id, 2, rng=fair.FairRandom(seed, 0))
    assert [w["id"] for w in winners] == expected


# ======================= ПУБЛИКАЦИЯ =======================
def test_publish_stores_seed_without_showing_it(db, bot):
    draw = _draw(db, status="scheduled", seed="", seed_hash="")
    assert middleware.publish_draw(draw.id)[0] is True

    stored = db.get_one(models.Draw, id=draw.id)
    assert stored.seed and stored.seed_hash == fair.commit(stored.seed)
    post = next(text for chat, text, _ in bot.sent if chat == "-1001")
    assert stored.seed not in post
    assert stored.seed_hash[:16] not in post
    assert "Честность" not in post and "SHA-256" not in post


def test_publish_does_not_add_extra_fairness_message(db, bot):
    draw = _draw(db, status="scheduled", seed="", seed_hash="", file_type="photo",
                 file_id="file", text="x" * 1010)
    assert middleware.publish_draw(draw.id)[0] is True

    caption = bot.photos[0][1]
    assert "Честность" not in caption and "SHA-256" not in caption
    assert not [text for chat, text, _ in bot.sent if chat == "-1001"]


def test_publish_reuses_same_seed_after_failure(db, bot):
    draw = _draw(db, status="scheduled", seed="", seed_hash="")
    bot.fail["send_message"] = RuntimeError("no rights")
    middleware.publish_draw(draw.id)
    first = db.get_one(models.Draw, id=draw.id).seed
    bot.fail.clear()
    middleware.publish_draw(draw.id)
    assert db.get_one(models.Draw, id=draw.id).seed == first


# ======================= ЗАВЕРШЕНИЕ =======================
def test_finish_stores_audit_without_revealing_seed(db, bot):
    draw = _draw(db)
    _players(db, draw)
    assert middleware.finish_draw(draw.id) is True

    stored = db.get_one(models.Draw, id=draw.id)
    audit = json.loads(stored.fair)
    assert stored.seed == audit["seed"] == "a" * 32
    assert audit["digest"] == fair.players_digest([tuple(e) for e in audit["players"]])
    assert audit["winners"] == [w["id"] for w in json.loads(stored.winners)]
    channel_text = "\n".join(text for chat, text, _ in bot.sent if chat == "-1001")
    assert stored.seed not in channel_text
    assert "Честность" not in channel_text and "Seed" not in channel_text


def test_finish_results_have_no_bot_link_or_verify_button(db, bot):
    draw = _draw(db)
    _players(db, draw, 3)
    middleware.finish_draw(draw.id)

    for chat, _text, kwargs in bot.sent:
        if str(chat) != "-1001":
            continue
        markup = kwargs.get("reply_markup")
        if not markup:
            continue
        labels = [button.text for row in markup.keyboard for button in row]
        assert not any("🤖" in label for label in labels)
        assert not any("честность" in label.lower() for label in labels)


def test_show_results_private_has_back_button(db, bot):
    draw = _draw(db, status="finished")
    main.show_results(555, draw)

    markup = bot.sent[-1][2]["reply_markup"]
    labels = [button.text for row in markup.keyboard for button in row]
    assert any("Назад" in label for label in labels)
    assert not any("🤖" in label for label in labels)


def test_reroll_is_deterministic_per_round(db, bot):
    draw = _draw(db)
    _players(db, draw, 5)
    middleware.finish_draw(draw.id)
    middleware.finish_draw(draw.id, reroll=True, exclude_previous=True)

    stored = db.get_one(models.Draw, id=draw.id)
    audit = json.loads(stored.fair)
    assert audit["round"] == 1 and audit["exclude"]
    recomputed, _ = fair.select([tuple(e) for e in audit["players"]], audit["count"],
                                audit["seed"], 1, audit["exclude"])
    assert recomputed == audit["winners"]
