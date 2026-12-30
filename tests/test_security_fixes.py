"""Regression tests for security audit fixes."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from ban.adapters import AdapterError, Bisq2LocalAdapter, FixtureAdapter
from ban.cohort import enroll
from ban.ledger import metrics, record
from ban.merchant import draft_merchant_quote
from ban.models import InvalidData, positive_decimal
from ban.price_contract import AmountBounds, ContractViolation, monetary_value
from ban.recovery import RecoveryJournal
from ban.references import MarketReference
from ban.server import make_server
from ban.trade_status import ObservationError, TradeObservation


class SqliteAndRecoverySecurityTests(unittest.TestCase):
    def test_databases_close_handles_and_use_private_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger_db = Path(tmp) / "ledger.sqlite3"
            record(ledger_db, "quote_viewed", "PHP", "web")
            self.assertEqual(metrics(ledger_db)["total_events"], 1)
            enroll(ledger_db, alias="PrivateMerchant", currency="PHP",
                   payment_methods=["GCash"], channel="direct", consent_attested=True)

            rec_db = Path(tmp) / "recovery.sqlite3"
            journal = RecoveryJournal(rec_db)
            journal.record_ambiguous("intent-1", "offer-1", "a" * 64)
            self.assertEqual(journal.read("intent-1").result, "UNKNOWN")

            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(ledger_db.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(rec_db.stat().st_mode), 0o600)

    def test_reconcile_validates_intent_id_and_observation_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = RecoveryJournal(Path(tmp) / "recovery.sqlite3")
            journal.record_ambiguous("intent-1", "offer-1", "a" * 64)

            for bad_intent in ("", "../bad", "intent with space", "x" * 257):
                with self.assertRaises(ObservationError):
                    journal.reconcile(bad_intent, ())

            bad_observations = (
                TradeObservation("bad\nid", "offer-1", "INIT", "OPEN"),
                TradeObservation("trade-1", "offer-1", "bad state", "OPEN"),
                TradeObservation("trade-1", "offer-1", "INIT", "PENDING"),
            )
            for obs in bad_observations:
                with self.assertRaises(ObservationError):
                    journal.reconcile("intent-1", (obs,))


class AdapterAndContractSecurityTests(unittest.TestCase):
    def test_adapter_rejects_header_injection_and_invalid_ports(self):
        for bad_token in ("abc\r\nX-Injected: 1", "abc\ndef", "abc\x00def", "a" * 257):
            with self.assertRaises(AdapterError):
                Bisq2LocalAdapter("http://127.0.0.1:8090/api/v1", client_id=bad_token, session_id="ok")
            with self.assertRaises(AdapterError):
                Bisq2LocalAdapter("http://127.0.0.1:8090/api/v1", client_id="ok", session_id=bad_token)

        for bad_url in ("http://127.0.0.1:99999/api/v1", "http://127.0.0.1:abc/api/v1"):
            with self.assertRaises(AdapterError):
                Bisq2LocalAdapter(bad_url)

    def test_fixture_adapter_enforces_size_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            huge = Path(tmp) / "bisq2_PHP.json"
            huge.write_bytes(b"[" + b" " * 1_048_577 + b"]")
            with self.assertRaises(AdapterError):
                FixtureAdapter(Path(tmp)).offers("PHP")

    def test_monetary_precision_zero_price_and_decimal_length_guards(self):
        with self.assertRaises(ContractViolation):
            monetary_value({"type": "Fiat", "code": "PHP", "precision": 4.0, "value": 100}, "PHP", "Fiat", 4)
        with self.assertRaises(ContractViolation):
            monetary_value({"type": "Fiat", "code": "PHP", "precision": True, "value": 100}, "PHP", "Fiat", 1)

        bounds = AmountBounds("BTC", Decimal("0.001"), Decimal("1"), False, "BaseSideRangeAmountSpec")
        self.assertEqual(bounds.contains(Decimal("1000"), Decimal("0")), "unknown_dynamic_price")
        self.assertEqual(bounds.contains(Decimal("1000"), Decimal("-100")), "unknown_dynamic_price")

        with self.assertRaises(InvalidData):
            positive_decimal("1" + "0" * 100)

        ref = MarketReference("PHP", Decimal("4000000.0000"), "SYNTHETIC_FIXTURE",
                              datetime.now(timezone.utc).isoformat())
        with self.assertRaises(ValueError):
            draft_merchant_quote(ref, margin_bps="1" + "0" * 40, fiat_amount="1000")


class ServerMethodAndUriSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.temp.name) / "sec.sqlite3"
        cls.server = make_server(0, "fixture", db_path=str(cls.db_path))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.root = "http://127.0.0.1:" + str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        cls.temp.cleanup()

    def test_non_get_methods_return_405_json_with_security_headers_and_host_check(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            req = urllib.request.Request(self.root + "/api/offers", method=method)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(caught.exception.code, 405, method)
            self.assertEqual(caught.exception.headers.get("Allow"), "GET")
            self.assertEqual(caught.exception.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertIn("frame-ancestors 'none'", caught.exception.headers.get("Content-Security-Policy", ""))
            body = json.loads(caught.exception.read())
            self.assertEqual(body["error"], "read_only")

        bad_host = urllib.request.Request(self.root + "/api/offers", method="POST",
                                          headers={"Host": "evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(bad_host, timeout=3)
        self.assertEqual(caught.exception.code, 403)

    def test_oversized_uri_rejected_with_414(self):
        req = urllib.request.Request(self.root + "/api/quote?currency=PHP&payment=" + "A" * 5000)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(caught.exception.code, 414)


if __name__ == "__main__":
    unittest.main()
