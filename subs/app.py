#!/usr/bin/env python3
"""subs: subscription renewal manager (Panel web project, slug subs).

Reimplementation of the easysub UI core WITHOUT its auth / multi-user /
i18n / PWA overhead. The Panel gate is the only auth; this app does no
login of its own and never stores a credential in code or the DB.

Data: <DATA_DIR>/subs.db (sqlite3, stdlib only besides Flask).
Channel secrets (Feishu webhook): <DATA_DIR>/credentials.json (0600).
Session secret: <DATA_DIR>/session_secret (0600), generated once.

Billing date math: add_cycle() clamps to the target month's last day,
but honours billing_anchor_day so a subscription started on the 31st
does not drift to the 30th/28th on later cycles.
"""
import calendar
import csv
import io
import json
import os
import secrets
import sqlite3
import urllib.request
from datetime import date, datetime, timedelta

from flask import (
    Flask, abort, flash, g, redirect, render_template,
    request, session, url_for, Response,
)
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
# The Panel /web/ proxy sends X-Forwarded-Prefix: /web/<slug>; honour it
# so url_for() builds correct /web/subs/... links.
app.wsgi_app = ProxyFix(app.wsgi_app, x_prefix=1)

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
SESSION_SECRET_PATH = os.path.join(DATA_DIR, "session_secret")


