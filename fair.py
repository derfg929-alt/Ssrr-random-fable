"""Доказуемо честный выбор победителей (commit-reveal).

При публикации генерируется seed, а в пост уходит SHA-256(seed) — коммит.
После завершения seed раскрывается. Победители — детерминированная функция
от seed, номера раунда, списка участников с их билетами и списка исключений.
Любой может пересчитать результат: достаточно seed и списка из /verify.
"""

import hashlib
import hmac
import secrets

SEED_BYTES = 16


def new_seed():
    return secrets.token_hex(SEED_BYTES)


def commit(seed):
    return hashlib.sha256((seed or "").encode()).hexdigest()


class FairRandom:
    """Поток случайных чисел, целиком определяемый seed и номером раунда."""

    def __init__(self, seed, round_no=0):
        key = f"{seed}:{round_no}".encode()
        self.key = hashlib.sha256(key).digest()
        self.counter = 0

    def _u64(self):
        self.counter += 1
        digest = hmac.new(self.key, self.counter.to_bytes(8, "big"), hashlib.sha256).digest()
        return int.from_bytes(digest[:8], "big")

    def random(self):
        return self._u64() / float(1 << 64)

    def randrange(self, n):
        return self._u64() % n if n > 0 else 0


def players_digest(entries):
    """Отпечаток списка участников: entries = [(user_id, билеты), ...] по порядку входа."""
    body = "\n".join(f"{uid}:{int(weight)}" for uid, weight in entries)
    return hashlib.sha256(body.encode()).hexdigest()


def pool_split(entries, count, exclude=()):
    """Делит участников на пул выбора. Возвращает (пул, был_ли_откат).

    Если исключённых не хватает для набора count победителей, выбираем из всех.
    """
    entries = list(entries)
    exclude = {str(x) for x in (exclude or ())}
    if exclude:
        fresh = [e for e in entries if str(e[0]) not in exclude]
        if len(fresh) >= count:
            return fresh, False
        return entries, bool(entries)
    return entries, False


def sample(pool, count, rng):
    """Выбор без повторов с учётом весов. pool = [(user_id, билеты), ...]."""
    ids = [str(uid) for uid, _ in pool]
    weights = [max(0, int(weight)) for _, weight in pool]
    chosen = []
    while ids and len(chosen) < count:
        total = sum(weights)
        if total <= 0:
            idx = rng.randrange(len(ids))
        else:
            point = rng.random() * total
            acc, idx = 0.0, len(ids) - 1
            for i, weight in enumerate(weights):
                acc += weight
                if point < acc:
                    idx = i
                    break
        chosen.append(ids.pop(idx))
        weights.pop(idx)
    return chosen


def select(entries, count, seed, round_no=0, exclude=()):
    """Победители для проверки: (ids, был_ли_откат)."""
    pool, fallback = pool_split(entries, count, exclude)
    return sample(pool, count, FairRandom(seed, round_no)), fallback
