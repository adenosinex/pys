#!/usr/bin/env python3
"""vidlib feed batch automation (2026-12-14).

Run by vidlib-auto-tag.timer every 10 minutes on shoc:
1. If the current batch is fully seen, trigger batch rotation via the
   vidlib loopback API (pick + download new packs into zipcache).
   The cn manifest for tx is generated live from zipmeta/batch.json,
   so download links for tx update themselves on rotation; this
   script verifies the manifest batch_id matches after rotation.
2. If the (new) batch has unscored items, FIRST remind the user via
   ntfy (status topic), then tag them with yomi/gpt-6-sol through the
   apirelay loopback: 384x384 2x2 tile + five-dimension scale prompt,
   results merged into recommend/scales_all.json (zid cache, resumable).

Reminder is sent once per batch_id; if the reminder cannot be sent,
tagging is deferred to the next run (remind before processing).
Runs as root only to read /etc/ntfy.env; every file written is
chowned to apphub. No token value is ever logged.
"""
import base64
import concurrent.futures
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

DATA = "/srv/apphub/data/projects/vidlib"
REC = os.path.join(DATA, "recommend")
TILES = os.path.join(REC, "tiles_auto")
SCALES = os.path.join(REC, "scales_all.json")
STATE = os.path.join(REC, "auto_tag_state.json")
LOCK = os.path.join(REC, "auto_tag.lock")
MODEL = "yomi/gpt-6-sol"
RELAY = "http://127.0.0.1:19501/v1/chat/completions"
VIDLIB = "http://127.0.0.1:18124"
NTF_URL = "https://139.9.100.221:8443"
EXTS = ("mp4", "mov", "m4v", "webm", "mkv")
DIMS = ["framing_score", "cleanliness_score", "aesthetic_score",
        "motion_score", "anchor_fit"]
PROMPT_TOKEN_CAP = 3000000  # per run hard stop
EST_PROMPT_PER_ITEM = 1470  # measured yomi/gpt-6-sol incl. inflation

SCALE_PROMPT = """给短视频量表打分。输入:标题元数据+一张2x2拼图(左上到右下为视频20%/40%/60%/80%处四帧)。
标题:{title}
时长:{dur}秒
只输出JSON,不要解释。1-5整数分,严格按边界:
framing_score构图景别:1=全程怼脸大头特写 3=半身为主 5=全身/中景舒展
cleanliness_score画面干净度:1=大面积花字贴纸营销字幕遮挡 5=干净无叠加文字
aesthetic_score自然质感:5=自然光影淡妆状态舒展(清纯) 1=重磨皮美白夸张大眼滤镜刻意嘟嘴卖萌(少女感滤镜)
motion_score动作信息量:1=静态摆拍对口型 5=明确运动穿搭切换连贯动作
anchor_fit个人偏好总评:正向铁律=健身运动/穿搭展示/清纯自然/他拍全身/松弛感;负向=面部特写怼脸/文字叠加/治愈文案/少女感滤镜/热裤短裙擦边。5=明显合偏好 1=明显不合
tags从[健身,穿搭展示,清纯,文字叠加,面部为主,他拍全身,舞蹈,治愈,少女感,瑜伽健身服,松弛感,热裤短裙,日常,其他]选1-4个
brief一句话画面描述
{{"framing_score":1,"cleanliness_score":1,"aesthetic_score":1,"motion_score":1,"anchor_fit":1,"tags":[],"brief":""}}"""


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def chown_apphub(path):
    try:
        shutil.chown(path, user="apphub", group="apphub")
    except Exception:
        pass


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)
    chown_apphub(path)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def batch_items():
    """Current batch video items, zid index aligned with app.py
    (enumerate non-directory central-directory members)."""
    batch = load_json(os.path.join(DATA, "zipmeta", "batch.json"), {}) or {}
    dup = set()
    try:
        with open(os.path.join(DATA, "zip-duplic.txt"), encoding="utf-8") as f:
            for line in f:
                zid = line.split("  ", 1)[0].strip()
                if zid:
                    dup.add(zid)
    except OSError:
        pass
    items = []
    for path in batch.get("zips") or []:
        local = (batch.get("local") or {}).get(path)
        if not local or not os.path.isfile(local):
            continue
        key = hashlib.sha1(path.encode()).hexdigest()[:12]
        try:
            with zipfile.ZipFile(local) as z:
                members = [i for i in z.infolist()
                           if not i.filename.endswith("/")]
        except Exception as e:
            log("zip unreadable", path, str(e)[:100])
            continue
        for i, info in enumerate(members):
            ext = info.filename.rsplit(".", 1)[-1].lower() \
                if "." in info.filename else ""
            if ext not in EXTS:
                continue
            zid = "%s:%d" % (key, i)
            if zid in dup:
                continue
            items.append({"zid": zid, "local": local,
                          "member": info.filename,
                          "title": info.filename.rsplit("/", 1)[-1],
                          "size": info.file_size})
    return batch, items


