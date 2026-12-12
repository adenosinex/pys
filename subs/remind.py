#!/usr/bin/env python3
"""subs daily reminder scan (standalone; run by the subs-remind systemd timer).

Finds subscriptions whose next renewal (or trial_end / cancel_by /
card_expiry) falls within the configured remind window, posts one short
message per due subscription to the Feishu webhook (if configured), and
writes a row to notification_log. Idempotent: the same subscription +
kind is not notified twice on the same calendar day (checked against
notification_log). No webhook configured -> log only, exit 0.
"""
import json
import os
import sqlite3
import urllib.request
from datetime import date, datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))


def _data_dir():
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    link = os.path.join(BASE, "data")
    if os.path.isdir(link):
        return link
    return os.path.join(BASE, ".runtime")


DATA_DIR = _data_dir()
DB_PATH = os.path.join(DATA_DIR, "subs.db")
CREDS_PATH = os.path.join(DATA_DIR, "credentials.json")


def _parse_date(s):
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def quota_expiry(balance, monthly_consumption, today=None):
    """Date a quota balance runs out: today + (balance / monthly) months."""
    if today is None:
        today = date.today()
    try:
        bal = float(balance)
        monthly = float(monthly_consumption)
    except (TypeError, ValueError):
        return None
    if bal <= 0 or monthly <= 0:
        return None
    days = round((bal / monthly) * 30.44)
    return today + timedelta(days=days)



def _setting(db, key, default=""):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row and row[0] is not None else default


