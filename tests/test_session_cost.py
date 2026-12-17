import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wippen.providers.pricing import price_call
from wippen.core.cost import CostLedger, SessionCost
from wippen.core.events import EventLog
from wippen.core.sessions import restore


STAMP = datetime(2026, 12, 1, tzinfo=timezone.utc)
START = {"provider": "anthropic", "model": "claude-haiku-5-5",
         "configuration": {"endpoint_origin": "https://api.anthropic.com"}}
USAGE = {"input_tokens": 100, "output_tokens": 50}


class SessionCostTests(unittest.TestCase):
    def test_durable_total_ignores_summaries_and_prices_child_once(self):
        with TemporaryDirectory() as tmp, patch("wippen.core.events.datetime") as clock:
            clock.now.return_value = STAMP
            with EventLog(Path(tmp), price=price_call) as log:
                log.append("session.started", task=None, **START)
                log.append("model.started", turn=1)
                log.append("model.finished", turn=1, message=None, usage=USAGE)
                log.append("context.compacted", status="error", usage=USAGE)
                log.append("subagent.linked", cost=SessionCost(Decimal("0.02"), 2, 1).record())
                log.append("context.compacted", status="error", request_sent=False)
                log.append("session.finished", answer="", tokens=0)
            saved = restore(log.path, START)
            self.assertEqual(saved.cost, SessionCost(Decimal("0.020070"), 4, 1))
            self.assertEqual(saved.cost, log.cost)
            self.assertEqual(saved.cost.record()["status"], "partial")
            self.assertIsNone(saved.cost.record()["total_usd"])
            self.assertEqual(saved.cost.display(), "$0.020070 + unknown")
            with EventLog.reopen(log.path, saved.session_id, saved.sequence, saved.read_size, cost=saved.cost) as resumed:
                resumed.append("session.resumed", **START)
                resumed.append("model.started", turn=2)  # crash before completion
            self.assertEqual(restore(log.path, START).cost, SessionCost(Decimal("0.020070"), 4, 2))
            events = [json.loads(line) for line in log.path.read_text().splitlines()]
            self.assertEqual(events[6]["data"]["cost"], saved.cost.record())

    def test_interrupted_compaction_keeps_its_category_across_resume(self):
        ledger, _ = CostLedger().advance("context.compaction_started", {}, STAMP)
        ledger, _ = ledger.advance("session.resumed", START, STAMP)
        ledger, _ = ledger.advance("model.started", {}, STAMP)
        parts = ledger.cost.record()["breakdown"]
        self.assertEqual(parts["compaction"]["unpriced_calls"], 1)
        self.assertEqual(parts["failed"]["unpriced_calls"], 1)
        self.assertEqual(ledger.cost.unpriced_calls, 2)

    def test_retry_review_and_resumed_child_reconcile(self):
        def charge(ledger, event, amount, **fields):
            cost = SessionCost(Decimal(amount), 1).record()
            return ledger.advance(event, dict(fields, cost=cost), STAMP)[0]

        child = CostLedger(started={"parent_session_id": "parent", "independent_review": True})
        child = charge(child, "model.finished", "1")
        parent = charge(CostLedger(), "model.finished", "2", normalized_stop_reason="error", attempt=1)
        parent = charge(parent, "model.finished", "3", attempt=2)
        parent, _ = parent.advance("subagent.linked", {"cost": child.cost.record()}, STAMP)
        previous = child.cost
        child, _ = child.advance("session.resumed", {"parent_session_id": "parent"}, STAMP)
        child = charge(child, "context.compacted", "4")
        child = charge(child, "model.finished", "5")
        child, _ = child.advance("model.started", {}, STAMP)
        parent, _ = parent.advance("subagent.linked", {"cost": child.cost.since(previous).record()}, STAMP)
        parent, _ = parent.advance("session.resumed", START, STAMP)
        self.assertEqual(parent.cost, SessionCost(Decimal("15"), 5, 1))
        parts = parent.cost.record()["breakdown"]
        self.assertEqual({k: v["known_usd"] for k, v in parts.items()},
                         dict(primary="3", children="5", compaction="4", review="1", failed="2"))
        self.assertEqual(parts["failed"]["unpriced_calls"], 1)
        self.assertIsNone(parts["failed"]["total_usd"])
        # The failed attempt came first, but every view lists the same order.
        self.assertEqual(list(parts), ["primary", "children", "review", "compaction", "failed"])

    def test_legacy_and_inconsistent_links_preserve_the_authoritative_charge(self):
        record = SessionCost(Decimal("1"), 1).record()
        for fields in ({}, {"breakdown": {"review": SessionCost(Decimal("9"), 1).record()}}):
            linked, _ = CostLedger().advance("subagent.linked", {"cost": {**record, **fields}}, STAMP)
            self.assertEqual(linked.cost.record()["breakdown"], {"children": record})

    def test_terminal_rounding_keeps_exact_amount_in_the_record(self):
        charge = SessionCost(Decimal("0.0660253"), 1)
        self.assertEqual(charge.display(), "$0.066025")
        self.assertEqual(charge.record()["total_usd"], "0.0660253")
        self.assertEqual(SessionCost(Decimal("0.0000003"), 1).display(), "<$0.000001")

    def test_compaction_start_survives_a_crash_and_settles_only_once(self):
        ledger, _ = CostLedger(started=START, price=price_call).advance("context.compaction_started", {}, STAMP)
        self.assertEqual(ledger.cost.unpriced_calls, 1)
        resumed, _ = ledger.advance("session.resumed", START, STAMP)
        self.assertEqual(resumed.cost.unpriced_calls, 1)
        finished, _ = ledger.advance("context.compacted", {"usage": USAGE}, STAMP)
        self.assertEqual(finished.cost, SessionCost(Decimal("0.000035"), 1))

    def test_legacy_cost_has_no_date_cutoff_and_requires_known_origin(self):
        for when, started, expected in [
            (STAMP, START, "complete"), (STAMP.replace(year=2025), START, "complete"),
            (STAMP, {"model": START["model"]}, "unknown"),
        ]:
            ledger = CostLedger(started=started, price=price_call)
            ledger, charge = ledger.advance("model.finished", {"usage": USAGE}, when)
            self.assertEqual(charge.record()["status"], expected)
            self.assertEqual(ledger.cost, charge)
        ledger, charge = CostLedger().advance("subagent.linked", {"tokens": 10}, STAMP)
        self.assertEqual(ledger.cost.display(), "unknown")
        self.assertIsNone(charge.record()["total_usd"])