def seen_zids():
    try:
        conn = sqlite3.connect(
            "file:%s?mode=ro" % os.path.join(DATA, "vidlib.db"),
            uri=True, timeout=10)
        rows = conn.execute(
            "SELECT zid FROM zip_state WHERE seen_at").fetchall()
        conn.close()
        return {r[0] for r in rows}
    except Exception as e:
        log("seen query failed", str(e)[:100])
        return set()


def http_json(url, payload=None, headers=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method="POST" if data else "GET",
        headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def rotate_and_verify(old_batch_id):
    """Trigger rotation, wait for batch_id to change, verify the tx
    cn manifest already serves the new batch (links auto-updated)."""
    free_gb = shutil.disk_usage(DATA).free / 1e9
    log("batch exhausted; rotate trigger, free %.1fGB" % free_gb)
    try:
        http_json(VIDLIB + "/api/zip-batch/refresh", {}, timeout=15)
    except Exception as e:
        log("rotate trigger failed", str(e)[:120])
        return None
    deadline = time.time() + 50 * 60
    while time.time() < deadline:
        time.sleep(20)
        batch, items = batch_items()
        if batch.get("batch_id") and batch["batch_id"] != old_batch_id \
                and items:
            log("rotated batch_id=%s packs=%d items=%d"
                % (batch["batch_id"], len(batch.get("zips") or []),
                   len(items)))
            verify_manifest(batch["batch_id"])
            return batch, items
    log("rotation not finished within 50min; next run retries")
    return None


def verify_manifest(batch_id):
    """cn manifest is live from batch.json; confirm tx pull sees the
    new batch. Never log download_url (carries the unified token)."""
    try:
        cred = load_json(os.path.join(DATA, "credentials.json"), {})
        tok = cred.get("cn_token") or ""
        man = http_json(VIDLIB + "/cn/manifest.json",
                        headers={"X-Cn-Token": tok}, timeout=60)
        log("cn manifest batch_id=%s packs=%d total_size=%d match=%s"
            % (man.get("batch_id"), len(man.get("packs") or []),
               man.get("total_size") or 0,
               man.get("batch_id") == batch_id))
    except Exception as e:
        log("cn manifest verify failed", str(e)[:120])


def send_ntfy(title, body):
    tok = ""
    with open("/etc/ntfy.env", encoding="utf-8") as f:
        for line in f:
            if line.startswith("NTF_TOKEN="):
                tok = line.split("=", 1)[1].strip()
    if not tok:
        raise RuntimeError("NTF_TOKEN missing")
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(
        NTF_URL + "/status", data=body.encode("utf-8"),
        headers={"Authorization": "Bearer " + tok, "Title": title,
                 "Priority": "default", "Tags": "bell"},
        method="POST")
    with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
        return r.status


def tile_and_dur(it):
    os.makedirs(TILES, exist_ok=True)
    chown_apphub(TILES)
    fp = os.path.join(TILES, it["zid"].replace(":", "_") + ".jpg")
    tmp = "/tmp/vidtag_%s.mp4" % it["zid"].replace(":", "_")
    try:
        with zipfile.ZipFile(it["local"]) as z:
            data = z.read(it["member"])
        if len(data) < 10000:
            return None, 0, "tiny"
        with open(tmp, "wb") as f:
            f.write(data)
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "format=duration", "-of", "csv=p=0", tmp],
                           capture_output=True, text=True, timeout=30)
        dur = float(r.stdout.strip() or 0)
        if os.path.exists(fp) and os.path.getsize(fp) > 2000:
            return fp, dur, None
        fps = 4.0 / dur if dur > 0 else 0.4
        vf = ("fps=%.4f,scale=192:192:force_original_aspect_ratio=increase,"
              "crop=192:192,tile=2x2:nb_frames=4" % fps)
        subprocess.run(["nice", "-n", "10", "ffmpeg", "-v", "error",
                        "-threads", "1", "-i", tmp, "-vf", vf,
                        "-frames:v", "1", "-q:v", "6", "-y", fp],
                       capture_output=True, timeout=90)
        if os.path.exists(fp) and os.path.getsize(fp) > 2000:
            chown_apphub(fp)
            return fp, dur, None
        return None, dur, "no_tile"
    except Exception as e:
        return None, 0, str(e)[:120]
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def call_model(prompt, fp, relay_tok):
    img = base64.b64encode(open(fp, "rb").read()).decode()
    payload = {"model": MODEL, "stream": False,
               "messages": [{"role": "user", "content": [
                   {"type": "text", "text": prompt},
                   {"type": "image_url", "image_url": {
                       "url": "data:image/jpeg;base64," + img}}]}]}
    req = urllib.request.Request(
        RELAY, data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Authorization": "Bearer " + relay_tok,
                 "Content-Type": "application/json"})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                obj = json.load(r)
            break
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(20 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last = e
            if attempt < 2:
                time.sleep(15 * (attempt + 1))
                continue
            raise
    text = obj["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", text, re.S)
    out = json.loads(m.group(0)) if m else {}
    out["_usage"] = obj.get("usage") or {}
    out["_model"] = MODEL
    return out


def tag_items(todo, scales):
    relay_tok = load_json(
        "/srv/apirelay/data/credentials.json", {}).get("relay_token") or ""
    if not relay_tok:
        log("relay token missing; abort tagging")
        return 0, len(todo), 0
    done = fail = tokens = 0

    def work(it):
        fp, dur, err = tile_and_dur(it)
        if not fp:
            return it, None, err
        try:
            out = call_model(SCALE_PROMPT.format(
                title=it["title"][:120], dur=round(dur)), fp, relay_tok)
            if not all(out.get(d) for d in DIMS):
                return it, None, "bad_json"
            out["title"] = it["title"]
            return it, out, None
        except Exception as e:
            return it, None, str(e)[:160]

    # tile extraction is CPU-heavy on the weak box; model calls are
    # API-wait. Combined pool of 4 bounds ffmpeg to <=4 at once.
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        for it, lab, err in ex.map(work, todo):
            if lab:
                scales[it["zid"]] = lab
                done += 1
                tokens += (lab.get("_usage") or {}).get(
                    "prompt_tokens", 0)
            else:
                fail += 1
                log("FAIL", it["zid"], err)
            if (done + fail) % 25 == 0:
                save_json(SCALES, scales)
                log("tag progress %d/%d fail %d prompt_tokens %d"
                    % (done + fail, len(todo), fail, tokens))
            if tokens > PROMPT_TOKEN_CAP:
                log("PROMPT TOKEN CAP STOP", tokens)
                break
    save_json(SCALES, scales)
    return done, fail, tokens


def prune_tiles(items):
    keep = {it["zid"].replace(":", "_") + ".jpg" for it in items}
    try:
        for name in os.listdir(TILES):
            if name.endswith(".jpg") and name not in keep:
                os.unlink(os.path.join(TILES, name))
    except OSError:
        pass


def main():
    dry = "--dry-run" in sys.argv
    os.makedirs(REC, exist_ok=True)
    lock_f = open(LOCK, "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another auto_tag run holds the lock; exit")
        return 0
    chown_apphub(LOCK)

    batch, items = batch_items()
    seen = seen_zids()
    unseen = [it for it in items if it["zid"] not in seen]
    scales = load_json(SCALES, {})
    todo = [it for it in items if it["zid"] not in scales]
    log("batch_id=%s items=%d unseen=%d scored_cached=%d todo=%d dry=%s"
        % (batch.get("batch_id"), len(items), len(unseen),
           len(items) - len(todo), len(todo), dry))
    if dry:
        return 0

    if items and not unseen:
        got = rotate_and_verify(batch.get("batch_id"))
        if not got:
            return 0
        batch, items = got
        todo = [it for it in items if it["zid"] not in scales]
        log("after rotation todo=%d" % len(todo))

    if not todo:
        prune_tiles(items)
        log("nothing to tag")
        return 0

    state = load_json(STATE, {})
    if state.get("reminded_batch") != batch.get("batch_id"):
        est = len(todo) * EST_PROMPT_PER_ITEM
        body = ("feed 新批次打标提醒:batch %s,待打标 %d 条,"
                "模型 %s,预计 prompt 约 %.2fM token。提醒后开始处理。"
                % (batch.get("batch_id"), len(todo), MODEL, est / 1e6))
        try:
            code = send_ntfy("vidlib feed auto-tag", body)
            log("reminder sent ntfy HTTP", code)
        except Exception as e:
            log("reminder failed, defer tagging:", str(e)[:120])
            return 0
        state["reminded_batch"] = batch.get("batch_id")
        state["reminded_at"] = int(time.time())
        save_json(STATE, state)

    t0 = time.time()
    done, fail, tokens = tag_items(todo, scales)
    prune_tiles(items)
    log("tag done=%d fail=%d prompt_tokens=%d elapsed=%ds scales_total=%d"
        % (done, fail, tokens, round(time.time() - t0), len(scales)))
    state.update({"last_batch": batch.get("batch_id"),
                  "last_done": done, "last_fail": fail,
                  "last_prompt_tokens": tokens,
                  "last_finished_at": int(time.time())})
    save_json(STATE, state)
    try:
        send_ntfy("vidlib feed auto-tag done",
                  "feed 打标完成:batch %s 成功 %d 失败 %d,"
                  "prompt %d token,模型 %s。"
                  % (batch.get("batch_id"), done, fail, tokens, MODEL))
    except Exception as e:
        log("done-notify failed", str(e)[:100])
    return 0


if __name__ == "__main__":
    sys.exit(main())
