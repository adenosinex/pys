"""Feed recommendation channels for vidlib ZIP batch.

Merged design (2026-12-13):
- Offline: flash 5-scale mean (coarse) + listwise rerank of top 40%
  (score_all.py -> recommend/scales_all.json, listwise_all.json).
- Explicit like/dislike events only for preference weights; seen is
  cooldown/dedupe only, never scored.
- Tag/author weights: Bayesian-smoothed, 45-day half-life decay,
  replayed from rec_events (seeded once from zip_state marks).
- Session boost: recent explicit actions in this session shift
  matching tags immediately.
- Queue assembly: exploit slots + explore slots, author/tag-combo
  caps for de-duplication.
Channels: guess_like (default), guess_dislike, liked, orig.
"""
import json
import math
import os
import random
import sqlite3
import time

DIMS = ["framing_score", "cleanliness_score", "aesthetic_score",
        "motion_score", "anchor_fit"]
HALF_LIFE_DAYS = 45.0
ALPHA = 4.0

_cache = {"mtime": 0, "scales": {}, "lw_pct": {}}


def _db(data_dir):
    conn = sqlite3.connect(os.path.join(data_dir, "vidlib.db"))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS rec_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, zid TEXT, action TEXT,"
        " session TEXT, ts REAL)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rec_events_zid ON rec_events(zid)")
    return conn


def _load_scores(data_dir):
    base = os.path.join(data_dir, "recommend")
    paths = [os.path.join(base, "scales_all.json"),
             os.path.join(base, "listwise_all.json")]
    try:
        mtime = max(os.path.getmtime(p) for p in paths if os.path.exists(p))
    except ValueError:
        return {}, {}
    if mtime == _cache["mtime"]:
        return _cache["scales"], _cache["lw_pct"]
    scales = {}
    if os.path.exists(paths[0]):
        try:
            scales = json.load(open(paths[0]))
        except Exception:
            scales = {}
    lw_pct = {}
    if os.path.exists(paths[1]):
        try:
            lw = json.load(open(paths[1]))
            for v in lw.values():
                ranking = v.get("ranking") or []
                n = len(ranking)
                for pos, zid in enumerate(ranking):
                    # top of group -> +0.5, bottom -> -0.5
                    lw_pct[zid] = 0.5 - (pos / max(1, n - 1)) if n > 1 else 0.0
        except Exception:
            lw_pct = {}
    _cache.update(mtime=mtime, scales=scales, lw_pct=lw_pct)
    return scales, lw_pct


def record_event(data_dir, zid, action, session=""):
    if action not in ("like", "dislike", "seen", "unmark"):
        return
    try:
        with _db(data_dir) as conn:
            conn.execute(
                "INSERT INTO rec_events(zid, action, session, ts)"
                " VALUES(?,?,?,?)", (zid, action, session or "", time.time()))
            conn.commit()
    except Exception:
        pass


def _seed_events(conn):
    n = conn.execute("SELECT COUNT(*) FROM rec_events").fetchone()[0]
    if n:
        return
    rows = conn.execute(
        "SELECT zid, mark, mark_at FROM zip_state WHERE mark IN (1,2)"
    ).fetchall()
    now = time.time()
    for r in rows:
        conn.execute(
            "INSERT INTO rec_events(zid, action, session, ts) VALUES(?,?,?,?)",
            (r["zid"], "like" if r["mark"] == 1 else "dislike", "",
             r["mark_at"] or now))
    conn.commit()


def _weights(data_dir, scales):
    """Tag/author weights from explicit events, decayed + smoothed.
    Last explicit action per zid wins; unmark clears."""
    with _db(data_dir) as conn:
        _seed_events(conn)
        rows = conn.execute(
            "SELECT zid, action, session, ts FROM rec_events"
            " WHERE action IN ('like','dislike','unmark') ORDER BY ts"
        ).fetchall()
    last = {}
    for r in rows:
        last[r["zid"]] = r
    now = time.time()
    pos, neg = {}, {}
    for zid, r in last.items():
        if r["action"] == "unmark":
            continue
        s = scales.get(zid) or {}
        keys = ["tag:" + t for t in (s.get("tags") or [])]
        title = s.get("title") or ""
        author = _author(title)
        if author:
            keys.append("author:" + author)
        age_d = max(0.0, (now - (r["ts"] or now)) / 86400.0)
        w = 0.5 ** (age_d / HALF_LIFE_DAYS)
        tgt = pos if r["action"] == "like" else neg
        for k in keys:
            tgt[k] = tgt.get(k, 0.0) + w
    weights = {}
    for k in set(pos) | set(neg):
        p, n = pos.get(k, 0.0), neg.get(k, 0.0)
        weights[k] = (p + 0.5 * ALPHA) / (p + n + ALPHA) - 0.5
    return weights, rows


