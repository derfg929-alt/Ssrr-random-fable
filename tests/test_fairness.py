import json
from datetime import timedelta

import fair
import main
import middleware
import models
from models import utcnow
from tool import TEXTS

VERIFY = TEXTS["RU"]["verify"]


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
def test_publish_puts_commit_into_post(db, bot):
    draw = _draw(db, status="scheduled", seed="", seed_hash="")
    assert middleware.publish_draw(draw.id)[0] is True

    stored = db.get_one(models.Draw, id=draw.id)
    assert stored.seed and stored.seed_hash == fair.commit(stored.seed)
    post = next(text for chat, text, _ in bot.sent if chat == "-1001")
    assert stored.seed_hash[:16] in post


def test_publish_keeps_long_media_commit_in_separate_message(db, bot):
    draw = _draw(db, status="scheduled", seed="", seed_hash="", file_type="photo",
                 file_id="file", text="x" * 1010)
    assert middleware.publish_draw(draw.id)[0] is True

    stored = db.get_one(models.Draw, id=draw.id)
    caption = bot.photos[0][1]
    assert stored.seed_hash[:16] not in caption
    followups = [text for chat, text, _ in bot.sent if chat == "-1001"]
    assert any(stored.seed_hash[:16] in text for text in followups)


def test_publish_reuses_same_seed_after_failure(db, bot):
    draw = _draw(db, status="scheduled", seed="", seed_hash="")
    bot.fail["send_message"] = RuntimeError("no rights")
    middleware.publish_draw(draw.id)
    first = db.get_one(models.Draw, id=draw.id).seed
    bot.fail.clear()
    middleware.publish_draw(draw.id)
    assert db.get_one(models.Draw, id=draw.id).seed == first


# ======================= ЗАВЕРШЕНИЕ И ПРОВЕРКА =======================
def test_finish_stores_audit_and_reveals_seed(db, bot):
    draw = _draw(db)
    _players(db, draw)
    assert middleware.finish_draw(draw.id) is True

    stored = db.get_one(models.Draw, id=draw.id)
    audit = json.loads(stored.fair)
    assert stored.seed == audit["seed"] == "a" * 32
    assert audit["digest"] == fair.players_digest([tuple(e) for e in audit["players"]])
    assert audit["winners"] == [w["id"] for w in json.loads(stored.winners)]
    channel_text = "\n".join(text for chat, text, _ in bot.sent if chat == "-1001")
    assert stored.seed in channel_text


def test_verification_passes_for_honest_draw(db, bot):
    draw = _draw(db)
    _players(db, draw, 4)
    middleware.finish_draw(draw.id)

    text = middleware.verification_text(draw.id, 1)
    assert VERIFY["ok"] in text
    assert "a" * 32 in text


def test_verification_detects_replaced_winners(db, bot):
    draw = _draw(db)
    _players(db, draw, 4)
    middleware.finish_draw(draw.id)

    stored = db.get_one(models.Draw, id=draw.id)
    audit = json.loads(stored.fair)
    audit["winners"] = ["0"] if audit["winners"] != ["0"] else ["1"]
    db.update(models.Draw, {"fair": json.dumps(audit)}, id=draw.id)

    assert VERIFY["fail"] in middleware.verification_text(draw.id, 1)


def test_verification_detects_changed_participants(db, bot):
    draw = _draw(db)
    _players(db, draw, 4)
    middleware.finish_draw(draw.id)

    stored = db.get_one(models.Draw, id=draw.id)
    audit = json.loads(stored.fair)
    audit["players"][0][1] = 999
    db.update(models.Draw, {"fair": json.dumps(audit)}, id=draw.id)

    assert VERIFY["digest_fail"] in middleware.verification_text(draw.id, 1)


def test_verification_detects_broken_commit(db, bot):
    draw = _draw(db)
    _players(db, draw, 4)
    middleware.finish_draw(draw.id)
    db.update(models.Draw, {"seed_hash": "0" * 64}, id=draw.id)

    assert VERIFY["commit_fail"] in middleware.verification_text(draw.id, 1)


def test_verification_reports_running_draw(db, bot):
    draw = _draw(db)
    text = middleware.verification_text(draw.id, 1)
    assert VERIFY["not_finished"].format(id=draw.id, hash=draw.seed_hash) == text


def test_verification_reports_unknown_and_legacy(db, bot):
    assert VERIFY["not_found"].format(id=404) == middleware.verification_text(404, 1)

    legacy = _draw(db, status="finished", seed="", seed_hash="", fair="")
    assert VERIFY["legacy"].format(id=legacy.id) == middleware.verification_text(legacy.id, 1)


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
    assert VERIFY["ok"] in middleware.verification_text(draw.id, 1)


def test_verification_notes_missing_commit(db, bot):
    draw = _draw(db, seed="c" * 32, seed_hash="")
    _players(db, draw, 3)
    middleware.finish_draw(draw.id)
    text = middleware.verification_text(draw.id, 1)
    assert VERIFY["ok"] in text and VERIFY["legacy_commit"] in text


def test_verify_command_and_deep_link(db, bot, make_message):
    draw = _draw(db)
    _players(db, draw, 3)
    middleware.finish_draw(draw.id)

    main.cmd_verify(make_message(text=f"/verify {draw.id}"))
    assert VERIFY["ok"] in bot.sent[-1][1]

    main.cmd_verify(make_message(text="/verify"))
    assert bot.sent[-1][1] == VERIFY["usage"]

    main.start(make_message(text=f"/start verify_{draw.id}"))
    assert VERIFY["ok"] in bot.sent[-1][1]


def test_verify_command_splits_long_report(db, bot, make_message, monkeypatch):
    monkeypatch.setattr(middleware.time, "sleep", lambda _seconds: None)
    draw = _draw(db, winners_count=150)
    _players(db, draw, 150)
    middleware.finish_draw(draw.id)

    before = len(bot.sent)
    main.cmd_verify(make_message(text=f"/verify {draw.id}"))
    parts = [text for _, text, _ in bot.sent[before:]]
    assert len(parts) > 1
    assert all(len(text) <= 4096 for text in parts)
    assert VERIFY["ok"] in parts[-1]
