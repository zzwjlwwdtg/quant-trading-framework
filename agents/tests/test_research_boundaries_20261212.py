"""Isolated fixtures only. No quotes, broker, or live files."""
from __future__ import annotations
import json
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import research_validation as rv
from execution_analytics import stop_quote_evidence
from trade_postmortem import summarize_stop_quotes
from fill_ledger import sell_execution_evidence


class UnknownHoldout(unittest.TestCase):
    def setUp(self):
        d = date(2025, 1, 1)
        self.days = []
        while len(self.days) < 125:
            if d.weekday() < 5:
                self.days.append(d.isoformat())
            d += timedelta(days=1)
        self.rows = []
        for i, day in enumerate(self.days[:-5]):
            for arm in (0, 1):
                self.rows.append(dict(
                    decision_id=f"{i}-{arm}", date=day, ticker="TEST", side="long",
                    board_regime_source="unknown_to_conservative" if arm else "board_regime",
                    board_regime_raw="unknown" if arm else "risk_off",
                    board_regime_effective="risk_off",
                    prior_vol=0.1, prior_vol_bucket="preassigned",
                    decision_ts=day+"T16:00:00Z", regime_recorded_at=day+"T14:00:00Z",
                    prior_vol_asof=day+"T14:00:00Z", mae_end_ts=self.days[i+5]+"T20:00:00Z",
                    mae_5d_pct=-1.0 - arm * (1 + i % 3)))

    def protocol(self, used=False):
        return rv.make_unknown_fallback_protocol(
            registered_at="2025-09-01T00:00:00Z", development_started_at="2025-09-02T00:00:00Z",
            registration_receipt="fixture", data_version="v1", code_version="test",
            calendar_version="fixture", historical_oos_used=used,
            prospective_end="2026-12-01" if used else None,
            data_sha256=rv.unknown_fallback_digest({"rows": self.rows, "sessions": self.days}))

    def evaluate(self, p=None):
        p = p or self.protocol()
        out = rv.evaluate_unknown_fallback(self.rows, self.days, p, registered_digest=p["protocol_sha256"])
        self.assertFalse(out["trading_authorized"])
        return out

    def test_purge_entire_label_overlap_and_no_trading(self):
        out = self.evaluate()
        self.assertEqual(out["purged"], 10)
        self.assertEqual(out["train"]["matched_days"], [79, 79])
        self.assertEqual(out["oos"]["matched_days"], [36, 36])
        self.assertEqual(out["verdict"], "stable_association_only")

    def test_holdout_cannot_be_reused_or_rewritten(self):
        self.assertEqual(self.evaluate(self.protocol(True))["reason"], "fresh_prospective_sample_required")
        p = self.protocol()
        self.rows[1]["mae_5d_pct"] = 50
        self.assertEqual(self.evaluate(p)["reason"], "input_mismatch")
        p["spec"]["field_completeness_min"] = 0
        self.assertEqual(self.evaluate(p)["reason"], "registration_mismatch")

    def test_reversal_and_degenerate_intervals(self):
        for r in self.rows[168::2]:
            r["mae_5d_pct"] -= 7
        self.assertEqual(self.evaluate()["reason"], "different_directions")
        for r in self.rows:
            r["mae_5d_pct"] = 0
        self.assertNotIn("oos", self.evaluate())

    def test_future_or_wrong_horizon_counts_against_small_arm(self):
        for r in self.rows[169:175:2]:
            r["prior_vol_asof"] = r["mae_end_ts"]
        self.assertEqual(self.evaluate()["reason"], "oos_incomplete")
        for r in self.rows[169:175:2]:
            r["prior_vol_asof"] = r["decision_ts"]
            r["mae_end_ts"] = r["decision_ts"]
        self.assertEqual(self.evaluate()["reason"], "oos_incomplete")

    def test_nonmatching_volatility_cannot_inflate_days(self):
        for r in self.rows[169::2]:
            r["prior_vol_bucket"] = "other"
        self.assertEqual(self.evaluate()["oos"]["pairs"], 0)
        self.rows.append(dict(self.rows[-1]))
        self.assertEqual(self.evaluate()["reason"], "ambiguous_decision")


