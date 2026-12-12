from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import auto_rebalance as a
import qwp_research as q


class AllocationTests(TestCase):
    def test_formula_and_snapshot(self):
        signals = {"GLD": {"conf": 5, "action": "BUY"}}
        trace = {}
        with patch.object(a, "_load_stock_bond_corr", side_effect=AssertionError):
            targets = a.compute_target_weights(signals, "neutral", chain_blocked_at=None,
                liq_level=0, snapshot=(True, "extreme", []), factors=trace)
        self.assertEqual(targets["GLD"], round(8 * 1.15 * 1.4, 2))
        r = q.allocation_audit(a._TARGET_TEMPLATE, 3, 15, targets, targets, trace)
        self.assertEqual(set(r["simultaneous"]["GLD"]), {"asia", "correlation"})
        self.assertEqual(r["omit_one_delta_pp"]["GLD"]["asia"], -1.68)
        self.assertIn("LITE", r["below_entry_band"])
        self.assertEqual(r["model"]["effective_names"], 1)

    def test_plan_uses_one_snapshot(self):
        signals = {tk:dict(action="BUY",conf=5) for tk in ("SHY","IEI","GLD")}
        with TemporaryDirectory() as tmp:
            p = Path(tmp)
            self.enterContext(patch.object(a, "REBAL_LOG", p/"log"))
            self.enterContext(patch.object(a, "SIGNALS_DIR", p))
            self.enterContext(patch.object(a, "_load_current_positions", return_value=({},100000,100000)))
            self.enterContext(patch.object(a, "_load_signals", return_value=(signals, dict.fromkeys(signals,100))))
            self.enterContext(patch.object(a, "_load_chain_blocked_at", return_value=None))
            self.enterContext(patch.object(a, "_load_liquidity_details", return_value=(0, [], [])))
            self.enterContext(patch.object(a, "_load_asia_repatriation_signal", return_value=(True,"test")))
            corr = self.enterContext(patch.object(a, "_load_stock_bond_corr", return_value=(0.5,"extreme")))
            self.enterContext(patch.dict("os.environ", AUTO_REBALANCE_EVENT_EXEC="0"))
            r = a.check_and_execute_rebalance("pre-close", dry_run=True)
            corr.assert_called_once()
            self.assertIn("GLD", r["allocation_audit"]["above_base_pct"])

    def test_zero_multiplier(self):
        r = q.allocation_audit({"A":{"class":"x","max_pct":5}}, 3, 15,
                               {"A":0}, {}, {"A":{"base":5,"liquidity":0}})
        self.assertEqual(r["omit_one_delta_pp"]["A"]["liquidity"], 5)
        self.assertIsNone(r["eligible"]["hhi"])

    def test_concentration(self):
        r = q.concentration({"A": 15, "B": 15}, {"A":"tech"})
        self.assertEqual(r["effective_names"], 2)
        self.assertEqual(r["groups_pct"]["unmapped"], 15)
        with self.assertRaises(ValueError):
            q.concentration({"A": float("nan")}, {})
        self.assertIsNone(q.common_risk("2024-01-02", {"A": 50}, {}, {})["decomposition"]["common_factor_loss"])


def stamp(d, hour=16):
    return f"2024-01-{d:02d}T{hour}:00:00+00:00"


def event(d, label="HOLD", price=99):
    e = dict(decision_id=f"id{d}", ticker="X", session=stamp(d)[:10], label=label,
             available_at=stamp(d,14), at=stamp(d,15), end=stamp(d), known_at=stamp(d,17),
             initial_price=100, notional=1000, fallback=False, version="frozen", replay_method="v1")
    return q.replay_pair(e, with_price=100, without_price=price, with_cost_bp=1, without_cost_bp=0)


class PolicyTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "audit.db"
        from datetime import date, timedelta
        def period(month):
            series = []
            day = date(2024,month,1)
            while len(series) < 30:
                if day.weekday() < 5:
                    row = event(2)
                    for part in (row, row["with_rule"], row["without_rule"]):
                        for k in ("at","end","session","available_at","known_at"):
                            if k in part:
                                part[k] = day.isoformat() + part[k][10:]
                        part["decision_id"] = day.isoformat()
                    series.append(row)
                day += timedelta(days=1)
            return series
        self.train, self.test = period(1), period(4)
        self.plan = dict(family="approval", kind="gate", version="frozen", replay_method="v1",
                         family_size=2, min_sessions=30, min_bp=0, registered_at=stamp(6),
                         training_start="2023-12-31T00:00:00Z", training_end="2024-03-01T00:00:00Z",
                         test_start="2024-03-31T00:00:00Z", test_end="2024-06-01T00:00:00Z",
                         cutoff="2024-07-01T00:00:00Z",
                         train_inventory=q.inventory(self.train), holdout_inventory=q.inventory(self.test))
        self.enterContext(patch.object(q, "verify_receipt", return_value=None))

    def trial(self):
        return q.evaluate_once(self.db, self.plan, q.digest(self.plan), self.train, self.test)

    def test_price_and_cost(self):
        r = q.paired_effect("stop", [event(2,"STOP"),event(3,"STOP",102)], cutoff=stamp(4))
        self.assertEqual((r["helped"], r["hurt"]), (1,1))
        self.assertAlmostEqual(r["mean_session_bp"], -51)

    def test_lookahead_and_fallback(self):
        for kw in (dict(available_at=stamp(4)), dict(fallback=True), dict(known_at=stamp(6))):
            with self.assertRaises(ValueError):
                q.paired_effect("gate", [dict(event(2),**kw)], cutoff=stamp(4))

    def test_mismatch(self):
        self.test[0]["without_rule"]["notional"] = 2000
        self.assertEqual(self.trial()["verdict"], "INVALID_EVIDENCE")

    def test_no_double_dipping(self):
        r = self.trial()
        self.assertEqual(r["verdict"], "INDEPENDENT_REVIEW_ONLY")
        self.assertFalse(r["trading_authorized"])
        self.plan["family"] = "another"
        with self.assertRaises(ValueError):
            self.trial()

    def test_failure_sealed(self):
        self.train[0]["without_rule"]["gross_bp"] = 4000
        r = self.trial()
        self.assertNotIn("holdout", r)
        self.assertEqual(r["verdict"], "RETIRE_CANDIDATE")
        with self.assertRaises(ValueError):
            self.trial()

    def test_insufficient_days(self):
        self.plan["min_sessions"] = 31
        self.assertEqual(self.trial()["verdict"], "INSUFFICIENT_EVIDENCE")

    def test_incomplete_inventory(self):
        self.test.pop()
        self.assertEqual(self.trial()["verdict"], "INVALID_EVIDENCE")

    def test_tamper(self):
        signature = q.digest(self.plan)
        self.plan["min_bp"] = 4
        with self.assertRaises(ValueError):
            q.evaluate_once(self.db, self.plan, signature, self.train, self.test)

    def test_holdout_failure_is_retained(self):
        self.test[1]["without_rule"]["gross_bp"] = 5000
        result = self.trial()
        self.assertEqual(result["verdict"], "RETIRE_CANDIDATE")
        self.assertIn("holdout", result)

    def test_repeated_session_is_not_independent(self):
        second = event(2)
        for row in (second, second["with_rule"], second["without_rule"]):
            row["decision_id"] = "another"
        self.assertEqual(q.paired_effect("gate", [event(2),second], cutoff=stamp(4))["sessions"], 1)
