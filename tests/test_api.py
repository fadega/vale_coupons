"""API tests. Run from the project folder:  python3 -m unittest discover -s tests -v"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="vale-test-")
os.environ.update({
    "DB_PATH": os.path.join(TMP, "test.db"),
    "STAFF_PIN": "1111",
    "OWNER_PIN": "2222",
    "CODES_CSV": str(ROOT / "codes.csv"),
    "TRUST_PROXY": "1",
})
import server  # noqa: E402

server.Handler.log_message = lambda self, fmt, *args: None  # quiet test output


class Api:
    def __init__(self, base):
        self.base = base

    def call(self, method, path, body=None, token=None, ip=None, raw=False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if ip:
            req.add_header("X-Forwarded-For", ip)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                payload = r.read()
                return r.status, (payload.decode() if raw else json.loads(payload)), r.headers
        except urllib.error.HTTPError as e:
            payload = e.read()
            try:
                return e.code, json.loads(payload), e.headers
            except Exception:
                return e.code, payload.decode(), e.headers


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.S.start, server.S.expiry = "2000-01-01", "2999-12-31"
        server.init_db()
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.api = Api("http://127.0.0.1:%d" % cls.httpd.server_address[1])
        cls.staff = cls.api.call("POST", "/api/login", {"pin": "1111"})[1]["token"]
        cls.owner = cls.api.call("POST", "/api/login", {"pin": "2222"})[1]["token"]
        cls.codes = [c["code"] for c in server.list_coupons(server.connect())]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        server.LOGIN_LIMIT.reset()
        server.LOOKUP_LIMIT.reset()
        server.S.start, server.S.expiry = "2000-01-01", "2999-12-31"

    def redeem(self, code, bill=4250, cashier="Mia", token=None, **kw):
        body = {"code": code, "bill_cents": bill, "cashier": cashier}
        body.update(kw)
        return self.api.call("POST", "/api/redeem", body, token or self.staff)[1]

    def fresh_code(self):
        used = {r["code"] for r in server.list_redemptions(server.connect())}
        for c in self.codes:
            if c not in used:
                return c
        self.fail("no unused code left")


class TestSeedAndAuth(Base):
    def test_seeded_50_codes(self):
        self.assertEqual(len(self.codes), 50)
        self.assertEqual(len(set(self.codes)), 50)

    def test_health_and_config(self):
        self.assertEqual(self.api.call("GET", "/healthz")[1], {"ok": True})
        cfg = self.api.call("GET", "/api/config")[1]
        self.assertEqual(cfg["percent"], 20)

    def test_login(self):
        self.assertEqual(self.api.call("POST", "/api/login", {"pin": "0000"})[0], 401)
        self.assertEqual(self.api.call("POST", "/api/login", {"pin": "1111"})[1]["role"], "staff")
        self.assertEqual(self.api.call("POST", "/api/login", {"pin": "2222"})[1]["role"], "owner")

    def test_login_rate_limit(self):
        for _ in range(8):
            self.assertEqual(self.api.call("POST", "/api/login", {"pin": "bad"}, ip="9.9.9.9")[0], 401)
        self.assertEqual(self.api.call("POST", "/api/login", {"pin": "1111"}, ip="9.9.9.9")[0], 429)
        # another address is not affected
        self.assertEqual(self.api.call("POST", "/api/login", {"pin": "1111"}, ip="8.8.8.8")[0], 200)

    def test_me(self):
        self.assertEqual(self.api.call("GET", "/api/me")[0], 401)
        self.assertEqual(self.api.call("GET", "/api/me", token=self.staff)[1]["role"], "staff")
        self.assertEqual(self.api.call("GET", "/api/me", token=self.owner)[1]["role"], "owner")

    def test_endpoints_need_login(self):
        self.assertEqual(self.api.call("POST", "/api/lookup", {"code": self.codes[0]})[0], 401)
        self.assertEqual(self.api.call("POST", "/api/redeem", {"code": self.codes[0]})[0], 401)
        self.assertEqual(self.api.call("GET", "/api/coupons")[0], 401)

    def test_tampered_and_expired_tokens(self):
        bad = self.staff[:-3] + ("AAA" if not self.staff.endswith("AAA") else "BBB")
        self.assertEqual(self.api.call("POST", "/api/lookup", {"code": self.codes[0]}, bad)[0], 401)
        old = server.S.session_days
        server.S.session_days = -1
        expired = server.make_token("staff")
        server.S.session_days = old
        self.assertEqual(self.api.call("POST", "/api/lookup", {"code": self.codes[0]}, expired)[0], 401)

    def test_page_served_with_security_headers(self):
        status, body, headers = self.api.call("GET", "/", raw=True)
        self.assertEqual(status, 200)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")


class TestLookup(Base):
    def test_normalization_and_typo(self):
        code = self.codes[1]  # VALE20-002-XXX
        variants = [code.lower(), code.replace("-", " "), code.replace("-", ""), code.replace("0", "O")]
        for v in variants:
            r = self.api.call("POST", "/api/lookup", {"code": v}, self.staff)[1]
            self.assertTrue(r["found"], v)
            self.assertEqual(r["code"], code)

    def test_not_found_and_limit(self):
        r = self.api.call("POST", "/api/lookup", {"code": "NOPE-123"}, self.staff)[1]
        self.assertFalse(r["found"])
        for _ in range(30):
            self.api.call("POST", "/api/lookup", {"code": "NOPE-123"}, self.staff, ip="7.7.7.7")
        self.assertEqual(self.api.call("POST", "/api/lookup", {"code": "NOPE-123"}, self.staff, ip="7.7.7.7")[0], 429)

    def test_states(self):
        code = self.fresh_code()
        self.assertEqual(self.api.call("POST", "/api/lookup", {"code": code}, self.staff)[1]["state"], "valid")
        server.S.expiry = "2000-01-02"
        self.assertEqual(self.api.call("POST", "/api/lookup", {"code": code}, self.staff)[1]["state"], "expired")
        server.S.start, server.S.expiry = "2999-01-01", "2999-12-31"
        self.assertEqual(self.api.call("POST", "/api/lookup", {"code": code}, self.staff)[1]["state"], "notyet")


class TestRedeem(Base):
    def test_discount_math(self):
        a = self.redeem(self.fresh_code(), bill=4250)
        self.assertTrue(a["ok"])
        self.assertEqual(a["redemption"]["discount_cents"], 850)
        b = self.redeem(self.fresh_code(), bill=1999)
        self.assertEqual(b["redemption"]["discount_cents"], 400)  # 3.998 rounds to 4.00
        c = self.redeem(self.fresh_code(), bill=1)
        self.assertEqual(c["redemption"]["discount_cents"], 0)
        d = self.redeem(self.fresh_code(), bill=1995)
        self.assertEqual(d["redemption"]["discount_cents"], 399)  # exactly 3.99

    def test_second_redeem_blocked_and_shows_first(self):
        code = self.fresh_code()
        first = self.redeem(code, cashier="Mia")
        self.assertTrue(first["ok"])
        second = self.redeem(code, cashier="Sam", bill=9999)
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "used")
        self.assertEqual(second["redemption"]["cashier"], "Mia")
        look = self.api.call("POST", "/api/lookup", {"code": code}, self.staff)[1]
        self.assertEqual(look["state"], "used")

    def test_concurrent_redeems_one_winner(self):
        code = self.fresh_code()
        results = []

        def go(i):
            results.append(self.redeem(code, cashier="C%d" % i, idempotency_key="key-%08d" % i))

        threads = [threading.Thread(target=go, args=(i,)) for i in range(25)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(1 for r in results if r["ok"]), 1)
        self.assertEqual(sum(1 for r in results if not r["ok"] and r["reason"] == "used"), 24)
        n = server.connect().execute("SELECT COUNT(*) FROM redemptions WHERE code=? AND voided_at IS NULL", (code,)).fetchone()[0]
        self.assertEqual(n, 1)

    def test_idempotent_retry(self):
        code = self.fresh_code()
        key = "retry-key-0001"
        a = self.redeem(code, idempotency_key=key)
        b = self.redeem(code, idempotency_key=key)
        self.assertTrue(a["ok"] and b["ok"])
        self.assertTrue(b.get("replayed"))
        self.assertEqual(a["redemption"]["id"], b["redemption"]["id"])
        other = self.fresh_code()
        c = self.redeem(other, idempotency_key=key)
        self.assertFalse(c["ok"])
        self.assertEqual(c["reason"], "idempotency_conflict")

    def test_blocked_when_expired_or_not_started(self):
        code = self.fresh_code()
        server.S.expiry = "2000-01-02"
        self.assertEqual(self.redeem(code)["reason"], "expired")
        server.S.start, server.S.expiry = "2999-01-01", "2999-12-31"
        self.assertEqual(self.redeem(code)["reason"], "notyet")

    def test_validation(self):
        code = self.fresh_code()
        for bad in (0, -5, "42.50", True, None, 10_000_001):
            r = self.api.call("POST", "/api/redeem", {"code": code, "bill_cents": bad, "cashier": "Mia"}, self.staff)
            self.assertEqual(r[0], 400, bad)
        self.assertEqual(self.api.call("POST", "/api/redeem", {"code": code, "bill_cents": 100, "cashier": ""}, self.staff)[0], 400)
        self.assertEqual(self.api.call("POST", "/api/redeem", {"code": code, "bill_cents": 100, "cashier": "x", "idempotency_key": "!!"}, self.staff)[0], 400)
        self.assertEqual(self.redeem("NOPE-0", bill=100)["reason"], "notfound")

    def test_unsent_code_can_still_redeem(self):
        code = self.fresh_code()
        self.assertTrue(self.redeem(code)["ok"])


class TestOwner(Base):
    def test_staff_cannot_use_owner_endpoints(self):
        self.assertEqual(self.api.call("GET", "/api/coupons", token=self.staff)[0], 403)
        self.assertEqual(self.api.call("GET", "/api/redemptions", token=self.staff)[0], 403)
        self.assertEqual(self.api.call("GET", "/api/export.csv", token=self.staff)[0], 403)
        self.assertEqual(self.api.call("POST", "/api/coupons/sent", {"code": self.codes[0], "sent": True}, self.staff)[0], 403)
        self.assertEqual(self.api.call("POST", "/api/redemptions/void", {"id": "x", "by": "a", "reason": "b"}, self.staff)[0], 403)

    def test_mark_sent_and_list(self):
        code = self.fresh_code()
        r = self.api.call("POST", "/api/coupons/sent", {"code": code, "sent": True, "recipient": "Grade 3 class", "channel": "School", "sent_date": "2026-12-03"}, self.owner)
        self.assertTrue(r[1]["ok"])
        row = [c for c in self.api.call("GET", "/api/coupons", token=self.owner)[1]["coupons"] if c["code"] == code][0]
        self.assertEqual((row["state"], row["recipient"], row["channel"]), ("sent", "Grade 3 class", "School"))
        look = self.api.call("POST", "/api/lookup", {"code": code}, self.staff)[1]
        self.assertTrue(look["sent"])
        self.assertEqual(self.api.call("POST", "/api/coupons/sent", {"code": code, "sent": True, "channel": "Pigeon"}, self.owner)[0], 400)
        self.assertEqual(self.api.call("POST", "/api/coupons/sent", {"code": code, "sent": True, "sent_date": "yesterday"}, self.owner)[0], 400)
        self.api.call("POST", "/api/coupons/sent", {"code": code, "sent": False}, self.owner)
        row = [c for c in self.api.call("GET", "/api/coupons", token=self.owner)[1]["coupons"] if c["code"] == code][0]
        self.assertEqual((row["state"], row["recipient"]), ("unsent", ""))

    def test_void_allows_redeem_again_and_keeps_history(self):
        code = self.fresh_code()
        first = self.redeem(code)
        rid = first["redemption"]["id"]
        self.assertEqual(self.api.call("POST", "/api/redemptions/void", {"id": rid, "by": "Owner", "reason": ""}, self.owner)[0], 400)
        self.assertTrue(self.api.call("POST", "/api/redemptions/void", {"id": rid, "by": "Owner", "reason": "Wrong bill"}, self.owner)[1]["ok"])
        self.assertEqual(self.api.call("POST", "/api/redemptions/void", {"id": rid, "by": "Owner", "reason": "again"}, self.owner)[0], 404)
        second = self.redeem(code, bill=1000)
        self.assertTrue(second["ok"])
        rows = server.connect().execute("SELECT COUNT(*) FROM redemptions WHERE code=?", (code,)).fetchone()[0]
        self.assertEqual(rows, 2)

    def test_export_csv(self):
        status, text, headers = self.api.call("GET", "/api/export.csv", token=self.owner, raw=True)
        self.assertEqual(status, 200)
        lines = text.strip().split("\n")
        self.assertEqual(len(lines), 51)
        self.assertTrue(lines[0].startswith("code,status"))

    def test_audit_trail(self):
        code = self.fresh_code()
        self.redeem(code)
        n = server.connect().execute("SELECT COUNT(*) FROM audit WHERE action='redeem' AND code=?", (code,)).fetchone()[0]
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
