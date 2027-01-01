"""Regression for #1338: discard the whole short delta, not the last good snapshot."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from server.client import CallBudget, CollectionError, OpenDataClient, Page, atomic_json, iso, read_json
from server.collector import Collector, record_key


class ShortStatusBatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.covered = datetime(2027, 1, 1, 13, 2, 53, tzinfo=timezone.utc)
        self.now = self.covered + timedelta(seconds=310)
        self.budget = CallBudget(100, 1000, clock=lambda: self.now, ledger=root / "budget.json")
        client = OpenDataClient("fixture", page_size=10, budget=self.budget, clock=lambda: self.now)
        self.collector = Collector(client, state_dir=root, output_dir=root, adaptive_period=True,
                                   clock=lambda: self.now)
        self.row = dict(statId="station", chgerId="01", stat="2", statUpdDt="20270101210000")
        self.old = dict(schemaVersion=1, rows={record_key(self.row): self.row},
                        statusCoverageAt=iso(self.covered), inventoryUpdatedAt=iso(self.covered))
        atomic_json(self.collector.state_path, self.old)
        self.manifest = root / "manifest.json"
        atomic_json(self.manifest, {"statusCoverageAt": iso(self.covered)})
        self.calls = []
        self.repeated = False
        env = patch.dict(os.environ, EV_COMPARE_INPUT="true")
        env.start()
        self.addCleanup(env.stop)

    def page(self, operation, number, parameters):
        self.assertEqual(operation, "getChargerStatus")
        self.budget.consume(operation)
        self.calls.append((number, parameters["period"]))
        self.now += timedelta(seconds=12)
        if len(self.calls) <= 2 or self.repeated:
            # The last page claims one item but supplies none. Even the valid
            # first page must be discarded, including this newer status.
            rows = [dict(self.row, stat="3", statUpdDt="20270101220700")] * 10 if number == 1 else []
            return Page(rows, 11, number)
        return Page([], 0, number)

    def collect(self, mode="auto"):
        with patch.object(self.collector.client, "_page", side_effect=self.page), \
                patch.object(self.collector, "_publish", return_value={"totalStations": 1, "totalChargers": 1, "generatedAt": iso(self.now)}) as publish:
            self.publish = publish
            return self.collector.run(mode)

    def test_clean_restart_keeps_original_checkpoint_and_charges_failed_calls(self):
        self.now = self.covered + timedelta(seconds=340)
        report = self.collect()
        self.assertEqual(self.calls, [(1, 7), (2, 7), (1, 8)])
        self.assertEqual((report["operation"], report["calls"], report["pages"]), ("status", 3, 1))
        self.publish.assert_called_once()
        state = self.publish.call_args.args[0]
        self.assertEqual(state["statusCoverageAt"], iso(self.covered + timedelta(seconds=364)))
        self.assertEqual(state["rows"], self.old["rows"])

    def test_run_1338_timing(self):
        self.assertEqual(self.collect()["calls"], 3)
        self.assertEqual(self.calls, [(1, 7), (2, 7), (1, 7)])
        self.assertEqual(self.publish.call_args.args[0]["statusCoverageAt"], "2027-01-01T13:08:27Z")

    def test_daily_limit_remains_in_force(self):
        self.budget.per_day = 3
        self.assert_no_restart()

    def test_second_failure_remains_blocked(self):
        self.repeated = True
        with self.assertRaisesRegex(CollectionError, "INCOMPLETE_PAGE"):
            self.collect()
        self.assertEqual([p for p, _ in self.calls], [1, 2, 1, 2])
        self.publish.assert_not_called()
        state = read_json(self.collector.state_path, {})
        self.assertTrue(state["needsFullRefresh"])
        self.assertEqual(state["statusCoverageAt"], self.old["statusCoverageAt"])
        self.assertEqual(read_json(self.manifest, {})["statusCoverageAt"], self.old["statusCoverageAt"])

    def test_low_budget_does_not_start_a_replacement(self):
        self.budget.per_run = 3
        self.assert_no_restart()

    def test_late_failure_does_not_delay_handoff(self):
        self.now = self.covered + timedelta(seconds=370)
        self.assert_no_restart()

    def test_manual_status_is_unchanged(self):
        self.assert_no_restart("status")

    def assert_no_restart(self, mode="auto"):
        with self.assertRaisesRegex(CollectionError, "INCOMPLETE_PAGE"):
            self.collect(mode)
        self.assertEqual(len(self.calls), 2)
        self.publish.assert_not_called()
