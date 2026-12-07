"""ENABLE_STAMPSCAN=false turns off every outside StampScan call.

Covers the per-block SRC-20 ledger-hash check (inline and queued), the
background validator that retries queued blocks, and the StampScan market-data
prices. With the switch on (the default) nothing changes.
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from index_core.background_validator import BackgroundValidator
from index_core.blocks import dispatch_src20_ledger_validation
from index_core.src20 import enqueue_src20_ledger_validation, validate_src20_ledger_hash
from index_core.src20_worker import SRC20Worker

BLOCK = 800000
HASH = "deadbeef"
SRC20_STR = "TEST,addr1,100.5"


class TestLedgerCheckOff(unittest.TestCase):
    def test_inline_check_makes_no_request_and_queues_nothing(self):
        with patch("index_core.src20.config.ENABLE_STAMPSCAN", False), patch(
            "index_core.src20.fetch_api_ledger_data"
        ) as fetch, patch("index_core.src20._enqueue_for_background_validation") as enqueue:
            self.assertTrue(validate_src20_ledger_hash(BLOCK, HASH, SRC20_STR))
        fetch.assert_not_called()
        enqueue.assert_not_called()

    def test_async_enqueue_queues_nothing(self):
        with patch("index_core.src20.config.ENABLE_STAMPSCAN", False), patch(
            "index_core.src20._enqueue_for_background_validation"
        ) as enqueue:
            enqueue_src20_ledger_validation(BLOCK, HASH, SRC20_STR)
        enqueue.assert_not_called()

    def test_dispatch_never_alerts_or_fetches_in_either_mode(self):
        for async_mode in (False, True):
            with self.subTest(async_mode=async_mode), patch("index_core.src20.config.ENABLE_STAMPSCAN", False), patch(
                "index_core.blocks.config.SRC20_LEDGER_VALIDATION_ASYNC", async_mode
            ), patch("index_core.blocks.config.ENABLE_SRC20_BACKGROUND_VALIDATION", True), patch(
                "index_core.src20.fetch_api_ledger_data"
            ) as fetch, patch(
                "index_core.src20._enqueue_for_background_validation"
            ) as enqueue, patch(
                "index_core.blocks._alert_src20_ledger_mismatch"
            ) as alert:
                dispatch_src20_ledger_validation(BLOCK, HASH, SRC20_STR)
            fetch.assert_not_called()
            enqueue.assert_not_called()
            alert.assert_not_called()

    def test_switch_on_still_fetches(self):
        result = MagicMock(status=None)
        with patch("index_core.src20.config.ENABLE_STAMPSCAN", True), patch(
            "index_core.src20.fetch_api_ledger_data", return_value=result
        ) as fetch, patch("index_core.src20._enqueue_for_background_validation") as enqueue:
            validate_src20_ledger_hash(BLOCK, HASH, SRC20_STR)
        fetch.assert_called_once_with(BLOCK)
        enqueue.assert_called_once()


class TestBackgroundValidatorOff(unittest.TestCase):
    def test_validator_pauses_when_off_and_runs_when_on(self):
        with patch("index_core.background_validator.ValidationQueueManager"):
            validator = BackgroundValidator()
        with patch("index_core.background_validator.config.ENABLE_STAMPSCAN", False):
            self.assertFalse(validator._should_run_validation())
        with patch("index_core.background_validator.config.ENABLE_STAMPSCAN", True):
            self.assertTrue(validator._should_run_validation())


class TestMarketDataOff(unittest.TestCase):
    def test_no_stampscan_api_call(self):
        worker = SRC20Worker.__new__(SRC20Worker)
        worker._stampscan_cache = None
        worker._stampscan_cache_time = 0
        worker._stampscan_cache_ttl = 900
        with patch("index_core.src20_worker.config.ENABLE_STAMPSCAN", False), patch.object(
            SRC20Worker, "_stampscan_api_call", create=True
        ) as api_call:
            self.assertEqual(worker.fetch_all_stampscan_data(), [])
            self.assertIsNone(worker._fetch_stampscan_data("KEVIN"))
        api_call.assert_not_called()


class TestEnvParsing(unittest.TestCase):
    SRC = Path(__file__).resolve().parents[1] / "src"

    def _value(self, raw):
        env = {k: v for k, v in os.environ.items() if k != "ENABLE_STAMPSCAN"}
        if raw is not None:
            env["ENABLE_STAMPSCAN"] = raw
        env["PYTHONPATH"] = str(self.SRC)
        out = subprocess.run(
            [sys.executable, "-c", "import config; print(config.ENABLE_STAMPSCAN)"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        return out.stdout.strip().splitlines()[-1]

    def test_default_is_on(self):
        self.assertEqual(self._value(None), "True")

    def test_off_values(self):
        for raw in ("false", "FALSE", "0", "no", "off", " False "):
            with self.subTest(raw=raw):
                self.assertEqual(self._value(raw), "False")

    def test_on_values(self):
        for raw in ("true", "1", "yes"):
            with self.subTest(raw=raw):
                self.assertEqual(self._value(raw), "True")


if __name__ == "__main__":
    unittest.main()