class StopCoverage(unittest.TestCase):
    def setUp(self):
        self.item = dict(order_id="o", ticker="US.TEST", side="SELL", verified_fill_time=True)
        for i, (name, field) in enumerate((("trigger","trigger_ts"), ("submit","submitted_ts"),
                                          ("fill","last_fill_ts"))):
            ts = f"2026-11-10T15:00:0{i}Z"
            self.item[field] = ts
            self.item[name + "_quote"] = dict(ts=ts, available_ts=ts, bid=1, ask=2)

    def test_three_quotes_required_and_no_reconciliation_fallback(self):
        self.assertEqual(stop_quote_evidence(self.item)["quote_coverage"], "full")
        self.item["fill_quote"]["available_ts"] = "2026-11-11T15:00:00Z"
        out = stop_quote_evidence(self.item)
        self.assertEqual(out["quote_coverage"], "partial")
        self.assertEqual(out["phases"]["fill"], "not_contemporaneous")
        self.item["trigger_quote"]["order_id"] = "other"
        self.assertEqual(stop_quote_evidence(self.item)["phases"]["trigger"], "foreign_quote")
        self.item["submit_quote"]["bid"] = float("nan")
        self.assertEqual(stop_quote_evidence(self.item)["phases"]["submit"], "invalid_spread")

    def test_no_dry_conflict_or_reverse_event_times(self):
        for bad in ({"order_id":"DRY"}, {"anomalies":["ambiguous"]},
                    {"trigger_ts":"2027-01-01T00:00:00Z"}, {"snapshot_conflict":True}):
            self.assertEqual(stop_quote_evidence({**self.item, **bad})["quote_coverage"], "missing")

    def test_replay_groups_by_order_and_uses_broker_time(self):
        i = self.item
        rows = [dict(event="triggered", ts=i["trigger_ts"], quote=i["trigger_quote"]),
                dict(event="submitted", ts=i["submitted_ts"], quote=i["submit_quote"]),
                dict(event="filled", ts="2026-11-11T15:00:00Z", broker_time=i["last_fill_ts"],
                     broker_time_source="execution", dealt_qty=2, average_fill_price=1, fill_quote=i["fill_quote"])]
        with TemporaryDirectory() as td:
            p = Path(td) / "events"
            fees = Path(td) / "fees"
            fees.write_text("", encoding="utf8")
            for expect in ("full", "partial"):
                p.write_text("".join(json.dumps(dict(r, ticker="US.TEST", side="SELL",
                    order_id="o")) + "\n" for r in rows), encoding="utf8")
                item = sell_execution_evidence(p, fees)[0]
                self.assertEqual(stop_quote_evidence(item)["quote_coverage"], expect)
                rows[-1].pop("broker_time", None)

    def test_broker_update_time_is_not_an_execution(self):
        result = stop_quote_evidence(dict(self.item, verified_fill_time=False))
        self.assertEqual(result["phases"]["fill"], "unverified_broker_timestamp")
        self.assertEqual(result["quote_coverage"], "partial")

    def test_journal_retains_source_without_backfilling_it(self):
        from unittest.mock import patch
        import paper_trader as pt
        with TemporaryDirectory() as td, patch.object(pt, "DRY_RUN", False):
            path = Path(td) / "journal.jsonl"
            with patch.object(pt, "TRADE_LOG_PATH", path):
                pt._log_trade("TEST", "SELL", 1, 4, "x", "tag",
                              decision={"board_regime_raw": "unknown",
                                        "board_regime_source": "unknown_to_conservative"})
                pt._log_trade("TEST", "SELL", 1, 4, "y", "tag")
            first, second = map(json.loads, path.read_text(encoding="utf8").splitlines())
            self.assertEqual(first["decision"]["board_regime_raw"], "unknown")
            self.assertNotIn("board_regime_raw", second["decision"])

    def test_undated_records_block_complete_coverage(self):
        rows = [dict(order_id=str(i), broker_fill_ts=self.item["last_fill_ts"],
                     stop_quotes=stop_quote_evidence(self.item)) for i in range(21)]
        self.assertEqual(summarize_stop_quotes(rows)["coverage"], 1)
        rows[0]["broker_fill_ts"] = None
        self.assertIsNone(summarize_stop_quotes(rows)["coverage"])