def _feishu_send(webhook, text):
    payload = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
    req = urllib.request.Request(
        webhook, data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    return data.get("code") == 0


RELAY_URL = "http://127.0.0.1:18500/send"


def _mail_send(token, to, subject, text):
    """Send one plain-text email via the local alert-relay (mailapi first,
    Resend fallback). Returns (ok, via); via is mailapi / resend / unknown."""
    payload = json.dumps({
        "to": to, "from": "noreply@zin7.de",
        "subject": subject, "text": text,
    }).encode("utf-8")
    req = urllib.request.Request(
        RELAY_URL, data=payload,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        status = r.status
        body = r.read().decode("utf-8", "replace")
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    ok = 200 <= status < 300
    if data.get("queued") is True or status == 202:
        via = "mailapi"
    elif "id" in data:
        via = "resend"
    else:
        via = "unknown"
    return ok, via


def main():
    today = date.today()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today_s = today.isoformat()
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    try:
        remind_days = set()
        for part in _setting(db, "remind_days_before", "7,6,5,4,3,2,1").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                remind_days.add(int(part))
        try:
            with open(CREDS_PATH, "r", encoding="utf-8") as f:
                webhook = (json.load(f) or {}).get("feishu_webhook", "") or ""
        except (OSError, ValueError):
            webhook = ""

        rows = db.execute(
            "SELECT id, name, plan, amount, currency, billing_type, "
            "next_renewal_date, trial_end, cancel_by, card_last4, card_expiry, "
            "item_type, balance, balance_unit, monthly_consumption, remind_days_before "
            "FROM subscriptions WHERE is_active=1"
        ).fetchall()

        sent = 0
        skipped = 0
        logged_only = 0
        email_items = []
        for r in rows:
            eff = _parse_date(r["next_renewal_date"])
            kind = "renewal"
            label = None
            if eff is None and r["billing_type"] == "one_time":
                eff = _parse_date(r["trial_end"])
                kind = "trial_end"
            if eff is None:
                continue
            days = (eff - today).days
            # Quota items: expiry is recomputed from the live balance, and a
            # per-subscription remind window overrides the global one.
            row_days = remind_days
            _rd = ""
            try:
                _rd = (r["remind_days_before"] or "").strip()
            except (IndexError, KeyError):
                _rd = ""
            if _rd:
                _parsed = set()
                for _part in _rd.split(","):
                    _part = _part.strip()
                    if _part.lstrip("-").isdigit():
                        _parsed.add(int(_part))
                if _parsed:
                    row_days = _parsed
            _is_quota = False
            try:
                _is_quota = (r["item_type"] == "quota")
            except (IndexError, KeyError):
                _is_quota = False
            if (not _is_quota) and r["billing_type"] == "quota":
                _is_quota = True
            if _is_quota:
                _bal = None
                _mon = None
                try:
                    _bal = r["balance"]
                    _mon = r["monthly_consumption"]
                except (IndexError, KeyError):
                    pass
                qexp = quota_expiry(_bal, _mon, today)
                if qexp is not None:
                    eff = qexp
                    kind = "quota"
                    days = (eff - today).days
            # Renewal reminders fire on the configured day offsets; the
            # trial / cancel / card checks fire within 7 days.
            if kind in ("renewal", "quota"):
                if days < 0 or days not in row_days:
                    continue
                label = "额度耗尽" if kind == "quota" else "续费"
            else:
                if days < 0 or days > 7:
                    continue
                label = "\u8bd5\u7528\u7ed3\u675f"
            # Extra date checks (cancel_by / card_expiry within 7 days).
            extra = []
            for field, text in (("cancel_by", "\u53d6\u6d88\u622a\u6b62"), ("card_expiry", "\u5361\u7247\u5230\u671f")):
                d2 = _parse_date(r[field])
                if d2 is not None and 0 <= (d2 - today).days <= 7:
                    extra.append("%s %s" % (text, d2.isoformat()))
            if kind == "quota":
                _bal_s = ("%g" % r["balance"]) if r["balance"] is not None else "?"
                _unit = r["balance_unit"] or ""
                msg = "【订阅提醒】%s%s 余额 %s%s，%s %s，剩余 %d 天。" % (
                    r["name"],
                    (" (%s)" % r["plan"]) if r["plan"] else "",
                    _bal_s, _unit, label, eff.isoformat(), days,
                )
            else:
                msg = "【订阅提醒】%s%s %s%s，%s %s，剩余 %d 天。" % (
                    r["name"],
                    (" (%s)" % r["plan"]) if r["plan"] else "",
                    r["amount"], r["currency"], label, eff.isoformat(), days,
                )
            if extra:
                msg += "\u53e6\u5916\u6ce8\u610f\uff1a" + "\uff1b".join(extra) + "\u3002"
            # Idempotency: same subscription + kind already logged today?
            done = db.execute(
                "SELECT 1 FROM notification_log WHERE subscription_id=? AND kind=? "
                "AND substr(created_at, 1, 10)=? LIMIT 1",
                (r["id"], kind, today_s),
            ).fetchone()
            if done:
                skipped += 1
                continue
            email_items.append({
                "id": r["id"], "name": r["name"], "plan": r["plan"] or "",
                "label": label, "date": eff.isoformat(), "days": days,
                "is_quota": kind == "quota",
                "balance": r["balance"] if kind == "quota" else None,
                "balance_unit": r["balance_unit"] if kind == "quota" else "",
            })
            if webhook:
                try:
                    ok = _feishu_send(webhook, msg)
                    status = "ok" if ok else "failed"
                    sent += 1
                except Exception as e:
                    status = "failed: %s" % str(e)[:80]
            else:
                status = "no_webhook"
                logged_only += 1
            db.execute(
                "INSERT INTO notification_log (subscription_id, kind, message, status, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (r["id"], kind, msg, status, now),
            )
            db.commit()
        # One summary email per run (not one per subscription).
        if email_items:
            notify_email = _setting(db, "notify_email", "wq66@zin7.de").strip()
            token = ""
            try:
                with open(CREDS_PATH, "r", encoding="utf-8") as f:
                    token = (json.load(f) or {}).get("mailapi_token", "") or ""
            except (OSError, ValueError):
                token = ""
            if not notify_email:
                print("remind: email skipped (no notify_email)")
            elif not token:
                print("remind: email not configured (no mailapi token)")
            else:
                subject = "订阅提醒：%d 项即将到期" % len(email_items)
                lines = ["订阅管理提醒（%s）：" % today_s]
                for it in email_items:
                    if it.get("is_quota"):
                        _b = ("%g" % it["balance"]) if it.get("balance") is not None else "?"
                        lines.append("- %s%s：余额 %s%s，%s %s，剩余 %d 天" % (
                            it["name"],
                            (" (%s)" % it["plan"]) if it["plan"] else "",
                            _b, it.get("balance_unit", ""), it["label"], it["date"], it["days"],
                        ))
                    else:
                        lines.append("- %s%s：%s %s，剩余 %d 天" % (
                            it["name"],
                            (" (%s)" % it["plan"]) if it["plan"] else "",
                            it["label"], it["date"], it["days"],
                        ))
                lines.append("")
                lines.append("详情：https://pys.shoc.zin7.de/web/subs/")
                try:
                    ok, via = _mail_send(token, notify_email, subject, "\n".join(lines))
                    status = ("ok via " + via) if ok else ("failed via " + via)
                except Exception as e:
                    status = "failed: %s" % str(e)[:80]
                for it in email_items:
                    db.execute(
                        "INSERT INTO notification_log (subscription_id, kind, message, status, created_at) "
                        "VALUES (?, 'email', ?, ?, ?)",
                        (it["id"],
                         "邮件提醒：%s（%s，剩余 %d 天）" % (it["name"], it["date"], it["days"]),
                         status, now),
                    )
                db.commit()
                print("remind: email %s to %s (%d items)" % (status, notify_email, len(email_items)))
        print("remind: sent=%d skipped_today=%d logged_no_webhook=%d" % (sent, skipped, logged_only))
    finally:
        db.close()


if __name__ == "__main__":
    main()