def _author(title):
    # mirror app._parse_author shape: leading token before space/_/-
    t = (title or "").strip()
    if not t:
        return ""
    for sep in (" ", "_", "　"):
        if sep in t:
            head = t.split(sep)[0].strip()
            if 1 < len(head) <= 20 and not head[0].isdigit():
                return head
            return ""
    return ""


def _session_boost(rows, scales, session):
    """Recent explicit actions in this session -> tag offsets."""
    if not session:
        return {}
    mine = [r for r in rows if r["session"] == session
            and r["action"] in ("like", "dislike")][-8:]
    boost = {}
    for i, r in enumerate(reversed(mine)):
        decay = 0.8 ** i
        sign = 1.0 if r["action"] == "like" else -1.0
        s = scales.get(r["zid"]) or {}
        for t in s.get("tags") or []:
            boost["tag:" + t] = boost.get("tag:" + t, 0.0) + sign * decay * 0.15
    return boost


def score_item(item, scales, lw_pct, weights, boost):
    zid = item["id"][3:] if str(item.get("id", "")).startswith("zv:") else ""
    s = scales.get(zid)
    if not s:
        return None  # unscored -> explore pool
    mean5 = sum(float(s.get(d) or 0) for d in DIMS) / 5.0
    base = (mean5 - 3.0) / 2.0  # -1..1
    score = 0.65 * base + 0.35 * lw_pct.get(zid, 0.0)
    tags = s.get("tags") or []
    if tags:
        score += 0.5 * sum(weights.get("tag:" + t, 0.0) for t in tags) / len(tags)
        score += sum(boost.get("tag:" + t, 0.0) for t in tags) / len(tags)
    author = _author(s.get("title") or item.get("title") or "")
    if author:
        score += 0.35 * weights.get("author:" + author, 0.0)
    # hard negative guardrails until event volume takes over
    if float(s.get("cleanliness_score") or 5) <= 2:
        score -= 0.3
    if float(s.get("framing_score") or 5) <= 2:
        score -= 0.2
    item["rec_score"] = round(score, 4)
    item["rec_tags"] = tags
    return score


def order(data_dir, items, channel, session="", seed=0):
    """Reorder zv items for a channel. items: dicts from _zip_items().
    Returns ordered list; annotates rec_score/rec_tags when scored."""
    scales, lw_pct = _load_scores(data_dir)
    weights, rows = _weights(data_dir, scales)
    boost = _session_boost(rows, scales, session)
    scored, unscored = [], []
    for it in items:
        sc = score_item(it, scales, lw_pct, weights, boost)
        (scored if sc is not None else unscored).append(it)
    rng = random.Random(seed or 20261213)
    if channel == "guess_dislike":
        scored.sort(key=lambda x: x["rec_score"])
        return scored + unscored
    # guess_like: exploit desc + explore slots, author/tag caps
    scored.sort(key=lambda x: -x["rec_score"])
    rng.shuffle(unscored)
    out, used_authors, used_combos = [], {}, {}
    pool = list(scored)
    explore = list(unscored)
    # low-exposure scored tail also eligible for explore
    tail = pool[int(len(pool) * 0.8):] if len(pool) > 50 else []
    slot = 0
    while pool or explore:
        slot += 1
        if slot % 10 in (8, 9) and (explore or tail):
            src = explore if explore else tail
            pick = src.pop(0)
            if pick in pool:
                pool.remove(pick)
            out.append(pick)
            continue
        pick = None
        for cand in pool[:30]:
            author = cand.get("author") or ""
            combo = ",".join(sorted(cand.get("rec_tags") or []))
            recent = out[-10:]
            if author and sum(1 for x in recent
                              if x.get("author") == author) >= 2:
                continue
            if combo and sum(1 for x in recent
                             if ",".join(sorted(x.get("rec_tags") or [])) == combo) >= 2:
                continue
            pick = cand
            break
        if pick is None:
            pick = pool[0] if pool else explore.pop(0)
        if pick in pool:
            pool.remove(pick)
        out.append(pick)
    return out


def stats(data_dir):
    scales, lw_pct = _load_scores(data_dir)
    with _db(data_dir) as conn:
        _seed_events(conn)
        ev = conn.execute(
            "SELECT action, COUNT(*) c FROM rec_events GROUP BY action"
        ).fetchall()
    return {"scored": len(scales), "listwise": len(lw_pct),
            "events": {r["action"]: r["c"] for r in ev}}
