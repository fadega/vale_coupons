#!/usr/bin/env python3
"""Vale Community 20 coupon tracker.

A small web service (Python standard library only) backed by one SQLite file.
It serves the redeem page and a JSON API. Redeeming a code is a single atomic
database insert, so two cashiers can never both redeem the same code.

Run:   STAFF_PIN=1234 OWNER_PIN=9876 python3 server.py
Back up the database:   python3 server.py backup /path/to/backup.db
See README.md for settings and deployment.
"""
import argparse
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

BASE_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------- settings
def env(name, default=None):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


class Settings:
    def __init__(self):
        self.host = env("HOST", "0.0.0.0")
        self.port = int(env("PORT", "8080"))
        self.db_path = env("DB_PATH", str(BASE_DIR / "data" / "vale.db"))
        self.codes_csv = env("CODES_CSV", str(BASE_DIR / "codes.csv"))
        self.staff_pin = env("STAFF_PIN", "")
        self.owner_pin = env("OWNER_PIN", "")
        self.token_secret = env("TOKEN_SECRET", "")
        self.percent = int(env("PERCENT", "20"))
        self.start = env("START", "2026-12-02")
        self.expiry = env("EXPIRY", "2027-01-31")
        self.tz_name = env("TZ_NAME", "America/Edmonton")
        self.campaign = env("CAMPAIGN", "Community 20")
        self.terms = env("TERMS", "Food and drinks. One use per code. Not combinable with other offers. No cash value.")
        self.trust_proxy = env("TRUST_PROXY", "0") == "1"
        self.session_days = int(env("SESSION_DAYS", "14"))
        self.backup_dir = env("BACKUP_DIR", "")
        self.backup_keep = int(env("BACKUP_KEEP", "30"))
        self.backup_every_hours = int(env("BACKUP_EVERY_HOURS", "6"))

    def validate(self):
        problems = []
        for name, pin in (("STAFF_PIN", self.staff_pin), ("OWNER_PIN", self.owner_pin)):
            if len(pin) < 4:
                problems.append(f"{name} must be set and at least 4 characters")
        if self.staff_pin and self.staff_pin == self.owner_pin:
            problems.append("STAFF_PIN and OWNER_PIN must be different")
        if not (0 < self.percent <= 100):
            problems.append("PERCENT must be between 1 and 100")
        for name, d in (("START", self.start), ("EXPIRY", self.expiry)):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                problems.append(f"{name} must look like 2027-01-31")
        return problems

    @property
    def tz(self):
        if ZoneInfo is not None:
            try:
                return ZoneInfo(self.tz_name)
            except Exception:
                pass
        return timezone(timedelta(hours=-7))  # Edmonton standard time fallback


S = Settings()


# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS coupons(
  code TEXT PRIMARY KEY,
  norm TEXT NOT NULL UNIQUE,
  sent INTEGER NOT NULL DEFAULT 0,
  recipient TEXT NOT NULL DEFAULT '',
  channel TEXT NOT NULL DEFAULT '',
  sent_date TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS redemptions(
  id TEXT PRIMARY KEY,
  code TEXT NOT NULL REFERENCES coupons(code),
  at TEXT NOT NULL,
  cashier TEXT NOT NULL,
  bill_cents INTEGER NOT NULL,
  discount_cents INTEGER NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  idem_key TEXT UNIQUE,
  voided_at TEXT,
  voided_by TEXT,
  void_reason TEXT
);
-- At most one live (not voided) redemption per code. This is what makes redeeming race safe.
CREATE UNIQUE INDEX IF NOT EXISTS one_live_redemption ON redemptions(code) WHERE voided_at IS NULL;
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  role TEXT,
  action TEXT NOT NULL,
  code TEXT,
  detail TEXT
);
"""


def connect():
    Path(S.db_path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(S.db_path, timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=15000")
    return db


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def init_db():
    db = connect()
    db.executescript(SCHEMA)
    n = db.execute("SELECT COUNT(*) FROM coupons").fetchone()[0]
    seeded = 0
    if n == 0 and Path(S.codes_csv).exists():
        seeded = import_csv(db, S.codes_csv)
    db.close()
    return seeded


def import_csv(db, path):
    """Load codes (and optional recipient / sent_date) from a CSV. Existing codes are left alone."""
    count = 0
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            code = (row.get("code") or "").strip().upper()
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,39}", code):
                continue
            recipient = (row.get("recipient") or "").strip()[:80]
            sent_date = (row.get("sent_date") or "").strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", sent_date):
                sent_date = ""
            sent = 1 if (recipient or sent_date) else 0
            cur = db.execute(
                "INSERT OR IGNORE INTO coupons(code, norm, sent, recipient, sent_date, created_at) VALUES (?,?,?,?,?,?)",
                (code, norm(code), sent, recipient, sent_date, now_iso()),
            )
            count += cur.rowcount
    return count


def get_setting(db, key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(db, key, value):
    db.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def audit(db, role, action, code=None, detail=None):
    db.execute(
        "INSERT INTO audit(at, role, action, code, detail) VALUES (?,?,?,?,?)",
        (now_iso(), role, action, code, json.dumps(detail) if detail is not None else None),
    )


# ---------------------------------------------------------------- business rules
def discount_cents(bill_cents):
    """Percent of the bill, rounded half up to the cent, using whole numbers only."""
    return (bill_cents * S.percent + 50) // 100


def today_local():
    return datetime.now(S.tz).date().isoformat()


def validity():
    t = today_local()
    if t < S.start:
        return "notyet"
    if t > S.expiry:
        return "expired"
    return "ok"


def find_coupon(db, raw):
    n = norm(raw)
    if not n:
        return None
    row = db.execute("SELECT * FROM coupons WHERE norm=?", (n,)).fetchone()
    if row is None and "O" in n:  # a typed letter O for the digit zero
        row = db.execute("SELECT * FROM coupons WHERE norm=?", (n.replace("O", "0"),)).fetchone()
    return row


def live_redemption(db, code):
    return db.execute("SELECT * FROM redemptions WHERE code=? AND voided_at IS NULL", (code,)).fetchone()


def redemption_json(r):
    if r is None:
        return None
    return {
        "id": r["id"], "code": r["code"], "at": r["at"], "cashier": r["cashier"],
        "bill_cents": r["bill_cents"], "discount_cents": r["discount_cents"], "note": r["note"],
    }


def lookup(db, raw, role):
    c = find_coupon(db, raw)
    if c is None:
        return {"found": False}
    out = {
        "found": True, "code": c["code"], "sent": bool(c["sent"]), "recipient": c["recipient"],
        "percent": S.percent, "expiry": S.expiry, "start": S.start, "terms": S.terms,
    }
    r = live_redemption(db, c["code"])
    if r is not None:
        out["state"] = "used"
        out["redemption"] = redemption_json(r)
        return out
    v = validity()
    out["state"] = {"ok": "valid", "expired": "expired", "notyet": "notyet"}[v]
    return out


def redeem(db, role, raw_code, bill_cents, cashier, note, idem_key):
    """Atomic redeem. Returns a dict with ok True/False and a reason."""
    db.execute("BEGIN IMMEDIATE")
    try:
        c = find_coupon(db, raw_code)
        if c is None:
            db.execute("ROLLBACK")
            return {"ok": False, "reason": "notfound"}
        if idem_key:
            prior = db.execute("SELECT * FROM redemptions WHERE idem_key=?", (idem_key,)).fetchone()
            if prior is not None:
                db.execute("ROLLBACK")
                if prior["code"] == c["code"] and prior["voided_at"] is None:
                    return {"ok": True, "replayed": True, "code": c["code"], "redemption": redemption_json(prior)}
                return {"ok": False, "reason": "idempotency_conflict"}
        v = validity()
        if v != "ok":
            db.execute("ROLLBACK")
            return {"ok": False, "reason": v}
        rid = uuid.uuid4().hex
        try:
            db.execute(
                "INSERT INTO redemptions(id, code, at, cashier, bill_cents, discount_cents, note, idem_key) VALUES (?,?,?,?,?,?,?,?)",
                (rid, c["code"], now_iso(), cashier, bill_cents, discount_cents(bill_cents), note, idem_key or None),
            )
        except sqlite3.IntegrityError:
            existing = live_redemption(db, c["code"])
            db.execute("ROLLBACK")
            return {"ok": False, "reason": "used", "code": c["code"], "redemption": redemption_json(existing)}
        audit(db, role, "redeem", c["code"], {"cashier": cashier, "bill_cents": bill_cents, "discount_cents": discount_cents(bill_cents)})
        row = db.execute("SELECT * FROM redemptions WHERE id=?", (rid,)).fetchone()
        db.execute("COMMIT")
        return {"ok": True, "code": c["code"], "redemption": redemption_json(row)}
    except Exception:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def void_redemption(db, role, rid, by, reason):
    db.execute("BEGIN IMMEDIATE")
    try:
        r = db.execute("SELECT * FROM redemptions WHERE id=?", (rid,)).fetchone()
        if r is None or r["voided_at"] is not None:
            db.execute("ROLLBACK")
            return False
        db.execute("UPDATE redemptions SET voided_at=?, voided_by=?, void_reason=? WHERE id=?", (now_iso(), by, reason, rid))
        audit(db, role, "void", r["code"], {"by": by, "reason": reason, "id": rid})
        db.execute("COMMIT")
        return True
    except Exception:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


CHANNELS = {"", "Email", "WhatsApp", "Text", "In person", "School", "Other"}


def list_coupons(db):
    rows = db.execute(
        """SELECT c.code, c.sent, c.recipient, c.channel, c.sent_date,
                  r.id AS rid, r.at, r.cashier, r.bill_cents, r.discount_cents
           FROM coupons c LEFT JOIN redemptions r ON r.code=c.code AND r.voided_at IS NULL
           ORDER BY c.code"""
    ).fetchall()
    out = []
    for r in rows:
        state = "redeemed" if r["rid"] else ("sent" if r["sent"] else "unsent")
        out.append({
            "code": r["code"], "state": state, "recipient": r["recipient"], "channel": r["channel"],
            "sent_date": r["sent_date"], "redeemed_at": r["at"], "cashier": r["cashier"],
            "bill_cents": r["bill_cents"], "discount_cents": r["discount_cents"],
        })
    return out


def list_redemptions(db):
    rows = db.execute("SELECT * FROM redemptions WHERE voided_at IS NULL ORDER BY at DESC").fetchall()
    return [redemption_json(r) for r in rows]


def set_sent(db, role, codes, sent, recipient, channel, sent_date):
    """Mark one or many codes as given out (or not). All or nothing. Returns number changed, or None if a code is unknown."""
    if not sent:
        recipient, channel, sent_date = "", "", ""
    db.execute("BEGIN IMMEDIATE")
    try:
        found = []
        for raw in codes:
            c = find_coupon(db, raw)
            if c is None:
                db.execute("ROLLBACK")
                return None
            if c["code"] not in found:
                found.append(c["code"])
        for code in found:
            db.execute("UPDATE coupons SET sent=?, recipient=?, channel=?, sent_date=? WHERE code=?",
                       (1 if sent else 0, recipient, channel, sent_date, code))
        audit(db, role, "sent_update" if len(found) == 1 else "sent_bulk_update", found[0] if len(found) == 1 else None,
              {"sent": sent, "count": len(found)})
        db.execute("COMMIT")
        return len(found)
    except Exception:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def get_cashiers(db):
    try:
        names = json.loads(get_setting(db, "cashiers", "[]"))
    except ValueError:
        names = []
    return [n for n in names if isinstance(n, str)]


def clean_cashiers(raw):
    """Trim, drop blanks and duplicates (ignoring case). Returns a list, or None if invalid."""
    if not isinstance(raw, list) or len(raw) > 40:
        return None
    out, seen = [], set()
    for n in raw:
        if not isinstance(n, str):
            return None
        n = " ".join(n.split())
        if not n:
            continue
        if len(n) > 60:
            return None
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def export_csv(db):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["code", "status", "recipient", "channel", "sent_date", "redeemed_at_local", "cashier", "bill", "discount", "times_voided"])
    for c in list_coupons(db):
        voids = db.execute("SELECT COUNT(*) FROM redemptions WHERE code=? AND voided_at IS NOT NULL", (c["code"],)).fetchone()[0]
        local = ""
        if c["redeemed_at"]:
            local = datetime.strptime(c["redeemed_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(S.tz).strftime("%Y-%m-%d %H:%M")
        w.writerow([
            c["code"], c["state"], c["recipient"], c["channel"], c["sent_date"], local, c["cashier"] or "",
            f"{c['bill_cents'] / 100:.2f}" if c["bill_cents"] is not None else "",
            f"{c['discount_cents'] / 100:.2f}" if c["discount_cents"] is not None else "",
            voids,
        ])
    return buf.getvalue()


# ---------------------------------------------------------------- auth and rate limits
_secret_lock = threading.Lock()
_secret_cache = None


def secret():
    global _secret_cache
    if S.token_secret:
        return S.token_secret.encode()
    with _secret_lock:
        if _secret_cache is None:
            db = connect()
            row = db.execute("SELECT value FROM settings WHERE key='token_secret'").fetchone()
            if row is None:
                db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('token_secret', ?)", (secrets.token_hex(32),))
                row = db.execute("SELECT value FROM settings WHERE key='token_secret'").fetchone()
            _secret_cache = row["value"].encode()
            db.close()
        return _secret_cache


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


_valid_after = {}
_valid_after_lock = threading.Lock()


def valid_after(role):
    """Sessions of this role issued before this time (seconds) are no longer accepted."""
    with _valid_after_lock:
        if role not in _valid_after:
            db = connect()
            try:
                _valid_after[role] = int(get_setting(db, "valid_after_" + role, "0") or 0)
            finally:
                db.close()
        return _valid_after[role]


def end_sessions(db, role):
    now = int(time.time())
    set_setting(db, "valid_after_" + role, str(now))
    with _valid_after_lock:
        _valid_after[role] = now


def make_token(role):
    now = int(time.time())
    payload = json.dumps({"role": role, "iat": now, "exp": now + S.session_days * 86400}).encode()
    sig = hmac.new(secret(), payload, hashlib.sha256).digest()
    return b64(payload) + "." + b64(sig)


def read_token(tok):
    try:
        p, s = tok.split(".", 1)
        payload = unb64(p)
        if not hmac.compare_digest(hmac.new(secret(), payload, hashlib.sha256).digest(), unb64(s)):
            return None
        d = json.loads(payload)
        if d.get("exp", 0) < time.time() or d.get("role") not in ("staff", "owner"):
            return None
        if d.get("iat", 0) < valid_after(d["role"]):
            return None
        return d["role"]
    except Exception:
        return None


class Limiter:
    def __init__(self, limit, window):
        self.limit, self.window = limit, window
        self.hits = {}
        self.lock = threading.Lock()

    def _prune(self, key, now):
        self.hits[key] = [t for t in self.hits.get(key, []) if now - t < self.window]

    def blocked(self, key):
        with self.lock:
            now = time.time()
            self._prune(key, now)
            return len(self.hits[key]) >= self.limit

    def add(self, key):
        with self.lock:
            now = time.time()
            self._prune(key, now)
            self.hits[key].append(now)

    def reset(self):
        with self.lock:
            self.hits.clear()


LOGIN_LIMIT = Limiter(8, 600)      # failed PIN attempts per IP per 10 minutes
LOOKUP_LIMIT = Limiter(30, 600)    # codes not found per IP per 10 minutes


def hash_pin(pin, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 120_000).hex()
    return salt + "$" + h


def pin_matches(db, role, pin):
    """True if pin is the current PIN for the role. A PIN changed in the app wins over the .env value."""
    stored = get_setting(db, "pin_" + role)
    if stored:
        salt, _, _h = stored.partition("$")
        return hmac.compare_digest(hash_pin(pin, salt), stored)
    env_pin = S.owner_pin if role == "owner" else S.staff_pin
    return hmac.compare_digest(pin.encode(), env_pin.encode())


def pin_role(pin, db=None):
    pin = str(pin or "")
    own = db is None
    if own:
        db = connect()
    try:
        # Check both so timing does not reveal which PIN was close.
        is_owner = pin_matches(db, "owner", pin)
        is_staff = pin_matches(db, "staff", pin)
    finally:
        if own:
            db.close()
    if is_owner:
        return "owner"
    if is_staff:
        return "staff"
    return None


# ---------------------------------------------------------------- http
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}
MAX_BODY = 16 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = "ValeCoupons/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep codes and PINs out of logs: method and path only
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    # helpers
    def client_ip(self):
        if S.trust_proxy:
            xff = self.headers.get("X-Forwarded-For", "")
            if xff:
                return xff.split(",")[0].strip()
        return self.client_address[0]

    def send_bytes(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if "Cache-Control" not in (extra or {}):
            self.send_header("Cache-Control", "no-store")
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, obj, extra=None):
        self.send_bytes(status, json.dumps(obj).encode(), "application/json; charset=utf-8", extra)

    def read_json(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n < 0 or n > MAX_BODY:
            return None
        raw = self.rfile.read(n) if n else b"{}"
        try:
            d = json.loads(raw or b"{}")
            return d if isinstance(d, dict) else None
        except Exception:
            return None

    def role(self):
        h = self.headers.get("Authorization", "")
        if h.startswith("Bearer "):
            return read_token(h[7:].strip())
        return None

    def need(self, level):
        r = self.role()
        if r is None:
            self.send_json(401, {"error": "login_required"})
            return None
        if level == "owner" and r != "owner":
            self.send_json(403, {"error": "owner_only"})
            return None
        return r

    # routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        try:
            if path in ("/", "/index.html", "/redeem"):
                body = (BASE_DIR / "public" / "index.html").read_bytes()
                return self.send_bytes(200, body, "text/html; charset=utf-8")
            m = re.fullmatch(r"/img/([a-z0-9_-]+)\.(jpg|png|webp)", path)
            if m:
                f = BASE_DIR / "public" / "img" / (m.group(1) + "." + m.group(2))
                if not f.is_file():
                    return self.send_json(404, {"error": "not_found"})
                ctype = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[m.group(2)]
                return self.send_bytes(200, f.read_bytes(), ctype, {"Cache-Control": "public, max-age=86400"})
            if path == "/healthz":
                db = connect()
                db.execute("SELECT 1").fetchone()
                db.close()
                return self.send_json(200, {"ok": True})
            if path == "/api/me":
                r = self.need("staff")
                if r is None:
                    return
                return self.send_json(200, {"role": r})
            if path == "/api/config":
                return self.send_json(200, {
                    "campaign": S.campaign, "percent": S.percent, "start": S.start, "expiry": S.expiry,
                    "tz": S.tz_name, "terms": S.terms,
                })
            if path == "/api/coupons":
                if not self.need("owner"):
                    return
                db = connect()
                try:
                    return self.send_json(200, {"coupons": list_coupons(db)})
                finally:
                    db.close()
            if path == "/api/redemptions":
                if not self.need("owner"):
                    return
                db = connect()
                try:
                    return self.send_json(200, {"redemptions": list_redemptions(db)})
                finally:
                    db.close()
            if path == "/api/cashiers":
                if not self.need("staff"):
                    return
                db = connect()
                try:
                    return self.send_json(200, {"cashiers": get_cashiers(db)})
                finally:
                    db.close()
            if path == "/api/backups":
                if not self.need("owner"):
                    return
                return self.send_json(200, {"backups": list_backups(), "keep": S.backup_keep, "every_hours": S.backup_every_hours})
            if path == "/api/backup.db":
                if not self.need("owner"):
                    return
                db = connect()
                try:
                    audit(db, "owner", "backup_download")
                finally:
                    db.close()
                return self.send_bytes(200, snapshot_bytes(), "application/octet-stream",
                                       {"Content-Disposition": 'attachment; filename="vale-%s.db"' % today_local()})
            if path == "/api/export.csv":
                if not self.need("owner"):
                    return
                db = connect()
                try:
                    return self.send_bytes(200, export_csv(db).encode(), "text/csv; charset=utf-8",
                                           {"Content-Disposition": 'attachment; filename="vale20_tracker.csv"'})
                finally:
                    db.close()
            return self.send_json(404, {"error": "not_found"})
        except Exception as e:  # pragma: no cover
            sys.stderr.write("error: %r\n" % (e,))
            return self.send_json(500, {"error": "server_error"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        body = self.read_json()
        if body is None:
            return self.send_json(400, {"error": "bad_request"})
        db = None
        try:
            if path == "/api/login":
                ip = self.client_ip()
                if LOGIN_LIMIT.blocked(ip):
                    return self.send_json(429, {"error": "too_many_attempts"}, {"Retry-After": "600"})
                role = pin_role(body.get("pin"))
                if role is None:
                    LOGIN_LIMIT.add(ip)
                    db = connect()
                    audit(db, None, "login_failed", None, {"ip": ip})
                    return self.send_json(401, {"error": "wrong_pin"})
                return self.send_json(200, {"token": make_token(role), "role": role})

            role = self.need("staff")
            if role is None:
                return
            db = connect()

            if path == "/api/lookup":
                ip = self.client_ip()
                if LOOKUP_LIMIT.blocked(ip):
                    return self.send_json(429, {"error": "too_many_attempts"}, {"Retry-After": "600"})
                res = lookup(db, body.get("code"), role)
                if not res["found"]:
                    LOOKUP_LIMIT.add(ip)
                    audit(db, role, "lookup_not_found", None, {"len": len(str(body.get("code") or ""))})
                return self.send_json(200, res)

            if path == "/api/redeem":
                ip = self.client_ip()
                if LOOKUP_LIMIT.blocked(ip):
                    return self.send_json(429, {"error": "too_many_attempts"}, {"Retry-After": "600"})
                bill = body.get("bill_cents")
                cashier = str(body.get("cashier") or "").strip()
                note = str(body.get("note") or "").strip()
                idem = str(body.get("idempotency_key") or "")[:64]
                if not isinstance(bill, int) or isinstance(bill, bool) or not (1 <= bill <= 10_000_000):
                    return self.send_json(400, {"error": "bad_bill"})
                if not (1 <= len(cashier) <= 60):
                    return self.send_json(400, {"error": "bad_cashier"})
                names = get_cashiers(db)
                if names:
                    match = {n.lower(): n for n in names}.get(cashier.lower())
                    if match is None:
                        return self.send_json(400, {"error": "bad_cashier"})
                    cashier = match
                if len(note) > 200:
                    return self.send_json(400, {"error": "note_too_long"})
                if idem and not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", idem):
                    return self.send_json(400, {"error": "bad_idempotency_key"})
                res = redeem(db, role, body.get("code"), bill, cashier, note, idem)
                if not res["ok"] and res["reason"] == "notfound":
                    LOOKUP_LIMIT.add(ip)
                return self.send_json(200, res)

            if path in ("/api/coupons/sent", "/api/coupons/bulk"):
                if role != "owner":
                    return self.send_json(403, {"error": "owner_only"})
                bulk = path.endswith("/bulk")
                if bulk:
                    codes = body.get("codes")
                    if not isinstance(codes, list) or not (1 <= len(codes) <= 200) or not all(isinstance(c, str) for c in codes):
                        return self.send_json(400, {"error": "bad_codes"})
                else:
                    codes = [body.get("code")]
                sent = bool(body.get("sent"))
                recipient = str(body.get("recipient") or "").strip()[:80]
                channel = str(body.get("channel") or "")
                sent_date = str(body.get("sent_date") or "")
                if channel not in CHANNELS:
                    return self.send_json(400, {"error": "bad_channel"})
                if sent_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", sent_date):
                    return self.send_json(400, {"error": "bad_date"})
                n = set_sent(db, role, codes, sent, recipient, channel, sent_date)
                if n is None:
                    return self.send_json(404, {"error": "not_found"})
                return self.send_json(200, {"ok": True, "count": n})

            if path == "/api/cashiers":
                if role != "owner":
                    return self.send_json(403, {"error": "owner_only"})
                names = clean_cashiers(body.get("cashiers"))
                if names is None:
                    return self.send_json(400, {"error": "bad_names"})
                set_setting(db, "cashiers", json.dumps(names))
                audit(db, role, "cashiers_update", None, {"count": len(names)})
                return self.send_json(200, {"ok": True, "cashiers": names})

            if path == "/api/pins":
                if role != "owner":
                    return self.send_json(403, {"error": "owner_only"})
                ip = self.client_ip()
                if LOGIN_LIMIT.blocked(ip):
                    return self.send_json(429, {"error": "too_many_attempts"}, {"Retry-After": "600"})
                which = body.get("which")
                new_pin = str(body.get("new_pin") or "")
                if which not in ("staff", "owner"):
                    return self.send_json(400, {"error": "bad_request"})
                if not pin_matches(db, "owner", str(body.get("current_pin") or "")):
                    LOGIN_LIMIT.add(ip)
                    audit(db, role, "pin_change_failed", None, {"ip": ip})
                    return self.send_json(401, {"error": "wrong_pin"})
                if not (4 <= len(new_pin) <= 40) or new_pin != new_pin.strip():
                    return self.send_json(400, {"error": "pin_too_short"})
                if pin_matches(db, "owner", new_pin) or pin_matches(db, "staff", new_pin):
                    return self.send_json(400, {"error": "pin_in_use"})
                set_setting(db, "pin_" + which, hash_pin(new_pin))
                end_sessions(db, which)
                audit(db, role, "pin_changed", None, {"which": which})
                return self.send_json(200, {"ok": True, "token": make_token("owner")})

            if path == "/api/redemptions/void":
                if role != "owner":
                    return self.send_json(403, {"error": "owner_only"})
                by = str(body.get("by") or "").strip()
                reason = str(body.get("reason") or "").strip()
                if not (1 <= len(by) <= 60) or not (1 <= len(reason) <= 200):
                    return self.send_json(400, {"error": "name_and_reason_required"})
                ok = void_redemption(db, role, str(body.get("id") or ""), by, reason)
                return self.send_json(200 if ok else 404, {"ok": ok})

            return self.send_json(404, {"error": "not_found"})
        except sqlite3.OperationalError as e:
            sys.stderr.write("db busy/error: %r\n" % (e,))
            return self.send_json(503, {"error": "busy"})
        except Exception as e:  # pragma: no cover
            sys.stderr.write("error: %r\n" % (e,))
            return self.send_json(500, {"error": "server_error"})
        finally:
            if db is not None:
                db.close()


# ---------------------------------------------------------------- cli
def serve():
    problems = S.validate()
    if problems:
        sys.exit("Cannot start:\n  - " + "\n  - ".join(problems))
    seeded = init_db()
    if seeded:
        print(f"Loaded {seeded} codes from {S.codes_csv}")
    threading.Thread(target=backup_loop, daemon=True).start()
    httpd = ThreadingHTTPServer((S.host, S.port), Handler)
    httpd.daemon_threads = True
    print(f"Vale coupon tracker on http://{S.host}:{S.port}  (database: {S.db_path})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


def backup(dest, quiet=False):
    """Write a consistent copy of the database (safe while the app is running)."""
    src = connect()
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(dest)
    src.backup(dst)
    dst.close()
    src.close()
    if not quiet:
        print("Backup written to", dest)


def backup_dir():
    return Path(S.backup_dir) if S.backup_dir else Path(S.db_path).parent / "backups"


def auto_backup():
    """One file per day (refreshed during the day), newest S.backup_keep kept."""
    d = backup_dir()
    d.mkdir(parents=True, exist_ok=True)
    name = "vale-%s.db" % today_local()
    tmp = d / (name + ".tmp")
    backup(str(tmp), quiet=True)
    os.replace(tmp, d / name)
    files = sorted(d.glob("vale-????-??-??.db"))
    for old in files[: max(0, len(files) - S.backup_keep)]:
        old.unlink()
    return name


def list_backups():
    d = backup_dir()
    out = []
    if d.is_dir():
        for f in sorted(d.glob("vale-????-??-??.db"), reverse=True):
            st = f.stat()
            out.append({"name": f.name, "at": datetime.fromtimestamp(st.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "bytes": st.st_size})
    return out


def backup_loop():
    while True:
        try:
            auto_backup()
        except Exception as e:  # pragma: no cover
            sys.stderr.write("auto backup failed: %r\n" % (e,))
        time.sleep(max(1, S.backup_every_hours) * 3600)


def snapshot_bytes():
    """A fresh consistent copy of the database as bytes, for the Download backup button."""
    import tempfile
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "snapshot.db"
        backup(str(p), quiet=True)
        return p.read_bytes()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the server (default)")
    b = sub.add_parser("backup", help="write a consistent copy of the database")
    b.add_argument("dest")
    sub.add_parser("reset-pins", help="forget PINs changed in the app, so the .env PINs work again")
    imp = sub.add_parser("import", help="add codes from a CSV (existing codes are kept)")
    imp.add_argument("csvfile")
    args = ap.parse_args()
    if args.cmd == "backup":
        backup(args.dest)
    elif args.cmd == "reset-pins":
        init_db()
        db = connect()
        db.execute("DELETE FROM settings WHERE key IN ('pin_staff','pin_owner')")
        now = str(int(time.time()))
        for r in ("staff", "owner"):
            set_setting(db, "valid_after_" + r, now)
        db.close()
        print("PINs reset to the values in .env. Everyone is signed out.")
    elif args.cmd == "import":
        init_db()
        db = connect()
        print("Added", import_csv(db, args.csvfile), "codes")
        db.close()
    else:
        serve()


if __name__ == "__main__":
    main()
