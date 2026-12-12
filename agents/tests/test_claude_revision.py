"""Revision after independent review. No broker, AI or real orders."""
import json
import sqlite3
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch, MagicMock

import auto_rebalance as ar
import claude_gate as cg
import decision_agent as da
import paper_trader as pt
import qwp_research as qr
import stop_line_guard as stops
import trade_postmortem as pm


class ReviewGuards(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(stops, "LINES", self.folder / "lines.json"))

    def test_guard_caps_missing_and_no_sale_credit(self):
        sell = {"ticker":"GLD","side":"SELL","price":10,"qty":100}
        buy = {"ticker":"MSFT","side":"BUY","price":100,"qty":5}
        for held, missing, expected in [
            ({"MSFT":6}, [], "name_limit"),
            ({"GOOGL":19}, [], "class_limit"),
            ({"OTHER":81}, [], "cash_floor"),
            ({}, ["KBE"], "liquidity_incomplete"),
        ]:
            allowed, blocked = ar._guard_increases([sell, buy], held, 10000, missing)
            self.assertEqual(allowed, [sell])
            self.assertEqual(blocked, {"MSFT":expected})

    def test_all_template_single_snapshot(self):
        sig = {t: dict(action="BUY", conf=5) for t in ar._TARGET_TEMPLATE}
        factors = {}
        targets = ar.compute_target_weights(sig, "neutral", liq_level=0, factors=factors,
                    snapshot=(True, "broken", []))
        self.assertEqual(set(targets), set(sig))
        self.assertIn("above_base_pct", qr.allocation_audit(
            ar._TARGET_TEMPLATE, 3, 15, targets, targets, factors))

    def test_shy_not_sold_when_payment_cannot_be_confirmed(self):
        with patch.object(pt, "_account_cash_view", return_value=dict(
                cash=0, nav=50000, pending_sell=5000, pending_buy=0)), \
             patch.object(pt, "_submit_funding_sells") as sell:
            self.assertEqual(pt._fund_buy_qty("US.X", 50, 50), 0)
            sell.assert_not_called()

    def test_stop_requires_explicit_release(self):
        stops.record("MSFT", 25, "software_stop")
        with patch.object(pt, "_place", return_value="ok") as place:
            self.assertIsNone(pt.submit_rebalance_order("MSFT","BUY",2,50))
            place.assert_not_called()
            self.assertEqual(pt.submit_rebalance_order("MSFT","SELL",2,50),"ok")
            self.assertEqual(place.call_args.kwargs["decision"]["engine"], "rebalance")

    def test_unknown_order_query_is_not_free_cash(self):
        import pandas as pd
        broker = MagicMock()
        broker.accinfo_query.return_value = pt.RET_OK, pd.DataFrame([dict(cash=80000,total_assets=100000)])
        broker.order_list_query.return_value = -1, None
        with patch.object(pt, "_ctx_get", return_value=broker):
            self.assertIsNone(pt._account_cash_view())
            self.assertEqual(pt._fund_buy_qty("US.X", 3, 1), 0)
            self.assertEqual(pt.restore_cash_floor(), [])

    def test_shadow_failure_does_not_change_action(self):
        d = {"action":"SELL"}
        with patch("data_quality.assess_field_freshness_shadow", side_effect=ValueError):
            self.assertIs(da._attach_freshness_shadow(d, {}), d)

    def test_frozen_time_no_live_reason(self):
        with patch("regime_today.get_unknown_reason_now", side_effect=AssertionError):
            m = da._build_regime_source_meta("unknown","risk_off",context=SimpleNamespace())
        self.assertIsNone(m["regime_unknown_reason"])
        self.assertIsNone(m["regime_recorded_at"])
        m = da._build_regime_source_meta("unknown","risk_off",snapshot=dict(
            ts="2024-01-01T00:00:00Z", regime="unknown", unknown_reason="missing"))
        self.assertEqual(m["regime_recorded_at"], "2024-01-01T00:00:00+00:00")
        self.assertEqual(m["regime_unknown_reason"], "missing")

    def test_gate_inventory_before_veto(self):
        def reject(*args):
            self.assertEqual(len(list(self.folder.rglob("*.candidate.json"))), 1)
            return dict(action="HOLD", claude_gate={"verdict":"HOLD", "provider":"fixture"})
        with patch.object(cg, "SIGNALS_DIR", self.folder), patch.object(cg, "_enabled", return_value=True), \
             patch.object(cg, "_review_candidate", side_effect=reject):
            cg.apply_claude_gate("US.TEST", {"price":10}, {}, {"action":"BUY","confidence":10}, {}, "pre-close")
        rows = [json.loads(p.read_text(encoding="utf8"))["event"] for p in self.folder.rglob("*.json")]
        self.assertEqual({r["phase"] for r in rows}, {"candidate","outcome"})
        self.assertEqual(len({r["id"] for r in rows}), 1)

    def test_unverified_registry_and_inventory(self):
        with self.assertRaises(ValueError):
            qr.verify_receipt("protocol", {}, None)
        self.assertNotEqual(qr.inventory([dict(decision_id="1", price=10)]),
                            qr.inventory([dict(decision_id="1", price=11)]))

    def test_calendar_missing(self):
        r = qr.common_risk("2025-12-12", {"X":100}, {}, {}, sessions=["2025-12-12"])
        self.assertEqual(r["decomposition"]["reason"], "incomplete_sessions")

    def test_sim_rebalance_must_obey_portfolio_gate(self):
        with patch.object(pt, "DRY_RUN", True), \
             patch.object(pt, "is_sim_active_trading", return_value=True), \
             patch.object(pt, "_portfolio_what_if", return_value={"allow_order":False}), \
             patch.object(pt, "_log_trade") as log:
            self.assertIsNone(pt.submit_rebalance_order("MSFT","BUY",10,15))
            log.assert_not_called()

    def test_unverified_legacy_or_incomplete_tail(self):
        rows = [dict(ticker="US.X",order_id=str(i),qty=1,side=side,
                     ts=f"2024-05-0{i}T10:00:00Z",decision={"regime":"neutral"})
                for i,side in enumerate(["BUY","SELL"],1)]
        (self.folder/"trade_log.jsonl").write_text(
            "".join(json.dumps(r)+"\n" for r in rows)+'{"incomplete":', encoding="utf8")
        (self.folder/"entry_snapshots.jsonl").write_text(
            json.dumps(dict(order_id="1",ticker="US.X",decision={"regime":"bull"})), encoding="utf8")
        with patch.object(pm,"SIGNALS",self.folder):
            chain = pm.load_entry_chain(dict(order_id="2",ticker="US.X",decision_ts=rows[1]["ts"]))
        self.assertEqual(chain["regime"], "neutral")
        self.assertEqual(chain["snapshot_time_note"], "legacy_unverified_time")

    def test_future_liquidity_cache_rejected(self):
        import os
        import time
        cache = self.folder / ".webui_cache"
        cache.mkdir()
        path = cache / "bond_monitor_v2.json"
        path.write_text(json.dumps({"macro_context":{"move_index":200}}), encoding="utf8")
        with patch.object(ar, "SIGNALS_DIR", self.folder / "signals"):
            past = time.time()-1
            os.utime(path, (past, past))
            self.assertEqual(ar._load_liquidity_details()[0], 3)
            future = time.time()+300
            os.utime(path, (future, future))
            self.assertEqual(len(ar._load_liquidity_details()[2]), 3)
