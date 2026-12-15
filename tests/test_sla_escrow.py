"""Unit tests for the SLAEscrow GenLayer Intelligent Contract primitive."""

import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
CONTRACT_PATH = TESTS_DIR.parent / "contracts" / "sla_escrow.py"
sys.path.insert(0, str(TESTS_DIR))

from mock_genlayer import Address, UserError, install_mock_genlayer, u256


def load_contract_module(env):
    spec = importlib.util.spec_from_file_location("sla_escrow_under_test", CONTRACT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class SLAEscrowTests(unittest.TestCase):
    CLIENT = "0x1111111111111111111111111111111111111111"
    PROVIDER = "0x2222222222222222222222222222222222222222"
    STRANGER = "0x3333333333333333333333333333333333333333"
    ENDPOINT = "https://api.example.com/health"
    REPORT_URL = "https://status.example.com/incidents/101"

    def setUp(self):
        self.env = install_mock_genlayer()
        self.mod = load_contract_module(self.env)
        self.patcher = patch.object(self.mod, "_now_ts", side_effect=lambda: self.env.now_ts)
        self.patcher.start()
        self.contract = self.mod.SLAEscrow()

    def tearDown(self):
        self.patcher.stop()

    def _create_default(
        self,
        agreement_id="api-uptime-1",
        deposit=1_000_000,
        penalty_bps=2500,
        max_breaches=2,
        duration_secs=3600,
        challenge_window_secs=300,
        expected_substring='"status":"ok"',
    ):
        self.env.sender_address = Address(self.CLIENT)
        self.env.value = u256(deposit)
        out = self.contract.create_agreement(
            agreement_id=agreement_id,
            provider=self.PROVIDER,
            endpoint_url=self.ENDPOINT,
            sla_spec="Must return HTTP 200 JSON with healthy service status.",
            expected_substring=expected_substring,
            penalty_bps=penalty_bps,
            max_breaches=max_breaches,
            duration_secs=duration_secs,
            challenge_window_secs=challenge_window_secs,
        )
        self.env.value = u256(0)
        return out

    def test_create_validation_and_top_up(self):
        with self.assertRaises(UserError):
            self._create_default(deposit=0)
        with self.assertRaises(UserError):
            self.env.sender_address = Address(self.CLIENT)
            self.env.value = u256(100)
            self.contract.create_agreement(
                "bad-url",
                self.PROVIDER,
                "http://insecure.example.com/health",
                "Valid SLA description",
                "",
                1000,
                1,
                120,
                0,
            )
        with self.assertRaises(UserError):
            self.env.sender_address = Address(self.CLIENT)
            self.env.value = u256(100)
            self.contract.create_agreement(
                "same-party",
                self.CLIENT,
                self.ENDPOINT,
                "Valid SLA description",
                "",
                1000,
                1,
                120,
                0,
            )

        ag = self._create_default(deposit=10_000)
        self.assertEqual(ag["status"], "ACTIVE")
        self.assertEqual(ag["escrow_amount"], "10000")

        self.env.sender_address = Address(self.PROVIDER)
        self.env.value = u256(5_000)
        with self.assertRaises(UserError):
            self.contract.top_up_escrow("api-uptime-1")

        self.env.sender_address = Address(self.CLIENT)
        topped = self.contract.top_up_escrow("api-uptime-1")
        self.assertEqual(topped["escrow_amount"], "15000")
        self.assertEqual(self.contract.get_stats()["total_escrowed"], "15000")

    def test_strict_probe_healthy_and_breach_settlement(self):
        self._create_default(deposit=10_000, penalty_bps=3000, max_breaches=2, challenge_window_secs=60)

        # Round 0: healthy via strict_eq
        self.env.set_web(self.ENDPOINT, status=200, body='{"status":"ok","latency_ms":12}')
        res0 = self.contract.check_endpoint_strict("api-uptime-1")
        self.assertTrue(res0["check"]["healthy"])
        self.assertEqual(res0["check"]["mode"], "strict")
        self.assertEqual(res0["agreement"]["breach_count"], 0)

        # Round 1: HTTP 503 -> first breach (30% = 3000 wei slashed), remains ACTIVE
        self.env.set_web(self.ENDPOINT, status=503, body="Service Unavailable")
        res1 = self.contract.check_endpoint_strict("api-uptime-1")
        self.assertFalse(res1["check"]["healthy"])
        self.assertEqual(res1["agreement"]["breach_count"], 1)
        self.assertEqual(res1["agreement"]["slashed_to_client"], "3000")
        self.assertEqual(res1["agreement"]["status"], "ACTIVE")

        # Round 2: missing marker on 200 -> second breach -> PROVISIONAL_BREACH
        self.env.set_web(self.ENDPOINT, status=200, body='{"status":"degraded"}')
        res2 = self.contract.check_endpoint_strict("api-uptime-1")
        self.assertFalse(res2["check"]["healthy"])
        self.assertEqual(res2["agreement"]["breach_count"], 2)
        self.assertEqual(res2["agreement"]["slashed_to_client"], "6000")
        self.assertEqual(res2["agreement"]["status"], "PROVISIONAL_BREACH")

        # Cannot finalize before challenge window elapses
        with self.assertRaises(UserError):
            self.contract.finalize_settlement("api-uptime-1")

        self.env.now_ts += 60
        settled = self.contract.finalize_settlement("api-uptime-1")
        self.assertEqual(settled["status"], "SETTLED")
        self.assertEqual(settled["slashed_to_client"], "6000")
        self.assertEqual(settled["released_to_provider"], "4000")
        self.assertEqual(self.contract.get_claimable(self.CLIENT), "6000")
        self.assertEqual(self.contract.get_claimable(self.PROVIDER), "4000")

        # CEI withdrawal emits transfer once and blocks double withdrawal
        self.env.sender_address = Address(self.CLIENT)
        wd = self.contract.withdraw()
        self.assertEqual(wd["amount"], "6000")
        self.assertEqual(self.contract.get_claimable(self.CLIENT), "0")
        self.assertEqual(
            self.env.emitted_transfers[-1],
            {"recipient": self.CLIENT, "value": 6000, "on": "finalized"},
        )
        with self.assertRaises(UserError):
            self.contract.withdraw()

    def test_comparative_probe_parses_fenced_json_and_handles_network_errors(self):
        self._create_default(agreement_id="comp-1", deposit=1000, penalty_bps=5000, max_breaches=2)
        self.env.set_web(self.ENDPOINT, status=200, body='{"status":"ok","uptime":99.99}')
        self.env.push_llm_json(
            '```json\n{"healthy": true, "http_status": 200, "summary": "Healthy 200 JSON."}\n```'
        )

        out = self.contract.check_sla_comparative("comp-1")
        self.assertTrue(out["check"]["healthy"])
        self.assertEqual(out["check"]["mode"], "comparative")
        self.assertEqual(len(self.env.comparative_calls), 1)
        self.assertIn("healthy", self.env.comparative_calls[0]["principle"])

        # Network exception inside probe records an unhealthy breach cleanly
        self.env.set_web_error(self.ENDPOINT, TimeoutError("gateway timed out"))
        out2 = self.contract.check_sla_comparative("comp-1")
        self.assertFalse(out2["check"]["healthy"])
        self.assertEqual(out2["check"]["http_status"], 0)
        self.assertEqual(out2["agreement"]["slashed_to_client"], "500")

    def test_non_comparative_incident_and_dispute_adjudication_lifecycle(self):
        self._create_default(
            agreement_id="disp-1",
            deposit=10_000,
            penalty_bps=10_000,
            max_breaches=1,
            challenge_window_secs=120,
            expected_substring="",
        )

        self.env.set_web(self.ENDPOINT, status=502, body="Bad Gateway")
        self.env.set_web(self.REPORT_URL, status=200, body="Incident #101: regional 502 outage")
        self.env.push_llm_json(
            {"healthy": False, "http_status": 502, "summary": "Confirmed 502 outage matching incident #101."}
        )

        inc = self.contract.verify_incident_non_comparative("disp-1", self.REPORT_URL)
        self.assertFalse(inc["check"]["healthy"])
        self.assertEqual(inc["agreement"]["status"], "PROVISIONAL_BREACH")
        self.assertEqual(len(self.env.non_comparative_calls), 1)

        # Stranger cannot raise dispute
        self.env.sender_address = Address(self.STRANGER)
        with self.assertRaises(UserError):
            self.contract.raise_dispute("disp-1", "Unauthorized third party claim", self.REPORT_URL)

        # Provider challenges breach during window
        self.env.sender_address = Address(self.PROVIDER)
        dispute = self.contract.raise_dispute(
            "disp-1",
            "Regional DNS maintenance was scheduled and pre-approved outside SLA scope.",
            self.REPORT_URL,
        )
        self.assertEqual(dispute["status"], "OPEN")
        self.assertEqual(self.contract.get_agreement("disp-1")["status"], "DISPUTED")

        with self.assertRaises(UserError):
            self.contract.finalize_settlement("disp-1")

        # Adjudicate -> uphold breach
        self.env.push_llm_json(
            {"uphold_breach": True, "reason": "Live endpoint still returns 502; outage breaches SLA."}
        )
        adj = self.contract.adjudicate_dispute("disp-1")
        self.assertEqual(adj["dispute"]["status"], "UPHELD")
        self.assertEqual(adj["agreement"]["status"], "PROVISIONAL_BREACH")
        # Slash stays capped at 100% of escrow_amount
        self.assertEqual(adj["agreement"]["slashed_to_client"], "10000")

        self.env.now_ts += 120
        settled = self.contract.finalize_settlement("disp-1")
        self.assertEqual(settled["status"], "SETTLED")
        self.assertEqual(settled["released_to_provider"], "0")
        self.assertEqual(self.contract.get_claimable(self.CLIENT), "10000")

    def test_healthy_expiry_releases_full_escrow_to_provider(self):
        self._create_default(agreement_id="clean-1", deposit=8_000, duration_secs=600)
        with self.assertRaises(UserError):
            self.contract.finalize_settlement("clean-1")

        self.env.now_ts += 600
        settled = self.contract.finalize_settlement("clean-1")
        self.assertEqual(settled["status"], "SETTLED")
        self.assertEqual(settled["released_to_provider"], "8000")
        self.assertEqual(self.contract.get_claimable(self.PROVIDER), "8000")
        self.assertEqual(self.contract.get_claimable(self.CLIENT), "0")


if __name__ == "__main__":
    unittest.main()
