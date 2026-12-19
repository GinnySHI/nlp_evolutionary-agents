"""Independent behavioral QA for the equipment-lending demonstration.

Run: python3 -m unittest -v test_app
Uses temporary databases and an ephemeral loopback HTTP port; no production data.
"""
import datetime as dt
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import app


TODAY = "2026-11-25"


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "equipment.db")
        self.store = app.Store(self.path)
        self.items = self.store.list_items()
        self.ids = [item["id"] for item in self.items]

    def borrow(self, item=0, member="Alice", today=TODAY):
        return self.store.borrow(member, self.ids[item], today=today)

    def test_exactly_ten_unique_seed_items_with_valid_status(self):
        self.assertEqual(len(self.items), 10)
        self.assertEqual(len(set(self.ids)), 10)
        self.assertEqual(len({item["name"] for item in self.items}), 10)
        self.assertTrue(all(item["status"] == "available" for item in self.items))
        self.assertTrue(all(item["category"] for item in self.items))
        self.assertEqual(len(app.Store(self.path).list_items()), 10)

    def test_borrow_has_seven_day_due_date_and_updates_status(self):
        loan = self.borrow(today="2026-12-28")
        self.assertEqual(loan["borrowed_on"], "2026-12-28")
        self.assertEqual(loan["due_on"], "2027-01-04")
        self.assertIsNone(loan["returned_on"])
        self.assertEqual(loan["item_id"], self.ids[0])
        self.assertEqual(loan["member"], "Alice")
        item = next(i for i in self.store.list_items() if i["id"] == self.ids[0])
        self.assertEqual(item["status"], "borrowed")

    def test_two_active_limit_and_return_releases_capacity(self):
        first = self.borrow(0)
        self.borrow(1)
        with self.assertRaises(app.ApiError):
            self.borrow(2)
        self.assertEqual(len(self.store.loans(member="Alice", today=TODAY)), 2)
        self.store.return_loan(first["id"], today=TODAY)
        third = self.borrow(2)
        self.assertEqual(third["item_id"], self.ids[2])
        self.assertEqual(len(self.store.loans(member="Alice", today=TODAY)), 2)

    def test_member_spacing_and_case_cannot_bypass_limit(self):
        self.borrow(0, member="Alice")
        self.borrow(1, member=" Alice ")
        with self.assertRaises(app.ApiError):
            self.borrow(2, member="ALICE")
        self.assertEqual(len(self.store.loans(member="alice", today=TODAY)), 2)

    def test_second_member_cannot_borrow_item_already_on_loan(self):
        first = self.borrow(0, member="Alice")
        with self.assertRaises(app.ApiError):
            self.borrow(0, member="Bob")
        active = self.store.loans(today=TODAY)
        self.assertEqual([loan["id"] for loan in active], [first["id"]])
        self.assertEqual(active[0]["member"], "Alice")

    def test_manager_lists_all_outstanding_and_overdue_boundary(self):
        alice = self.borrow(0, "Alice", today=TODAY)
        bob = self.borrow(1, "Bob", today="2026-12-01")
        on_due_date = self.store.loans(today="2026-12-02")
        self.assertEqual({loan["id"] for loan in on_due_date}, {alice["id"], bob["id"]})
        self.assertFalse(any(loan["overdue"] for loan in on_due_date))
        next_day = {loan["id"]: loan for loan in self.store.loans(today="2026-12-03")}
        self.assertTrue(next_day[alice["id"]]["overdue"])
        self.assertFalse(next_day[bob["id"]]["overdue"])
        self.assertEqual(len(self.store.loans(member="Bob", today="2026-12-03")), 1)

    def test_return_restores_item_and_preserves_history(self):
        loan = self.borrow(0)
        returned = self.store.return_loan(loan["id"], today="2026-11-26")
        self.assertEqual(returned["returned_on"], "2026-11-26")
        self.assertEqual(self.store.loans(today="2026-12-10"), [])
        history = self.store.loans(today="2026-12-10", include_returned=True)
        self.assertEqual(len(history), 1)
        self.assertFalse(history[0]["overdue"])
        item = next(i for i in self.store.list_items() if i["id"] == self.ids[0])
        self.assertEqual(item["status"], "available")
        self.assertEqual(self.borrow(0, "Bob")["member"], "Bob")

    def test_maintenance_excludes_borrowing_until_cleared(self):
        item = self.store.set_maintenance(self.ids[0], True)
        self.assertEqual(item["status"], "maintenance")
        with self.assertRaises(app.ApiError):
            self.borrow(0)
        self.assertEqual(self.store.loans(today=TODAY), [])
        item = self.store.set_maintenance(self.ids[0], False)
        self.assertEqual(item["status"], "available")
        self.borrow(0)

    def test_on_loan_item_cannot_enter_maintenance(self):
        loan = self.borrow(0)
        with self.assertRaises(app.ApiError):
            self.store.set_maintenance(self.ids[0], True)
        self.assertEqual(self.store.loans(today=TODAY)[0]["id"], loan["id"])

    def test_disk_reopen_preserves_loans_and_maintenance(self):
        loan = self.borrow(0)
        self.store.set_maintenance(self.ids[1], True)
        reopened = app.Store(self.path)
        self.assertEqual(reopened.loans(today=TODAY)[0]["id"], loan["id"])
        statuses = {item["id"]: item["status"] for item in reopened.list_items()}
        self.assertEqual(statuses[self.ids[0]], "borrowed")
        self.assertEqual(statuses[self.ids[1]], "maintenance")
        self.assertEqual(len(statuses), 10)

    def test_invalid_member_unknown_item_and_repeated_return(self):
        for member in ("", "   "):
            with self.assertRaises(app.ApiError):
                self.borrow(0, member)
        with self.assertRaises(app.ApiError):
            self.store.borrow("Alice", "DOES-NOT-EXIST", today=TODAY)
        loan = self.borrow(0)
        self.store.return_loan(loan["id"], today=TODAY)
        with self.assertRaises(app.ApiError):
            self.store.return_loan(loan["id"], today=TODAY)

    def test_concurrent_borrowers_cannot_both_take_one_item(self):
        barrier = threading.Barrier(2)

        def attempt(member):
            barrier.wait(timeout=5)
            try:
                self.store.borrow(member, self.ids[0], today=TODAY)
                return True
            except app.ApiError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ["Alice", "Bob"]))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(len(self.store.loans(today=TODAY)), 1)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.httpd, self.store = app.build_server(str(Path(self.tmp.name) / "http.db"), port=0)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def request(self, path, payload=None, raw=None):
        body = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
        request = urllib.request.Request(self.base + path, data=body,
                                         headers={"Content-Type": "application/json"})
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            content = response.read().decode()
            ctype = response.headers.get("Content-Type", "")
            return response.status, ctype, json.loads(content) if "json" in ctype else content

    def test_home_and_complete_borrow_return_flow(self):
        status, ctype, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn("Equipment", body)
        status, _, items = self.request("/api/items")
        self.assertEqual(status, 200)
        self.assertEqual(len(items["items"]), 10)
        item = items["items"][0]["id"]
        status, _, loan = self.request("/api/borrow", {"member": "Alice", "item_id": item})
        self.assertEqual(status, 201)
        self.assertEqual(dt.date.fromisoformat(loan["due_on"]) - dt.date.fromisoformat(loan["borrowed_on"]), dt.timedelta(days=7))
        status, _, conflict = self.request("/api/borrow", {"member": "Bob", "item_id": item})
        self.assertIn(status, (400, 409))
        self.assertTrue(conflict["error"])
        status, _, active = self.request("/api/loans?member=Alice")
        self.assertEqual(status, 200)
        self.assertEqual(active["loans"][0]["id"], loan["id"])
        status, _, returned = self.request("/api/return", {"loan_id": loan["id"]})
        self.assertEqual(status, 200)
        self.assertTrue(returned["returned_on"])
        self.assertEqual(self.request("/api/loans")[2]["loans"], [])

    def test_maintenance_and_representative_json_errors(self):
        item = self.store.list_items()[0]["id"]
        status, _, result = self.request("/api/maintenance", {"item_id": item, "enabled": True})
        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "maintenance")
        status, _, error = self.request("/api/borrow", {"member": "Alice", "item_id": item})
        self.assertIn(status, (400, 409))
        self.assertTrue(error["error"])
        for path, payload, raw, expected in [
            ("/api/missing", None, None, 404),
            ("/api/borrow", {}, None, 400),
            ("/api/borrow", None, b"{invalid-json", 400),
        ]:
            with self.subTest(path=path, payload=payload, raw=raw):
                status, ctype, error = self.request(path, payload, raw)
                self.assertEqual(status, expected)
                self.assertIn("json", ctype)
                self.assertTrue(error["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
