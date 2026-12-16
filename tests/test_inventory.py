"""Synthetic inventory fixtures. No provider requests or live credentials."""
from collections import Counter
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from api_probe import PrivateGitState, Validation, import_baseline, search
from inventory import ApiError, BASELINE, CENTER, Client, State, Stop, detail_url, normalize


VIN = "TST000000P0000001"
START = datetime.fromisoformat(BASELINE)


def listing(vin=VIN, dealer="synthetic-dealer", price=20000, location=None, **vehicle):
    return {
        "vin": vin, "createdAt": "2026-12-14 00:00:00",
        "vehicle": {"vin": vin, "year": 2023, "model": "Synthetic Sedan", "style": "Sedan"} | vehicle,
        "retailListing": {"dealerId": dealer, "dealer": "Synthetic Motors", "zip": "98034",
                          "price": price, "used": True, "vdp": f"https://dealer.example/car/{vin}"},
        "location": list(reversed(CENTER)) if location is None else location,
    }


class Response(io.BytesIO):
    def __init__(self, payload, headers=None):
        super().__init__(json.dumps(payload).encode())
        self.headers = headers or {}


class InventoryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "inventory.sqlite3"
        self.state = State(self.path, clock=lambda: START)
        self.addCleanup(lambda: self.state.db.close())

    def client(self, transport, run_id="test"):
        return Client("mock-key", self.state, run_id, open_request=transport, sleep=lambda _: None)

    def test_retries_and_failures_count_across_connections(self):
        calls = []

        def transport(request, timeout):
            calls.append(request.full_url)
            code = 503 if len(calls) == 1 else 404
            raise HTTPError(request.full_url, code, "synthetic", {}, None)

        client = self.client(transport)
        with self.assertRaisesRegex(ApiError, "404"):
            client.get("/listings", "example")
        reopened = State(self.path, clock=lambda: START)
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.usage(), (10, 2))
        self.assertEqual(client.outcomes, Counter({"503": 1, "404": 1}))

    def test_provider_rate_limit_stops_without_retry(self):
        def transport(request, timeout):
            raise HTTPError(request.full_url, 429, "synthetic", {}, None)

        client = self.client(transport)
        with self.assertRaisesRegex(Stop, "429"):
            client.get("/listings", "limited")
        self.assertEqual(client.attempts, 1)

    def test_provider_usage_headers_halt_next_call(self):
        client = self.client(lambda request, timeout: Response({}, {"X-Usage-Used": "950"}))
        client.get("/listings", "provider-usage")
        with self.assertRaisesRegex(Stop, "usage headers"):
            client.get("/listings", "provider-usage")
        self.assertEqual(client.attempts, 1)

    def test_checkpoint_failure_prevents_transport(self):
        def reject():
            raise Stop("write rejected")

        self.state.checkpoint = reject
        client = self.client(lambda *_args, **_kw: self.fail("unexpected HTTP request"))
        with self.assertRaisesRegex(Stop, "write rejected"):
            client.get("/listings", "example")
        self.assertEqual(self.state.usage(), (9, 1))

    def test_additional_cap_persists_after_month_rollover(self):
        for i in range(42):
            self.state.reserve(str(i), "synthetic")
        self.assertEqual(self.state.usage(), (50, 42))
        reopened = State(self.path, clock=lambda: START + timedelta(days=32))
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.usage(), (0, 42))
        with self.assertRaisesRegex(Stop, "ceiling"):
            reopened.reserve("blocked", "synthetic")

    def test_monthly_limit_counts_preexisting_usage(self):
        with self.state.db:
            self.state.db.executemany(
                "INSERT INTO api_attempts VALUES (?, ?, 'historical', 'test', 'reported')",
                [(str(i), START.isoformat(),) for i in range(941)],
            )
        self.state.reserve("last", "synthetic")
        self.assertEqual(self.state.usage(), (950, 1))
        with self.assertRaisesRegex(Stop, "ceiling"):
            self.state.reserve("over", "synthetic")

    def test_vin_and_seller_history_survive_empty_scan(self):
        row = normalize(listing())[0]
        scan = self.state.start_scan("local")
        self.state.save_page(scan, [row, row, normalize(listing(dealer="other-seller"))[0]])
        next_scan = self.state.start_scan("local")
        self.state.save_page(next_scan, [normalize(listing(price=19000))[0]])
        empty_scan = self.state.start_scan("local")
        self.state.scan_progress(empty_scan, "complete", 1)
        lookup = self.state.db.execute
        self.assertEqual(lookup("SELECT count(*) FROM vehicles").fetchone()[0], 1)
        self.assertEqual(lookup("SELECT count(*) FROM observations").fetchone()[0], 3)
        self.assertEqual(lookup("SELECT seller_id, price FROM latest_seller_observations ORDER BY seller_id").fetchall(),
                         [("other-seller", 20000), ("synthetic-dealer", 19000)])

    def test_year_price_and_used_requirements(self):
        self.assertEqual(normalize(listing(price=1))[0]["price"], 1)
        self.assertEqual(normalize(listing(price=0.99))[1], "outside_year_or_price")
        self.assertEqual(normalize(listing(price=20001))[1], "outside_year_or_price")
        self.assertEqual(normalize(listing(year=2022))[1], "outside_year_or_price")
        self.assertEqual(normalize(listing(price=float("nan")))[1], "outside_year_or_price")
        row = listing()
        row["retailListing"]["used"] = False
        self.assertEqual(normalize(row)[1], "used_unconfirmed")

    def test_geography_and_roadster_exclusion(self):
        self.assertEqual(normalize(listing())[0]["geography"], "local")
        self.assertEqual(normalize(listing(location=[-118.2, 34]))[0]["geography"],
                         "shipping_or_travel_required")
        self.assertEqual(normalize(listing(location=[0, 0]))[0]["geography"], "unknown")
        self.assertEqual(normalize(listing(model="MX-5 RF", style="Coupe"))[1], "roadster_or_convertible")
        self.assertEqual(normalize(listing(model="Test", style="Motorcycle"))[1], "passenger_body_unconfirmed")

    def test_direct_url_validation(self):
        self.assertIsNotNone(detail_url("https://dealer.example/listing#vin=SYNTHETIC"))
        for url in ("javascript:alert(1)", "https://user:pass@dealer.example", "https://dealer.example/?apiKey=x"):
            self.assertIsNone(detail_url(url))

    def test_reuses_search_scope_for_cursor_and_collects_pages(self):
        requested = []

        def transport(request, timeout):
            query = parse_qs(urlsplit(request.full_url).query)
            requested.append(query)
            self.assertEqual(request.get_header("Authorization"), "Bearer mock-key")
            if len(requested) == 1:
                return Response({"data": [listing()], "total": 4,
                                 "links": {"next": "/listings?cursor=abc%2Bdef&distance=500"}})
            rows = [listing(price=19500), listing(dealer="other-seller"), listing(dealer=None)]
            return Response({"data": rows, "total": 4, "links": {}})

        validation = Validation(self.state, self.client(transport))
        validation.scan("jetta", search("Volkswagen", "Jetta", 50), 3, collect=True)
        self.assertEqual(requested[1]["cursor"], ["abc+def"])
        self.assertEqual(requested[1]["distance"], ["50"])
        self.assertEqual(requested[1]["vehicle.model"], ["Jetta"])
        report = validation.scan_reports["jetta"]
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["rows"], 4)
        self.assertEqual(report["unique_dealer_ids"], 2)
        self.assertEqual(report["largest_dealer_row_count"], 2)
        self.assertEqual(report["coverage"]["dealer_id"], 3)
        self.assertNotIn("other-seller", json.dumps(report))

    def test_pagination_rejects_foreign_hosts_and_cycles(self):
        for i, target in enumerate(("https://other.example/listings?page=2", "/listings?page=1")):
            with self.subTest(target=target):
                client = self.client(lambda *_a, **_kw: Response({"data": [listing()], "links": {"next": target}}),
                                     run_id=f"check-{i}")
                validation = Validation(self.state, client)
                validation.scan(f"probe-{i}", search(), 5, collect=True)
                self.assertEqual(client.attempts, 1)
                self.assertEqual(validation.scan_reports[f"probe-{i}"]["status"], "failed")

    def test_baseline_import_is_private_and_idempotent(self):
        directory = self.path.parent
        (directory / "listings.json").write_text(
            json.dumps({"Jetta": [listing()] * 53, "Compass": [listing()] * 76, "Mazda3": []})
        )
        self.assertEqual(import_baseline(self.state, directory), "imported")
        self.assertEqual(import_baseline(self.state, directory), "previously_imported")
        self.assertEqual(self.state.db.execute("SELECT observed_at FROM observations").fetchall(), [(BASELINE,)])
        self.assertEqual(self.state.usage(), (8, 0))

    def test_full_live_matrix_with_mock_transport(self):
        def transport(request, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual(url.hostname, "api.auto.dev")
            if url.path.startswith("/vin/"):
                return Response({"vin": VIN, "vinValid": True, "make": "Synthetic", "model": "Sedan"})
            if url.path.startswith("/listings/"):
                return Response({"data": listing()})
            facets = {"models": {"Mazda 3 (17)": "/listings", "MX-5 (2)": "/listings"}}
            return Response({"data": [listing()], "total": 1, "links": {}, "facets": facets})

        validation = Validation(self.state, self.client(transport))
        validation.run()
        result = validation.summary()
        self.assertEqual(len(result["probes"]), 13)
        self.assertEqual(result["attempted_this_run"], 18)
        self.assertEqual(result["eligible_unique_vins_in_run"], 1)
        self.assertEqual(result["probes"]["mazda_make_facets_local"]["mazda3_labels"], ["Mazda 3"])
        self.assertTrue(result["vin_probes"]["listing_vin_query"]["same_url_as_search"])
        self.assertTrue(result["vin_probes"]["vin_decode"]["matching_vin"])
        self.assertTrue(result["vin_probes"]["vin_decode"]["has_make_model"])
        serialized = json.dumps(result)
        for private in (VIN, "Synthetic Motors", "mock-key", "dealer.example"):
            self.assertNotIn(private, serialized)

    def test_fully_paginated_matrix_keeps_retry_headroom(self):
        def transport(request, timeout):
            url = urlsplit(request.full_url)
            if url.path != "/listings":
                return Response({"data": listing()})
            query = parse_qs(url.query)
            page = int(query.get("page", ["1"])[0])
            return Response({"data": [listing()], "total": 1000,
                             "links": {"next": f"/listings?page={page + 1}"}})

        validation = Validation(self.state, self.client(transport))
        validation.run()
        self.assertEqual(validation.summary()["attempted_this_run"], 35)
        self.assertTrue(all(report["status"] == "page_cap" for report in validation.scan_reports.values()))
        self.assertEqual(self.state.usage(), (43, 35))

    def test_stale_checkout_cannot_authorize_a_second_runner(self):
        parent = self.path.parent
        def git(*args, cwd=parent):
            subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

        git("init", "--bare", "--initial-branch=main", "private.git")
        git("clone", "private.git", "first")
        first = parent / "first"
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty",
            "-m", "Initialize state", cwd=first)
        git("push", "origin", "main", cwd=first)
        git("clone", "private.git", "stale")
        winner = State(first / "inventory.sqlite3", PrivateGitState(first), clock=lambda: START)
        stale = parent / "stale"
        loser = State(stale / "inventory.sqlite3", PrivateGitState(stale), clock=lambda: START)
        self.addCleanup(winner.db.close)
        self.addCleanup(loser.db.close)
        winner.reserve("winner", "test")
        blocked = Client("mock", loser, "loser", open_request=lambda *_a, **_kw: self.fail("unexpected HTTP request"))
        with self.assertRaisesRegex(Stop, "checkpoint failed"):
            blocked.get("/listings", "test")
        self.assertEqual(blocked.attempts, 0)


if __name__ == "__main__":
    unittest.main()
