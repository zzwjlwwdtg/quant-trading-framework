"""Offline regression for the peer PE and bank-stress routes."""
import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import auto_rebalance as ar
import bond_monitor as bm
import data_feeds as df
import data_quality as dq
import instrument_registry as ir
import webui


class Pressure(unittest.TestCase):
    def frame(self, value=100):
        return pd.DataFrame({"Close": [100.0]*20+[value]},
                            index=pd.bdate_range("2026-06-01", periods=21))

    def collect(self, first, second):
        with patch.object(df, "safe_yf_ticker", side_effect=[
            Mock(history=Mock(return_value=first)), Mock(history=Mock(return_value=second))
        ]) as route:
            result = bm._bank_pressure_inputs()
            self.assertEqual(route.call_args_list[0].args, ("KBE",))
            return result

    def test_no_zero_on_provider_failure(self):
        with patch.object(df,"safe_yf_ticker", side_effect=RuntimeError("private detail")):
            with self.assertLogs("bond_monitor", level="WARNING") as log:
                data = bm._bank_pressure_inputs()
        self.assertNotIn("private detail", str(log.output))
        self.assertEqual(data, {"kbe_spy_status":"missing","kbe_spy_error":"KBE_fetch"})
        self.assertEqual(len(dq.missing_liquidity_inputs(data)), 3)

    def test_data_quality(self):
        a = self.frame()
        for b in (pd.DataFrame(), self.frame(0), self.frame(float("inf")),
                  self.frame(float("nan")), a.shift(1, freq="D"), a.iloc[::-1], a.iloc[:-1]):
            with self.subTest(b=b.shape):
                data = self.collect(a, b)
                self.assertEqual(data["kbe_spy_status"], "missing")
                self.assertNotIn("kbe_spy_20d_delta_pct", data)

    def test_existing_levels_and_event_gate(self):
        panic = next(t["check"] for t in ar._EVENT_TRIGGERS if t["name"]=="bank_panic")
        for change, level in ((0,0),(-2,0),(-3,1),(-4,1),(-6,2),(-7,2),(-10,3),(-11,3)):
            current=self.collect(self.frame(100+change), self.frame())
            self.assertEqual(current["kbe_spy_20d_delta_pct"],change)
            self.assertEqual(ar._liquidity_crisis_level(current)[0], level)
            self.assertEqual(panic(current),level==3)
            self.assertEqual(dq.missing_liquidity_inputs(dict(current,move_index=0,sofr_iorb_spread_bps=0)), [])

    def test_old_cache_and_missing_bank_do_not_suppress_other_inputs(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ar,"SIGNALS_DIR",Path(tmp)/"signals"):
            root = Path(tmp)/".webui_cache"
            root.mkdir()
            self.assertEqual(len(ar._load_liquidity_details()[2]), 3)
            (root/"bond_monitor_v2.json").write_text(json.dumps({"macro_context":{
                "move_index":200,"sofr_iorb_spread_bps":0}}))
            level, reasons, missing = ar._load_liquidity_details()
            self.assertEqual(level,3)
            self.assertEqual(missing,["kbe_spy_20d_delta_pct"])
            self.assertEqual(ar._load_liquidity_state(),(level,reasons))


class Peers(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        p=patch.object(webui,"_WEBUI_CACHE_DIR", self.root)
        p.start()
        self.addCleanup(p.stop)

    def page(self, peers):
        (self.root/"supply_chain_TEST.json").write_text(json.dumps({
            "peers":[{"ticker":p} for p in peers]}))
        return webui._fetch_peer_median_pe("TEST")

    def test_non_us_never_reaches_yahoo_or_changes_median(self):
        with patch.object(df,"safe_yf_ticker",return_value=Mock(info={"forwardPE":19})) as call:
            for i in range(3):
                data=self.page(["6488.TW","6488.TWO","2330.TW","3688.T","AAPL","US.AAPL"])
                self.assertEqual(data["median"],19)
                self.assertEqual(data["n_peers"],1)
                self.assertEqual(data["skipped"],{"unsupported":3})
            self.assertEqual(call.call_count,3)
            self.assertEqual(ir.normalize("6488.TWO"), "TW.6488")
            self.assertEqual(df.infer_market("6488.TWO"), "TW")
            self.assertFalse(df.is_yahoo_safe("6488.TWO"))
            call.assert_called_with("AAPL", caller="webui.peer_valuation")

    def test_explicit_404_cached_per_symbol_and_expires(self):
        error=RuntimeError("not found")
        error.response=Mock(status_code=404)
        with patch.object(df,"safe_yf_ticker",side_effect=error) as call:
            with patch("time.time",return_value=100000):
                for i in range(3):
                    result=self.page(["DEMO"])
                    self.assertIsNone(result["median"])
                    self.assertEqual(result["skipped"],{"not_found":1})
                self.assertEqual(call.call_count,1)
                self.page(["OTHER"])
            with patch("time.time",return_value=186400):
                self.page(["DEMO"])
            self.assertEqual(call.call_count,3)

    def test_log_only_404_must_be_same_symbol(self):
        class Logged:
            @property
            def info(self):
                logging.getLogger("yfinance").error("HTTP Error 404 symbol: TARGET")
                return {}
        with patch.object(df,"safe_yf_ticker",return_value=Logged()) as call:
            for i in range(3):
                self.assertEqual(self.page(["TARGET"])["skipped"],{"not_found":1})
                self.assertEqual(self.page(["OTHER"])["skipped"],{"unavailable":1})
            self.assertEqual(call.call_count,4)

    def test_timeout_and_bad_identifiers(self):
        with patch.object(df,"safe_yf_ticker",side_effect=TimeoutError) as call:
            for i in range(2):
                data=self.page(["AAPL","../BAD","1234"])
                self.assertEqual(data["skipped"],{"unavailable":1,"invalid":2})
            self.assertEqual(call.call_count,2)