def _session_secret():
    try:
        with open(SESSION_SECRET_PATH, "r", encoding="utf-8") as f:
            s = f.read().strip()
            if len(s) >= 32:
                return s
    except OSError:
        pass
    s = secrets.token_hex(32)
    os.makedirs(DATA_DIR, exist_ok=True)
    fd = os.open(SESSION_SECRET_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(s)
    return s


app.secret_key = _session_secret()
# The Panel itself uses a cookie named "session"; a Flask app behind
# the /web/ proxy must NOT use that name or the two sessions collide
# (the app would overwrite the Panel login cookie). Use our own name.
app.config["SESSION_COOKIE_NAME"] = "subs_session"
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

CATEGORIES = ["VPS/\u670d\u52a1\u5668", "\u673a\u573a/\u4ee3\u7406", "\u4e91\u670d\u52a1", "AI/\u4f1a\u5458", "\u5176\u4ed6"]
PAYMENT_METHODS = ["\u4fe1\u7528\u5361", "PayPal", "\u652f\u4ed8\u5b9d", "\u5fae\u4fe1"]
CYCLE_MONTHS = {"monthly": 1, "quarterly": 3, "semiannual": 6, "yearly": 12}
CYCLE_LABEL = {"monthly": "\u6bcf\u6708", "quarterly": "\u6bcf\u5b63\u5ea6", "semiannual": "\u6bcf\u534a\u5e74", "yearly": "\u6bcf\u5e74"}
BILLING_LABEL = {"recurring": "\u5faa\u73af", "one_time": "\u4e00\u6b21\u6027"}


# ---------------------------------------------------------------- db ----
def get_db():
    if "db" not in g:
        os.makedirs(DATA_DIR, exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL, plan TEXT DEFAULT '', icon TEXT DEFAULT '',
            url TEXT DEFAULT '', remark TEXT DEFAULT '', notes TEXT DEFAULT '',
            amount REAL NOT NULL DEFAULT 0, currency TEXT DEFAULT 'USD',
            billing_type TEXT DEFAULT 'recurring',
            cycle TEXT DEFAULT 'yearly', cycle_count INTEGER DEFAULT 1,
            start_date TEXT DEFAULT '', next_renewal_date TEXT DEFAULT '',
            billing_anchor_day INTEGER,
            trial_end TEXT DEFAULT '', cancel_by TEXT DEFAULT '',
            card_last4 TEXT DEFAULT '', card_expiry TEXT DEFAULT '',
            remind_days_before TEXT DEFAULT '7,6,5,4,3,2,1',
            category_id INTEGER, payment_method_id INTEGER,
            is_active INTEGER DEFAULT 1, auto_renew INTEGER DEFAULT 1,
            sort INTEGER DEFAULT 0,
            item_type TEXT DEFAULT 'sub',
            balance REAL,
            balance_unit TEXT DEFAULT '',
            monthly_consumption REAL
        );
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE, sort INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS payment_methods (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE, sort INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT
        );
        CREATE TABLE IF NOT EXISTS notification_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subscription_id INTEGER, kind TEXT, message TEXT,
            status TEXT, created_at TEXT
        );
    """)
    # Migration: quota columns on pre-existing databases (CREATE TABLE above
    # only covers fresh ones).
    _cols = {r[1] for r in db.execute("PRAGMA table_info(subscriptions)")}
    for _col, _ddl in [
        ("item_type", "TEXT DEFAULT 'sub'"),
        ("balance", "REAL"),
        ("balance_unit", "TEXT DEFAULT ''"),
        ("monthly_consumption", "REAL"),
    ]:
        if _col not in _cols:
            db.execute("ALTER TABLE subscriptions ADD COLUMN %s %s" % (_col, _ddl))
    for i, name in enumerate(CATEGORIES):
        db.execute("INSERT OR IGNORE INTO categories (name, sort) VALUES (?, ?)", (name, i))
    for i, name in enumerate(PAYMENT_METHODS):
        db.execute("INSERT OR IGNORE INTO payment_methods (name, sort) VALUES (?, ?)", (name, i))
    db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('base_currency', 'USD')")
    db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('remind_days_before', '7,6,5,4,3,2,1')")
    db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('notify_email', '')")
    row = db.execute("SELECT value FROM settings WHERE key='ics_token'").fetchone()
    if not row or not row[0]:
        db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('ics_token', ?)",
            (secrets.token_urlsafe(24),),
        )
    db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('feishu_webhook', '')")
    db.commit()
    _seed(db)


def _cat_id(db, name):
    row = db.execute("SELECT id FROM categories WHERE name=?", (name,)).fetchone()
    return row[0] if row else None


def _seed(db):
    """Seed only the two subscriptions whose dates are confirmed."""
    shock_cat = _cat_id(db, "VPS/\u670d\u52a1\u5668")
    gcp_cat = _cat_id(db, "\u4e91\u670d\u52a1")
    db.execute(
        """INSERT OR IGNORE INTO subscriptions
           (name, plan, amount, currency, billing_type, cycle, cycle_count,
            start_date, next_renewal_date, billing_anchor_day,
            category_id, remark, is_active, auto_renew)
           SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
           WHERE NOT EXISTS (SELECT 1 FROM subscriptions WHERE name=?)""",
        ("Shock Hosting", "SSD-KVM-2GB", 20, "USD", "recurring", "yearly", 1,
         "2026-11-09", "2027-11-09", 9, shock_cat,
         "\u5e74\u4ed8 $20\uff0c\u7eed\u8d39\u4ef7\u5df2\u786e\u8ba4", 1, 1, "Shock Hosting"),
    )
    db.execute(
        """INSERT OR IGNORE INTO subscriptions
           (name, plan, amount, currency, billing_type,
            trial_end, category_id, remark, is_active, auto_renew)
           SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
           WHERE NOT EXISTS (SELECT 1 FROM subscriptions WHERE name=?)""",
        ("GCP \u514d\u8d39\u8bd5\u7528", "Trial $300 credit", 0, "USD", "one_time",
         "2027-01-26", gcp_cat,
         "\u8bd5\u7528\u671f\u7ed3\u675f 2027-01-26\uff0cVertex API \u7ee7\u7eed\u7528\uff1b\u4e0d\u5efa\u514d\u8d39 VM\uff08\u5df2\u51b3\u5b9a\uff09",
         1, 1, "GCP \u514d\u8d39\u8bd5\u7528"),
    )
    db.commit()


_DB_READY = False


@app.before_request
def _ensure_db():
    global _DB_READY
    if not _DB_READY:
        init_db()
        _DB_READY = True


# ------------------------------------------------------- date math ----
def _parse_date(s):
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def add_cycle(d, cycle, count=1, anchor_day=None):
    months = CYCLE_MONTHS.get(cycle, 12) * max(1, int(count or 1))
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    last = calendar.monthrange(y, m)[1]
    if anchor_day:
        day = min(int(anchor_day), last)
    else:
        day = min(d.day, last)
    return date(y, m, day)


def compute_next_renewal(start, cycle, count, anchor_day, today):
    if start is None:
        return None
    if start >= today:
        return start
    nxt = start
    for _ in range(1200):
        nxt = add_cycle(nxt, cycle, count, anchor_day)
        if nxt >= today:
            return nxt
    return nxt


def quota_expiry(balance, monthly_consumption, today=None):
    """Date a quota balance runs out: today + (balance / monthly) months.

    Fractional months use 30.44 days/month (average). Returns None when the
    inputs are missing or non-positive, i.e. no expiry can be computed.
    """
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


def monthly_equiv(amount, cycle):
    return (amount or 0) / CYCLE_MONTHS.get(cycle, 12)


# ------------------------------------------------------- helpers ----
def get_setting(key, default=""):
    row = get_db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row and row[0] is not None else default


def load_creds():
    try:
        with open(CREDS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_creds(creds):
    os.makedirs(DATA_DIR, exist_ok=True)
    fd = os.open(CREDS_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(creds, f)


def feishu_send(webhook, text):
    payload = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
    req = urllib.request.Request(
        webhook, data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    return data.get("code") == 0


RELAY_URL = "http://127.0.0.1:18500/send"


def mail_send(to, subject, text):
    """Send one plain-text email via the local alert-relay (mailapi first,
    Resend fallback). Returns (ok, via); via is mailapi / resend / unknown.
    Raises ValueError when the mailapi token is not configured."""
    token = load_creds().get("mailapi_token", "") or ""
    if not token:
        raise ValueError("mailapi token not configured")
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


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    return session["csrf_token"]


def check_csrf():
    tok = request.form.get("csrf_token", "")
    if not tok or tok != session.get("csrf_token"):
        abort(400, "CSRF token \u65e0\u6548")


app.jinja_env.globals["csrf_token"] = csrf_token
app.jinja_env.globals["cycle_label"] = CYCLE_LABEL


def _effective_date(row):
    """The date that drives reminders / timeline for one subscription."""
    d = _parse_date(row["next_renewal_date"])
    if d is None and row["billing_type"] == "one_time":
        d = _parse_date(row["trial_end"]) or _parse_date(row["cancel_by"])
    return d


def load_subs():
    today = date.today()
    db = get_db()
    rows = db.execute(
        """SELECT s.*, c.name AS category_name, p.name AS payment_name
           FROM subscriptions s
           LEFT JOIN categories c ON c.id = s.category_id
           LEFT JOIN payment_methods p ON p.id = s.payment_method_id
           ORDER BY s.sort ASC, s.next_renewal_date ASC, s.id ASC"""
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        eff = _effective_date(r)
        # Quota items: expiry is recomputed from the live balance on every
        # display, so editing the balance moves the expiry automatically.
        if d.get("item_type") == "quota" or r["billing_type"] == "quota":
            qexp = quota_expiry(d.get("balance"), d.get("monthly_consumption"), today)
            if qexp is not None:
                eff = qexp
                d["next_renewal_date"] = qexp.isoformat()
        # A stored next_renewal_date in the past is recomputed, not trusted.
        if r["billing_type"] == "recurring" and r["next_renewal_date"]:
            stored = _parse_date(r["next_renewal_date"])
            if stored is not None and stored < today:
                start = _parse_date(r["start_date"])
                recomputed = compute_next_renewal(
                    start, r["cycle"], r["cycle_count"], r["billing_anchor_day"], today
                )
                if recomputed is not None:
                    eff = recomputed
                    d["next_renewal_date"] = recomputed.isoformat()
        d["eff_date"] = eff
        d["days_left"] = (eff - today).days if eff else None
        d["category_name"] = r["category_name"] or "\u5176\u4ed6"
        d["payment_name"] = r["payment_name"] or ""
        out.append(d)
    return out


def _form_fields(form):
    def _int(name, default=0):
        try:
            return int(form.get(name, "") or default)
        except ValueError:
            return default

    def _float(name, default=0.0):
        try:
            return float(form.get(name, "") or default)
        except ValueError:
            return default

    def _float_or_none(name):
        v = (form.get(name) or "").strip()
        if not v:
            return None
        try:
            return float(v)
        except ValueError:
            return None

    start = (form.get("start_date") or "").strip()
    anchor = _int("billing_anchor_day", 0) or None
    if not anchor and start:
        parsed = _parse_date(start)
        anchor = parsed.day if parsed else None
    return {
        "name": (form.get("name") or "").strip(),
        "plan": (form.get("plan") or "").strip(),
        "amount": _float("amount", 0),
        "currency": (form.get("currency") or "USD").strip().upper() or "USD",
        "billing_type": form.get("billing_type") or "recurring",
        "cycle": form.get("cycle") or "yearly",
        "cycle_count": max(1, _int("cycle_count", 1)),
        "start_date": start,
        "next_renewal_date": (form.get("next_renewal_date") or "").strip(),
        "billing_anchor_day": anchor,
        "trial_end": (form.get("trial_end") or "").strip(),
        "cancel_by": (form.get("cancel_by") or "").strip(),
        "card_last4": (form.get("card_last4") or "").strip()[:4],
        "card_expiry": (form.get("card_expiry") or "").strip(),
        "remind_days_before": (form.get("remind_days_before") or "7,6,5,4,3,2,1").strip(),
        "category_id": _int("category_id", 0) or None,
        "payment_method_id": _int("payment_method_id", 0) or None,
        "remark": (form.get("remark") or "").strip(),
        "notes": (form.get("notes") or "").strip(),
        "is_active": 1 if form.get("is_active") else 0,
        "auto_renew": 1 if form.get("auto_renew") else 0,
        "item_type": (form.get("item_type") or ("quota" if form.get("billing_type") == "quota" else "sub")).strip(),
        "balance": _float_or_none("balance"),
        "balance_unit": (form.get("balance_unit") or "").strip(),
        "monthly_consumption": _float_or_none("monthly_consumption"),
    }


# ------------------------------------------------------- routes ----
@app.route("/")
def dashboard():
    today = date.today()
    subs = [s for s in load_subs() if s["is_active"]]
    expired = [s for s in subs if s["days_left"] is not None and s["days_left"] < 0]
    soon = [s for s in subs if s["days_left"] is not None and 0 <= s["days_left"] <= 7]
    normal = [s for s in subs if s["days_left"] is None or s["days_left"] > 7]
    timeline = sorted(
        [s for s in subs if s["days_left"] is not None and 0 <= s["days_left"] <= 30],
        key=lambda s: s["eff_date"],
    )
    monthly = sum(
        monthly_equiv(s["amount"], s["cycle"])
        for s in subs if s["billing_type"] == "recurring"
    )
    base = get_setting("base_currency", "USD")
    cat_counts = {}
    for s in subs:
        cat_counts[s["category_name"]] = cat_counts.get(s["category_name"], 0) + 1
    upcoming = sorted(
        [s for s in subs if s["days_left"] is not None and s["days_left"] >= 0],
        key=lambda s: s["eff_date"],
    )[:10]
    return render_template(
        "dashboard.html", today=today, expired=expired, soon=soon, normal=normal,
        timeline=timeline, monthly=monthly, annual=monthly * 12, base=base,
        cat_counts=cat_counts, upcoming=upcoming, total=len(subs),
    )


@app.route("/subscriptions")
def sub_list():
    f = request.args.get("filter", "all")
    subs = load_subs()
    if f == "active":
        subs = [s for s in subs if s["is_active"]]
    elif f == "expired":
        subs = [s for s in subs if s["days_left"] is not None and s["days_left"] < 0]
    elif f == "soon":
        subs = [s for s in subs if s["days_left"] is not None and 0 <= s["days_left"] <= 7]
    subs.sort(key=lambda s: (s["eff_date"] is None, s["eff_date"] or date.max))
    grouped = {}
    for s in subs:
        grouped.setdefault(s["category_name"], []).append(s)
    return render_template("list.html", grouped=grouped, filter=f, count=len(subs))


@app.route("/subscriptions/new", methods=["GET", "POST"])
@app.route("/subscriptions/<int:sid>/edit", methods=["GET", "POST"])
def sub_form(sid=None):
    db = get_db()
    cats = db.execute("SELECT id, name FROM categories ORDER BY sort, id").fetchall()
    pays = db.execute("SELECT id, name FROM payment_methods ORDER BY sort, id").fetchall()
    sub = None
    if sid is not None:
        row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
        if row is None:
            abort(404)
        sub = dict(row)
    if request.method == "POST":
        check_csrf()
        fields = _form_fields(request.form)
        errors = []
        if not fields["name"]:
            errors.append("\u540d\u79f0\u4e0d\u80fd\u4e3a\u7a7a")
        if fields["amount"] is None or fields["amount"] < 0:
            errors.append("\u91d1\u989d\u65e0\u6548")
        if fields["billing_type"] == "recurring" and not fields["next_renewal_date"]:
            errors.append("\u5faa\u73af\u8ba2\u9605\u9700\u8981\u4e0b\u6b21\u7eed\u8d39\u65e5")
        if fields["billing_type"] == "one_time" and not fields["trial_end"] and not fields["next_renewal_date"]:
            errors.append("\u4e00\u6b21\u6027\u9879\u76ee\u9700\u8981\u8bd5\u7528\u622a\u6b62\u65e5\u6216\u7eed\u8d39\u65e5")
        if fields["billing_type"] == "quota":
            if not fields["balance"] or fields["balance"] <= 0:
                errors.append("\u989d\u5ea6\u9879\u76ee\u9700\u8981\u5269\u4f59\u989d\u5ea6")
            if not fields["monthly_consumption"] or fields["monthly_consumption"] <= 0:
                errors.append("\u989d\u5ea6\u9879\u76ee\u9700\u8981\u6bcf\u6708\u6d88\u8017")
        if errors:
            flash("\uff1b".join(errors))
            return render_template("form.html", sub=dict(sub or {}, **fields), cats=cats, pays=pays, is_new=sid is None)
        if fields["billing_type"] == "quota":
            fields["item_type"] = "quota"
            qexp = quota_expiry(fields["balance"], fields["monthly_consumption"], date.today())
            if qexp is not None:
                fields["next_renewal_date"] = qexp.isoformat()
        if sid is None:
            cols = ", ".join(fields.keys())
            placeholders = ", ".join(["?"] * len(fields))
            db.execute(
                "INSERT INTO subscriptions (%s) VALUES (%s)" % (cols, placeholders),
                list(fields.values()),
            )
            flash("\u5df2\u6dfb\u52a0\u300c%s\u300d" % fields["name"])
        else:
            sets = ", ".join("%s=?" % k for k in fields.keys())
            db.execute(
                "UPDATE subscriptions SET %s WHERE id=?" % sets,
                list(fields.values()) + [sid],
            )
            flash("\u5df2\u4fdd\u5b58\u300c%s\u300d" % fields["name"])
        db.commit()
        return redirect(url_for("sub_list"))
    return render_template("form.html", sub=sub, cats=cats, pays=pays, is_new=sid is None)


@app.route("/subscriptions/<int:sid>/renew", methods=["POST"])
def sub_renew(sid):
    check_csrf()
    db = get_db()
    row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
    if row is None:
        abort(404)
    if row["billing_type"] != "recurring":
        if row["billing_type"] == "quota":
            flash("\u989d\u5ea6\u9879\u76ee\u4e0d\u9700\u8981\u7eed\u8d39\uff0c\u6539\u4f59\u989d\u5373\u53ef")
        else:
            flash("\u4e00\u6b21\u6027\u9879\u76ee\u4e0d\u9700\u8981\u7eed\u8d39")
        return redirect(url_for("sub_list"))
    today = date.today()
    mode = request.form.get("mode", "due")
    if mode == "today":
        base = today
    else:
        base = _parse_date(row["next_renewal_date"]) or today
    nxt = add_cycle(base, row["cycle"], row["cycle_count"], row["billing_anchor_day"])
    if mode == "due" and nxt < today:
        nxt = compute_next_renewal(nxt, row["cycle"], row["cycle_count"], row["billing_anchor_day"], today)
    db.execute(
        "UPDATE subscriptions SET next_renewal_date=? WHERE id=?",
        (nxt.isoformat(), sid),
    )
    db.commit()
    flash("\u300c%s\u300d\u5df2\u7eed\u8d39\uff0c\u4e0b\u6b21 %s" % (row["name"], nxt.isoformat()))
    return redirect(url_for("sub_list"))


@app.route("/subscriptions/<int:sid>/delete", methods=["POST"])
def sub_delete(sid):
    check_csrf()
    db = get_db()
    row = db.execute("SELECT name FROM subscriptions WHERE id=?", (sid,)).fetchone()
    if row is None:
        abort(404)
    db.execute("DELETE FROM subscriptions WHERE id=?", (sid,))
    db.commit()
    flash("\u5df2\u5220\u9664\u300c%s\u300d" % row["name"])
    return redirect(url_for("sub_list"))


@app.route("/calendar")
def calendar_page():
    today = date.today()
    subs = [s for s in load_subs() if s["is_active"] and s["eff_date"]]
    # This month + next month, grouped by day.
    months = []
    y, m = today.year, today.month
    for _ in range(2):
        first = date(y, m, 1)
        if m == 12:
            nxt = date(y + 1, 1, 1)
        else:
            nxt = date(y, m + 1, 1)
        days = {}
        for s in subs:
            if first <= s["eff_date"] < nxt:
                days.setdefault(s["eff_date"], []).append(s)
        months.append({"label": "%d\u5e74%d\u6708" % (y, m), "days": sorted(days.items())})
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
    return render_template("calendar.html", months=months, today=today)


@app.route("/calendar.ics")
def calendar_ics():
    token = request.args.get("token", "")
    real = get_setting("ics_token")
    if not token or not real or token != real:
        abort(403)
    subs = [s for s in load_subs() if s["is_active"] and s["eff_date"]]
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//subs//Subscription Renewals//EN",
        "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
    ]
    for s in subs:
        d = s["eff_date"]
        summary = "%s %s%s%s" % (
            s["name"],
            s["amount"],
            s["currency"],
            (" (%s)" % s["plan"]) if s["plan"] else "",
        )
        lines += [
            "BEGIN:VEVENT",
            "UID:subs-%d@zin7" % s["id"],
            "DTSTAMP:%sT000000Z" % date.today().strftime("%Y%m%d"),
            "DTSTART;VALUE=DATE:%s" % d.strftime("%Y%m%d"),
            "SUMMARY:%s" % summary.replace(",", "\\,").replace(";", "\\;"),
            "DESCRIPTION:%s" % (s["remark"] or "").replace(",", "\\,").replace(";", "\\;").replace("\n", "\\n"),
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    body = "\r\n".join(lines) + "\r\n"
    return Response(body, mimetype="text/calendar",
                    headers={"Content-Disposition": "attachment; filename=subs.ics"})


@app.route("/reports")
def reports():
    subs = [s for s in load_subs() if s["is_active"]]
    by_cat = {}
    for s in subs:
        e = by_cat.setdefault(s["category_name"], {"count": 0, "monthly": 0.0, "annual": 0.0})
        e["count"] += 1
        if s["billing_type"] == "recurring":
            me = monthly_equiv(s["amount"], s["cycle"])
            e["monthly"] += me
            e["annual"] += me * 12
    # Renewals per month for the next 12 months.
    today = date.today()
    by_month = {}
    for s in subs:
        if s["billing_type"] != "recurring" or not s["eff_date"]:
            continue
        d = s["eff_date"]
        for _ in range(12):
            key = "%d-%02d" % (d.year, d.month)
            e = by_month.setdefault(key, {"count": 0, "amount": 0.0})
            e["count"] += 1
            e["amount"] += s["amount"]
            d = add_cycle(d, s["cycle"], s["cycle_count"], s["billing_anchor_day"])
            if (d - today).days > 365:
                break
    return render_template(
        "reports.html", by_cat=by_cat, by_month=sorted(by_month.items()),
        base=get_setting("base_currency", "USD"),
    )


@app.route("/reports/export.csv")
def reports_csv():
    subs = load_subs()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "plan", "amount", "currency", "cycle", "next_renewal_date",
                "category", "payment_method", "remark"])
    for s in subs:
        w.writerow([s["name"], s["plan"], s["amount"], s["currency"], s["cycle"],
                    s["next_renewal_date"], s["category_name"], s["payment_name"], s["remark"]])
    return Response(
        buf.getvalue(), mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=subs.csv"},
    )


@app.route("/settings", methods=["GET", "POST"])
def settings():
    db = get_db()
    if request.method == "POST":
        check_csrf()
        base = (request.form.get("base_currency") or "USD").strip().upper() or "USD"
        remind = (request.form.get("remind_days_before") or "7,6,5,4,3,2,1").strip()
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('base_currency', ?)", (base,))
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('remind_days_before', ?)", (remind,))
        notify = (request.form.get("notify_email") or "").strip()
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('notify_email', ?)", (notify,))
        webhook = (request.form.get("feishu_webhook") or "").strip()
        creds = load_creds()
        if webhook:
            creds["feishu_webhook"] = webhook
            save_creds(creds)
        elif request.form.get("clear_webhook"):
            creds.pop("feishu_webhook", None)
            save_creds(creds)
        db.commit()
        flash("\u8bbe\u7f6e\u5df2\u4fdd\u5b58")
        return redirect(url_for("settings"))
    webhook = load_creds().get("feishu_webhook", "")
    masked = ""
    if webhook:
        masked = webhook[:12] + "..." + webhook[-6:] if len(webhook) > 20 else "******"
    ics_token = get_setting("ics_token")
    ics_url = request.host_url.rstrip("/") + "/web/subs/calendar.ics?token=" + ics_token
    logs = db.execute(
        "SELECT * FROM notification_log ORDER BY id DESC LIMIT 20"
    ).fetchall()
    return render_template(
        "settings.html",
        base=get_setting("base_currency", "USD"),
        remind=get_setting("remind_days_before", "7,6,5,4,3,2,1"),
        webhook_masked=masked, webhook_set=bool(webhook),
        notify_email=get_setting("notify_email", ""),
        mail_configured=bool(load_creds().get("mailapi_token")),
        ics_url=ics_url, logs=logs,
    )


@app.route("/settings/test", methods=["POST"])
def settings_test():
    check_csrf()
    db = get_db()
    webhook = load_creds().get("feishu_webhook", "")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not webhook:
        db.execute(
            "INSERT INTO notification_log (subscription_id, kind, message, status, created_at) "
            "VALUES (NULL, 'test', ?, 'no_webhook', ?)",
            ("\u6d4b\u8bd5\u6d88\u606f\uff08\u672a\u914d\u7f6e webhook\uff09", now),
        )
        db.commit()
        flash("\u672a\u914d\u7f6e\u98de\u4e66 webhook\uff0c\u5df2\u8bb0\u5f55\u65e5\u5fd7")
        return redirect(url_for("settings"))
    try:
        ok = feishu_send(webhook, "\u8ba2\u9605\u7ba1\u7406\u6d4b\u8bd5\u6d88\u606f\uff1a\u63d0\u9192\u901a\u9053\u5de5\u4f5c\u6b63\u5e38\u3002")
        status = "ok" if ok else "failed"
    except Exception as e:
        status = "failed: %s" % str(e)[:80]
    db.execute(
        "INSERT INTO notification_log (subscription_id, kind, message, status, created_at) "
        "VALUES (NULL, 'test', ?, ?, ?)",
        ("\u6d4b\u8bd5\u6d88\u606f", status, now),
    )
    db.commit()
    flash("\u6d4b\u8bd5\u6d88\u606f\u53d1\u9001\u7ed3\u679c\uff1a%s" % status)
    return redirect(url_for("settings"))


@app.route("/settings/test-email", methods=["POST"])
def settings_test_email():
    check_csrf()
    db = get_db()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    to = get_setting("notify_email", "")
    if not load_creds().get("mailapi_token"):
        db.execute(
            "INSERT INTO notification_log (subscription_id, kind, message, status, created_at) "
            "VALUES (NULL, 'test', ?, 'no_mail_token', ?)",
            ("测试邮件（未配置邮件令牌）", now),
        )
        db.commit()
        flash("未配置邮件令牌，已记录日志")
        return redirect(url_for("settings"))
    try:
        ok, via = mail_send(to, "订阅管理测试邮件",
                            "这是一封来自订阅管理的测试邮件：邮件提醒通道工作正常。")
        status = ("ok via " + via) if ok else ("failed via " + via)
    except Exception as e:
        status = "failed: %s" % str(e)[:80]
    db.execute(
        "INSERT INTO notification_log (subscription_id, kind, message, status, created_at) "
        "VALUES (NULL, 'test', ?, ?, ?)",
        ("测试邮件 → %s" % to, status, now),
    )
    db.commit()
    flash("测试邮件发送结果：%s" % status)
    return redirect(url_for("settings"))


@app.route("/health")
def health():
    return {"ok": True}


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "0") or 0))
