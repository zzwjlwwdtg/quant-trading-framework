import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import auto_rebalance as ar
import paper_trader as pt


class RebalanceSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(ar, "SIGNALS_DIR", self.root))
        self.enterContext(patch.object(ar, "REBAL_LOG", self.root / "plans.jsonl"))
        self.enterContext(patch.object(ar, "_load_liquidity_details", return_value=(0, [], [])))
        self.enterContext(patch.object(ar, "_load_chain_blocked_at", return_value="none"))
        self.enterContext(patch.object(ar, "_load_asia_repatriation_signal", return_value=(False, "")))
        self.enterContext(patch.object(ar, "_load_stock_bond_corr", return_value=(None, "unknown")))
        self.enterContext(patch.dict("os.environ", AUTO_REBALANCE_EVENT_EXEC="0"))
        self.signals = {tk: dict(action="BUY", conf=5) for tk in ("SHY", "IEI", "MSFT")}

    def check(self, positions=None, dry=None):
        with patch.object(ar, "_load_current_positions", return_value=(positions or {}, 90000, 100000)), \
             patch.object(ar, "_load_signals", return_value=(self.signals, dict.fromkeys(self.signals, 100))):
            return ar.check_and_execute_rebalance("pre-close", dry_run=dry)

    def test_scheduled_plan_ignores_legacy_launch_environment(self):
        import orchestrator
        with patch.dict("os.environ", AUTO_REBALANCE_EXECUTE="1", AUTO_REBALANCE_EVENT_EXEC="1"), \
             patch.object(ar, "check_and_execute_rebalance") as check:
            orchestrator._preclose_plan()
            check.assert_called_once_with(window="pre-close", dry_run=True)
        bat = (Path(ar.__file__).parent/"run.bat").read_text(encoding="utf8")
        self.assertIn('set "AUTO_REBALANCE_EXECUTE=0"',bat)
        self.assertNotIn('AUTO_REBALANCE_EXECUTE=1',bat)

    def test_count_template_not_unrelated(self):
        self.signals = {k: dict(action="BUY", conf=5) for k in ("AAA", "BBB", "CCC")}
        self.assertEqual(self.check()["status"], "skipped_insufficient_signals")

    def test_partial_outage_not_zero_target(self):
        self.assertEqual(self.check({"GLD": dict(qty=80, last_px=100)})["status"],
                         "skipped_missing_held_signals")

    def test_missing_keeps_explicit_sell(self):
        self.signals["MSFT"]["action"]="SELL"
        result=self.check({"GLD":dict(qty=90,last_px=100),"MSFT":dict(qty=80,last_px=100)})
        self.assertTrue(result["reduce_only"])
        self.assertEqual([(o["ticker"],o["side"]) for o in result["orders"]],[("MSFT","SELL")])

    def test_non_buy_actions_never_create_buys(self):
        for action in ("WATCH", "HOLD", "WATCH_BUY_LONG_HOLD", "REDUCE_RISK", "SELL_ALL", "EXIT"):
            self.signals["MSFT"]["action"] = action
            result = self.check()
            self.assertTrue(result["dry_run"])
            self.assertNotIn("MSFT", [o["ticker"] for o in result["orders"]])
            self.assertIn("SHY", [o["ticker"] for o in result["orders"]])

    def test_unfilled_sales_not_budgeted(self):
        orders = ar.plan_rebalance({"ABC": dict(qty=200, last_px=100)}, 15000, 100000,
                                   {"SHY": 10}, prices={"SHY": 100})
        self.assertEqual([o["side"] for o in orders], ["SELL"])

    def test_dry_record_not_a_position(self):
        rows = [dict(ticker="US.SHY", side="BUY", qty=2, price=100, **x)
                for x in ({"dry_run": True}, {"order_id": "DRY"}, {"order_id": "real"})]
        (self.root/"trade_log.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
        self.assertEqual(ar._load_current_positions()[0]["SHY"]["qty"], 2)

    def test_pending_sales_not_confirmed(self):
        view = dict(nav=100000, cash=17000, pending_buy=1000, pending_sell=30000, available=46000)
        self.assertEqual(pt._confirmed_buy_cash(view), 16000)
        self.assertEqual(pt._confirmed_buy_cash(view, rebalance=True), 1000)
        self.assertEqual(pt._confirmed_buy_cash(dict(view, cash=float("nan"))), 0)
        self.assertEqual(pt._confirmed_buy_cash(None), 0)

    def test_invalid_side_no_sell(self):
        with patch.object(pt, "_place") as place:
            self.assertIsNone(pt.submit_rebalance_order("SHY", "BYU", 10, 80))
            place.assert_not_called()

    def test_failed_submission_not_execution(self):
        self.enterContext(patch.object(pt, "_broker_position_truth", return_value={}))
        self.enterContext(patch.object(pt, "_open_order_tickers", return_value=set()))
        self.enterContext(patch.object(pt, "_account_cash_view", return_value=dict(nav=100000, cash=90000, pending_buy=0)))
        with patch.object(pt, "submit_rebalance_order", side_effect=["DRY", None, "123"]):
            result = self.check(dry=False)
            self.assertEqual((result["status"], result["submitted"]), ("partial_submission", 1))

    def test_unconfirmed_book_cannot_route(self):
        self.enterContext(patch.object(pt, "_account_cash_view", return_value=dict(nav=100000, cash=90000, pending_buy=0)))
        submit = self.enterContext(patch.object(pt, "submit_rebalance_order"))
        for book, orders, status in [
            (None, set(), "skipped_broker_unavailable"),
            ({}, {"US.SHY"}, "skipped_working_orders"),
            ({"US.SHY": {"qty": 2}}, set(), "skipped_position_mismatch"),
        ]:
            with patch.object(pt, "_broker_position_truth", return_value=book), \
                 patch.object(pt, "_open_order_tickers", return_value=orders):
                self.assertEqual(self.check(dry=False)["status"], status)
        submit.assert_not_called()

    def test_final_cash_check_stops_unfunded_order(self):
        from unittest.mock import MagicMock
        broker = MagicMock()
        with patch.object(pt, "_ctx_get", return_value=broker), \
             patch.object(pt, "DRY_RUN", False), \
             patch.object(pt, "_portfolio_what_if", return_value={"allow_order": True}), \
             patch.object(pt, "_fund_buy_qty", return_value=10), \
             patch.object(pt, "_account_cash_view", return_value=dict(
                 nav=100000, cash=15000, pending_buy=0, pending_sell=20000)) as check:
            self.assertIsNone(pt.submit_rebalance_order("SHY", "BUY", 10, 82))
            check.assert_called_once()
            broker.place_order.assert_not_called()
