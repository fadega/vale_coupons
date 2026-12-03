"""Tests for bulk given-out, cashier names, PIN change and backups."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import test_api  # noqa: E402  (sets up the test environment and database)
from test_api import Base, server  # noqa: E402


def state_of(api, owner, code):
    rows = api.call("GET", "/api/coupons", token=owner)[1]["coupons"]
    return [c for c in rows if c["code"] == code][0]


class TestBulk(Base):
    def test_bulk_mark_and_clear(self):
        codes = self.codes[-3:]
        r = self.api.call("POST", "/api/coupons/bulk", {"codes": codes, "sent": True, "recipient": "Grade 4", "channel": "School", "sent_date": "2026-12-04"}, self.owner)
        self.assertEqual((r[0], r[1]["count"]), (200, 3))
        for c in codes:
            row = state_of(self.api, self.owner, c)
            self.assertEqual((row["state"], row["recipient"], row["channel"]), ("sent", "Grade 4", "School"))
        r = self.api.call("POST", "/api/coupons/bulk", {"codes": codes, "sent": False}, self.owner)
        self.assertEqual(r[1]["count"], 3)
        self.assertEqual(state_of(self.api, self.owner, codes[0])["state"], "unsent")

    def test_bulk_is_all_or_nothing(self):
        code = self.codes[-4]
        r = self.api.call("POST", "/api/coupons/bulk", {"codes": [code, "VALE20-999-NOPE"], "sent": True, "recipient": "X"}, self.owner)
        self.assertEqual(r[0], 404)
        self.assertEqual(state_of(self.api, self.owner, code)["state"], "unsent")

    def test_bulk_rules(self):
        body = {"codes": [self.codes[0]], "sent": True}
        self.assertEqual(self.api.call("POST", "/api/coupons/bulk", body, self.staff)[0], 403)
        self.assertEqual(self.api.call("POST", "/api/coupons/bulk", {"codes": [], "sent": True}, self.owner)[0], 400)
        self.assertEqual(self.api.call("POST", "/api/coupons/bulk", {"codes": ["A"] * 201, "sent": True}, self.owner)[0], 400)
        self.assertEqual(self.api.call("POST", "/api/coupons/bulk", {"codes": [self.codes[0]], "sent": True, "channel": "Pigeon"}, self.owner)[0], 400)
        self.assertEqual(self.api.call("POST", "/api/coupons/bulk", {"codes": [5], "sent": True}, self.owner)[0], 400)


class TestCashiers(Base):
    def tearDown(self):
        self.api.call("POST", "/api/cashiers", {"cashiers": []}, self.owner)

    def test_list_and_enforcement(self):
        self.assertEqual(self.api.call("GET", "/api/cashiers", token=self.staff)[1]["cashiers"], [])
        self.assertEqual(self.api.call("POST", "/api/cashiers", {"cashiers": ["Sam"]}, self.staff)[0], 403)
        r = self.api.call("POST", "/api/cashiers", {"cashiers": ["Sam", "  priya  ", "sam", ""]}, self.owner)
        self.assertEqual(r[1]["cashiers"], ["Sam", "priya"])
        self.assertEqual(self.api.call("GET", "/api/cashiers", token=self.staff)[1]["cashiers"], ["Sam", "priya"])
        code = self.fresh_code()
        self.assertEqual(self.api.call("POST", "/api/redeem", {"code": code, "bill_cents": 1000, "cashier": "Joe"}, self.staff)[0], 400)
        ok = self.redeem(code, cashier="SAM")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["redemption"]["cashier"], "Sam")

    def test_bad_names(self):
        self.assertEqual(self.api.call("POST", "/api/cashiers", {"cashiers": "Sam"}, self.owner)[0], 400)
        self.assertEqual(self.api.call("POST", "/api/cashiers", {"cashiers": ["x" * 61]}, self.owner)[0], 400)
        self.assertEqual(self.api.call("POST", "/api/cashiers", {"cashiers": [1]}, self.owner)[0], 400)

    def test_empty_list_allows_any_name(self):
        self.assertTrue(self.redeem(self.fresh_code(), cashier="Anyone")["ok"])


class TestBackups(Base):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="vale-bk-")
        self._old = (server.S.backup_dir, server.S.backup_keep)
        server.S.backup_dir, server.S.backup_keep = self.tmp, 2

    def tearDown(self):
        server.S.backup_dir, server.S.backup_keep = self._old

    def test_auto_backup_and_prune(self):
        name = server.auto_backup()
        self.assertTrue((Path(self.tmp) / name).exists())
        for d in ("2026-01-01", "2026-01-02", "2026-01-03"):
            (Path(self.tmp) / ("vale-%s.db" % d)).write_bytes(b"x")
        server.auto_backup()
        left = sorted(p.name for p in Path(self.tmp).glob("vale-*.db"))
        self.assertEqual(len(left), 2)
        self.assertIn(name, left)
        self.assertNotIn("vale-2026-01-01.db", left)

    def test_backup_is_a_real_database(self):
        import sqlite3
        name = server.auto_backup()
        n = sqlite3.connect(str(Path(self.tmp) / name)).execute("SELECT COUNT(*) FROM coupons").fetchone()[0]
        self.assertEqual(n, 50)

    def test_endpoints(self):
        server.auto_backup()
        r = self.api.call("GET", "/api/backups", token=self.owner)
        self.assertEqual(r[0], 200)
        self.assertEqual(len(r[1]["backups"]), 1)
        self.assertEqual(self.api.call("GET", "/api/backups", token=self.staff)[0], 403)
        self.assertEqual(self.api.call("GET", "/api/backup.db", token=self.staff)[0], 403)
        import urllib.request
        req = urllib.request.Request(self.api.base + "/api/backup.db", headers={"Authorization": "Bearer " + self.owner})
        with urllib.request.urlopen(req) as resp:
            data = resp.read()
            self.assertIn("attachment", resp.headers["Content-Disposition"])
        self.assertTrue(data.startswith(b"SQLite format 3"))


class TestPinChange(Base):
    def tearDown(self):
        db = server.connect()
        db.execute("DELETE FROM settings WHERE key IN ('pin_staff','pin_owner')")
        db.close()

    def test_change_staff_and_owner_pins(self):
        api = self.api
        # guards
        self.assertEqual(api.call("POST", "/api/pins", {"which": "staff", "current_pin": "1111", "new_pin": "5555"}, self.owner)[0], 401)  # staff PIN is not the owner PIN
        self.assertEqual(api.call("POST", "/api/pins", {"which": "staff", "current_pin": "2222", "new_pin": "55"}, self.owner)[0], 400)
        self.assertEqual(api.call("POST", "/api/pins", {"which": "staff", "current_pin": "2222", "new_pin": "2222"}, self.owner)[0], 400)
        self.assertEqual(api.call("POST", "/api/pins", {"which": "staff", "current_pin": "2222", "new_pin": "1111"}, self.owner)[0], 400)
        self.assertEqual(api.call("POST", "/api/pins", {"which": "boss", "current_pin": "2222", "new_pin": "5555"}, self.owner)[0], 400)
        self.assertEqual(api.call("POST", "/api/pins", {"which": "staff", "current_pin": "2222", "new_pin": "5555"}, self.staff)[0], 403)

        time.sleep(1.1)  # sessions are timed in whole seconds
        r = api.call("POST", "/api/pins", {"which": "staff", "current_pin": "2222", "new_pin": "5555"}, self.owner)
        self.assertEqual(r[0], 200)
        self.assertEqual(api.call("GET", "/api/me", token=self.staff)[0], 401)          # old staff session ended
        self.assertEqual(api.call("GET", "/api/me", token=self.owner)[0], 200)          # owner stays signed in
        self.assertEqual(api.call("POST", "/api/login", {"pin": "1111"})[0], 401)       # old PIN no longer works
        new_staff = api.call("POST", "/api/login", {"pin": "5555"})
        self.assertEqual((new_staff[0], new_staff[1]["role"]), (200, "staff"))
        self.assertEqual(api.call("GET", "/api/me", token=new_staff[1]["token"])[0], 200)

        time.sleep(1.1)
        r = api.call("POST", "/api/pins", {"which": "owner", "current_pin": "2222", "new_pin": "6666"}, self.owner)
        self.assertEqual(r[0], 200)
        self.assertEqual(api.call("GET", "/api/coupons", token=self.owner)[0], 401)     # old owner session ended
        self.assertEqual(api.call("GET", "/api/coupons", token=r[1]["token"])[0], 200)  # fresh token works
        self.assertEqual(api.call("POST", "/api/login", {"pin": "2222"})[0], 401)
        self.assertEqual(api.call("POST", "/api/login", {"pin": "6666"})[1]["role"], "owner")
        self.assertEqual(api.call("POST", "/api/login", {"pin": "5555"})[1]["role"], "staff")

    def test_wrong_current_pin_is_rate_limited(self):
        owner = self.api.call("POST", "/api/login", {"pin": "2222"})[1]["token"]  # fresh session (the other test ends old ones)
        for _ in range(8):
            self.api.call("POST", "/api/pins", {"which": "staff", "current_pin": "0000", "new_pin": "5555"}, owner, ip="9.9.9.9")
        self.assertEqual(self.api.call("POST", "/api/pins", {"which": "staff", "current_pin": "2222", "new_pin": "5555"}, owner, ip="9.9.9.9")[0], 429)


class TestImages(Base):
    def test_images_served_and_safe(self):
        import urllib.request
        with urllib.request.urlopen(self.api.base + "/img/arches.jpg") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
            self.assertIn("max-age", resp.headers["Cache-Control"])
            self.assertTrue(resp.read().startswith(b"\xff\xd8"))
        self.assertEqual(self.api.call("GET", "/img/nope.jpg", raw=True)[0], 404)
        self.assertEqual(self.api.call("GET", "/img/../server.py", raw=True)[0], 404)
        self.assertEqual(self.api.call("GET", "/img/%2e%2e/server.py", raw=True)[0], 404)
        self.assertEqual(self.api.call("GET", "/img/a.txt", raw=True)[0], 404)


class TestPage(Base):
    def test_settings_and_print_present(self):
        status, text, _ = self.api.call("GET", "/", raw=True)
        for needle in ("Settings", "Print list", "Cashier names", "Change a PIN", "Download backup", "Select next not given out"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
